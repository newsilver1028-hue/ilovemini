from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from uuid import uuid4

from django.apps import apps

from .models import (
    AppleIdentity,
    CafeQuestion,
    DoctorNote,
    LedgerEntry,
    NaverIdentity,
    Partner,
    PartnerBooking,
    PartnerCustomer,
    PartnerQuoteShare,
    PartnerVehicle,
    PartnerWorkOrder,
    PointTransaction,
    ServiceEstimate,
    Vehicle,
    VehicleOwnership,
    LedgerEvidence,
)
from .apple_auth import AppleAuthorizationUnavailable
from .integrity import ledger_record_hash


class AccountDeletionTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            "member-to-delete", email="member@example.com", first_name="회원",
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_deletion_removes_login_and_unverified_vehicle_but_keeps_anonymized_certified_history(self):
        NaverIdentity.objects.create(
            user=self.user, subject="naver-account-subject", nickname="회원 별명",
        )
        ordinary_vehicle = Vehicle.objects.create(
            model_name="MINI Cooper", plate_number="12가3456", vin_hash="a" * 64,
        )
        VehicleOwnership.objects.create(user=self.user, vehicle=ordinary_vehicle)

        certified_vehicle = Vehicle.objects.create(
            model_name="MINI Cooper S", nickname="내 차", plate_number="34나7890",
            vin_hash="b" * 64,
        )
        VehicleOwnership.objects.create(user=self.user, vehicle=certified_vehicle)
        partner = Partner.objects.create(name="테스트 정비소")
        certified_entry = LedgerEntry.objects.create(
            vehicle=certified_vehicle,
            partner=partner,
            source=LedgerEntry.Source.PARTNER,
            kind=LedgerEntry.Kind.SERVICE,
            description="엔진오일 교환",
            evidence_url="https://example.com/private-receipt.jpg",
            line_items=[{"description": "12가3456 연락처 01000000000", "amount_krw": 10000}],
        )
        LedgerEvidence.objects.create(entry=certified_entry, image_data=b"private-photo",
                                      content_type="image/jpeg", file_name="receipt.jpg")
        new_owner = get_user_model().objects.create_user("new-current-owner")
        transferred_vehicle = Vehicle.objects.create(
            model_name="MINI Cooper", plate_number="56다1234",
        )
        VehicleOwnership.objects.create(
            user=self.user,
            vehicle=transferred_vehicle,
            ended_at=timezone.now() - timedelta(days=1),
        )
        VehicleOwnership.objects.create(user=new_owner, vehicle=transferred_vehicle)

        response = self.client.delete("/api/me/account/")

        self.assertEqual(response.status_code, 204)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertEqual(self.user.email, "")
        self.assertEqual(self.user.first_name, "")
        self.assertFalse(self.user.has_usable_password())
        self.assertFalse(NaverIdentity.objects.filter(user=self.user).exists())
        self.assertFalse(AppleIdentity.objects.filter(user=self.user).exists())
        self.assertFalse(Vehicle.objects.filter(pk=ordinary_vehicle.pk).exists())
        certified_vehicle.refresh_from_db()
        self.assertEqual(certified_vehicle.plate_number, "")
        self.assertEqual(certified_vehicle.vin_hash, "")
        self.assertEqual(certified_vehicle.nickname, "")
        self.assertGreaterEqual(
            certified_vehicle.retention_expires_at,
            timezone.now() + timedelta(days=364),
        )
        self.assertTrue(LedgerEntry.objects.filter(pk=certified_entry.pk).exists())
        certified_entry.refresh_from_db()
        self.assertEqual(certified_entry.evidence_url, "")
        self.assertEqual(certified_entry.line_items, [])
        self.assertEqual(certified_entry.record_hash, ledger_record_hash(certified_entry))
        self.assertFalse(LedgerEvidence.objects.filter(entry=certified_entry).exists())
        transferred_vehicle.refresh_from_db()
        self.assertEqual(transferred_vehicle.plate_number, "56다1234")
        self.assertEqual(transferred_vehicle.owner, new_owner)
        self.assertFalse(VehicleOwnership.objects.filter(
            vehicle=certified_vehicle, user=self.user, ended_at__isnull=True,
        ).exists())

    def test_requires_authentication(self):
        self.client.force_authenticate(None)
        response = self.client.delete("/api/me/account/")
        self.assertEqual(response.status_code, 401)

    def test_expired_certified_history_is_purged_by_retention_command(self):
        vehicle = Vehicle.objects.create(
            model_name="MINI Cooper S", retention_expires_at=timezone.now() - timedelta(days=1),
        )
        partner = Partner.objects.create(name="보관기간 만료 테스트 업체")
        entry = LedgerEntry.objects.create(
            vehicle=vehicle,
            partner=partner,
            source=LedgerEntry.Source.PARTNER,
            kind=LedgerEntry.Kind.SERVICE,
            description="보관기간 만료 기록",
        )

        call_command("purge_expired_member_history")

        self.assertFalse(Vehicle.objects.filter(pk=vehicle.pk).exists())
        self.assertFalse(LedgerEntry.objects.filter(pk=entry.pk).exists())

    def test_cleanup_does_not_delete_a_vehicle_with_a_current_owner(self):
        vehicle = Vehicle.objects.create(model_name="MINI", retention_expires_at=timezone.now() - timedelta(days=1))
        VehicleOwnership.objects.create(user=self.user, vehicle=vehicle)
        call_command("purge_expired_member_history")
        self.assertTrue(Vehicle.objects.filter(pk=vehicle.pk).exists())

    @patch("core.auth_views.apple_revocation_configured", return_value=False)
    def test_apple_without_server_key_is_not_reported_as_deleted(self, _configured):
        AppleIdentity.objects.create(user=self.user, subject="apple-subject")
        info = self.client.get("/api/me/account/")
        self.assertTrue(info.data["requires_apple_reauthentication"])
        self.assertFalse(info.data["deletion_available"])
        self.assertEqual(self.client.delete("/api/me/account/").status_code, 503)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertTrue(AppleIdentity.objects.filter(user=self.user).exists())

    @patch("core.auth_views.apple_revocation_configured", return_value=True)
    @patch("core.auth_views.verify_apple_identity", return_value={"sub": "different-member"})
    @patch("core.auth_views.revoke_apple_authorization")
    def test_wrong_apple_account_cannot_delete_member(self, revoke, _verify, _configured):
        AppleIdentity.objects.create(user=self.user, subject="apple-subject")
        result = self.client.delete("/api/me/account/", {
            "apple_identity_token": "id-token", "apple_nonce": "n" * 32,
            "apple_authorization_code": "one-time-code",
        }, format="json")
        self.assertEqual(result.status_code, 403)
        revoke.assert_not_called()
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)

    @patch("core.auth_views.apple_revocation_configured", return_value=True)
    @patch("core.auth_views.verify_apple_identity", return_value={"sub": "apple-subject"})
    @patch("core.auth_views.revoke_apple_authorization")
    def test_apple_revocation_must_succeed_before_data_is_deleted(self, revoke, _verify, _configured):
        AppleIdentity.objects.create(user=self.user, subject="apple-subject")
        payload = {"apple_identity_token": "id-token", "apple_nonce": "n" * 32,
                   "apple_authorization_code": "one-time-code"}
        revoke.side_effect = AppleAuthorizationUnavailable
        self.assertEqual(self.client.delete("/api/me/account/", payload, format="json").status_code, 503)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertTrue(AppleIdentity.objects.filter(user=self.user).exists())
        revoke.side_effect = None
        self.assertEqual(self.client.delete("/api/me/account/", payload, format="json").status_code, 204)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertFalse(AppleIdentity.objects.filter(user=self.user).exists())

    def test_deletion_detaches_estimates_and_work_orders_without_leaving_pii(self):
        self.user.first_name = "홍길동"
        self.user.email = "gildong@example.com"
        self.user.save(update_fields=["first_name", "email"])
        NaverIdentity.objects.create(
            user=self.user, subject="naver-pii-subject", name="홍길동",
            email="gildong@example.com", mobile="010-5555-1212", nickname="길동닉",
        )
        vehicle = Vehicle.objects.create(
            model_name="MINI Cooper", plate_number="12가3456", nickname="홍길동차",
        )
        VehicleOwnership.objects.create(user=self.user, vehicle=vehicle)
        partner = Partner.objects.create(name="장부 보존 업체")
        booking = PartnerBooking.objects.create(
            customer=self.user, partner=partner, vehicle=vehicle,
            scheduled_at=timezone.now() + timedelta(days=1), service_type="브레이크 점검",
            contact_phone="010-5555-1212",
            customer_note="홍길동 010-5555-1212 점검 부탁",
            partner_note="고객 홍길동 전화 010-5555-1212",
        )
        ServiceEstimate.objects.create(
            booking=booking, revision=1, total_krw=80000, status="sent",
            note="홍길동님 010-5555-1212 로 연락",
            items=[{"name": "패드", "memo": "차량 12가3456 홍길동"}],
        )
        workshop_customer = PartnerCustomer.objects.create(
            partner=partner, name="홍길동", phone="010-5555-1212",
        )
        workshop_vehicle = PartnerVehicle.objects.create(
            partner=partner, customer=workshop_customer, plate_number="12가3456",
            model_name="MINI Cooper", vin="WBA12345678901234", notes="홍길동 차",
        )
        order = PartnerWorkOrder.objects.create(
            partner=partner, booking=booking, vehicle=vehicle,
            customer=workshop_customer, partner_vehicle=workshop_vehicle,
            customer_name="홍길동", contact_phone="010-5555-1212",
            plate_number="12가3456", vehicle_model="MINI Cooper",
            customer_concern="홍길동 차량 12가3456 브레이크",
            items=[{"title": "패드", "memo": "gildong@example.com"}],
        )
        share = PartnerQuoteShare.objects.create(
            work_order=order,
            snapshot={
                "customer_name": "홍길동",
                "contact_phone": "010-5555-1212",
                "plate_number": "12가3456",
                "customer_concern": "홍길동 브레이크",
                "items": [{"memo": "gildong@example.com"}],
                "partner_name": "장부 보존 업체",
                "total_krw": 80000,
            },
            expires_at=timezone.now() + timedelta(days=2),
        )
        PointTransaction.objects.create(
            user=self.user, transaction_type=PointTransaction.Type.ATTENDANCE,
            points_delta=100, memo="홍길동 010-5555-1212 출석",
        )
        DoctorNote.objects.create(
            token=uuid4(), member=self.user, question="노트 홍길동 010-5555-1212",
            answer="답변", kind="guide",
        )
        CafeQuestion.objects.create(
            key=uuid4(), member=self.user, sealed="sealed-홍길동-010-5555-1212",
            expires=timezone.now() + timedelta(hours=1), status="posted", article="99",
        )

        response = self.client.delete("/api/me/account/")

        self.assertEqual(response.status_code, 204)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertEqual(self.user.email, "")
        self.assertEqual(self.user.first_name, "")
        booking.refresh_from_db()
        self.assertIsNone(booking.customer_id)
        self.assertEqual(booking.contact_phone, "")
        self.assertEqual(booking.customer_note, "")
        self.assertNotIn("홍길동", booking.partner_note)
        self.assertTrue(ServiceEstimate.objects.filter(booking=booking, total_krw=80000).exists())
        order = PartnerWorkOrder.objects.get(booking=booking)
        self.assertEqual(order.customer_name, "")
        self.assertEqual(order.contact_phone, "")
        self.assertEqual(order.plate_number, "")
        workshop_vehicle.refresh_from_db()
        self.assertNotEqual(workshop_vehicle.plate_number, "12가3456")
        self.assertEqual(workshop_vehicle.vin, "")
        self.assertEqual(workshop_vehicle.notes, "")
        share.refresh_from_db()
        self.assertIsNotNone(share.revoked_at)
        self.assertNotIn("홍길동", str(share.snapshot))
        self.assertNotIn("12가3456", str(share.snapshot))
        self.assertEqual(self.client.get(f"/q/{share.token}/").status_code, 404)
        self.assertEqual(PointTransaction.objects.get(user=self.user).points_delta, 100)
        self.assertNotIn("홍길동", PointTransaction.objects.get(user=self.user).memo)
        self.assertFalse(DoctorNote.objects.filter(member=self.user).exists())
        self.assertFalse(CafeQuestion.objects.filter(member=self.user).exists())
        self.assertFalse(NaverIdentity.objects.filter(user=self.user).exists())
        blob = []
        for model in apps.get_models():
            for row in model.objects.all().iterator():
                for field in model._meta.concrete_fields:
                    blob.append(str(field.value_from_object(row)))
        text = "\n".join(blob)
        for marker in (
            "홍길동", "010-5555-1212", "01055551212", "gildong@example.com",
            "12가3456", "길동닉", "홍길동차", "WBA12345678901234",
        ):
            self.assertNotIn(marker, text, marker)

    @patch("core.auth_views.detach_partner_records", side_effect=RuntimeError("boom"))
    def test_unexpected_deletion_failure_keeps_the_account_and_names_a_contact(self, _detach):
        NaverIdentity.objects.create(
            user=self.user, subject="naver-rollback-subject", nickname="유지",
        )
        response = self.client.delete("/api/me/account/")
        self.assertEqual(response.status_code, 503)
        self.assertIn("https://cafe.naver.com/minilover", response.data["detail"])
        self.assertIn("네이버 카페", response.data["detail"])
        self.assertIn("삭제되지 않았습니다", response.data["detail"])
        self.assertNotIn("0507-1416-5035", response.data["detail"])
        self.assertNotIn("boom", response.data["detail"])
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertEqual(self.user.email, "member@example.com")
        self.assertTrue(NaverIdentity.objects.filter(user=self.user).exists())

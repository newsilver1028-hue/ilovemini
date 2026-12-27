"""Partner admin and mobile APIs together, with all push delivery intercepted."""
import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.test import APIClient

from .models import (
    LedgerEntry, Partner, PartnerBooking, PartnerFinancialEntry, PartnerPackageSettlement,
    PartnerPayment, PartnerStaff, PartnerStockMovement, PartnerWorkOrder, PushDevice,
    RepairCase, ServiceEstimate, Vehicle, VehicleOwnership,
)
from .repair_knowledge import usable_cases


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
class BookingLedgerFlowTests(TestCase):
    def setUp(self):
        # TestCase reuses the same user IDs and throttle keys between tests.
        cache.clear()
        self.addCleanup(cache.clear)
        self.enterContext(patch("core.push._ensure_firebase", return_value=True))
        self.web = self.enterContext(patch("core.push.send_partner_web_push", return_value=0))
        self.send = self.enterContext(patch("core.push.messaging.send_each_for_multicast"))
        self.send.return_value.success_count = 1
        self.owner = get_user_model().objects.create_user("fixture-owner")
        self.staff = get_user_model().objects.create_user("fixture-advisor")
        for user in (self.owner, self.staff):
            PushDevice.objects.create(user=user, installation_id=user.username, platform="android")
        self.shop = Partner.objects.create(name="테스트 타이어", branch_label="가상점", is_active=True, booking_enabled=True)
        PartnerStaff.objects.create(user=self.staff, partner=self.shop, is_active=True,
                                    can_manage_bookings=True, can_verify_records=True)
        self.vehicle = Vehicle.objects.create(model_name="MINI 로드스터", plate_number="검수0001",
                                              current_odometer_km=42000)
        self.ownership = VehicleOwnership.objects.create(user=self.owner, vehicle=self.vehicle)
        self.client.force_login(self.staff)
        self.app = APIClient()
        self.app.force_authenticate(self.owner)
        self.visit = (timezone.localtime() + timedelta(days=3)).replace(
            hour=10, minute=0, second=0, microsecond=0)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.app.post("/api/bookings/", {
                "partner": self.shop.pk, "vehicle": self.vehicle.pk, "scheduled_at": self.visit.isoformat(),
                "service_type": "타이어 교체", "customer_note": "17인치 런플랫 2짝 견적 문의",
            }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.booking = PartnerBooking.objects.get(pk=response.data["id"])
        self.booking_url = reverse("partner_admin:core_partnerbooking_change", args=[self.booking.pk])
        self.ledger_url = f"/api/ledger/?vehicle={self.vehicle.pk}"
        self.assert_push(self.staff, "partner_booking")
        self.edit_booking("confirmed", self.visit)
        self.assert_push(self.owner, "partner_booking_status", "confirmed")

    def assert_push(self, user, kind, status=None):
        self.send.assert_called_once()
        message = self.send.call_args.args[0]
        self.assertEqual(message.tokens, [user.username])
        self.assertEqual(message.data["type"], kind)
        if kind.startswith("partner_booking"):
            self.assertEqual(message.data["booking_id"], str(self.booking.pk))
        if status:
            self.assertEqual(message.data["status"], status)
        self.send.reset_mock()
        return message

    def save_admin(self, url, data):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, data)
            self.send.assert_not_called()
        self.assertEqual(response.status_code, 302,
                         response.context["errors"] if response.status_code == 200 else response.status_code)
        return response

    def edit_booking(self, status, visit):
        self.save_admin(self.booking_url, {
            "scheduled_at_0": visit.date().isoformat(), "scheduled_at_1": visit.strftime("%H:%M:%S"),
            "_booking_version": self.booking.updated_at.isoformat(), "duration_minutes": 60,
            "status": status, "assigned_resource": "", "partner_note": "", "_save": "저장",
        })
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, status)

    def test_partner_reschedules_then_member_cancels(self):
        changed = self.visit + timedelta(hours=1)
        self.edit_booking("confirmed", changed)
        message = self.assert_push(self.owner, "partner_booking_status", "confirmed")
        self.assertIn("예약 일정 변경", message.notification.title)
        self.assertIn("11:00", message.notification.body)
        row, = self.app.get("/api/bookings/").json()
        self.assertEqual(parse_datetime(row["scheduled_at"]), changed)
        path = f"/api/bookings/{self.booking.pk}/cancel/"
        with self.captureOnCommitCallbacks(execute=True):
            result = self.app.post(path, {"cancellation_reason": "일정 불일치"}, format="json")
            self.send.assert_not_called()
        self.assertEqual(result.status_code, 200, result.data)
        self.assert_push(self.staff, "partner_booking_status", "cancelled")
        self.web.assert_called_with(self.booking, cancelled=True)
        self.booking.refresh_from_db()
        self.assertEqual((self.booking.status, self.booking.cancellation_reason), ("cancelled", "일정 불일치"))
        self.assertEqual(self.app.get("/api/bookings/").json(), [])
        self.assertEqual(self.client.get(self.booking_url).status_code, 200)
        self.assertEqual(self.app.post(path, {}, format="json").status_code, 409)
        self.assertFalse(LedgerEntry.objects.exists())

    def estimate_and_convert(self, decision="accepted"):
        items = [{"title": "런플랫 타이어 2짝", "amount_krw": 340000},
                 {"title": "장착 공임", "amount_krw": 40000}]
        self.save_admin(reverse("partner_admin:core_serviceestimate_add"), {
            "booking": self.booking.pk, "items": json.dumps(items), "_save": "저장",
        })
        estimate = ServiceEstimate.objects.get(booking=self.booking)
        self.assertEqual(self.assert_push(self.owner, "service_estimate").data["request_id"], str(estimate.pk))
        row, = self.app.get("/api/service-estimates/").json()
        self.assertEqual((row["status"], row["items"], row["total_krw"]), ("sent", items, 380000))
        result = self.app.post(f"/api/service-estimates/{estimate.pk}/respond/",
                               {"decision": decision}, format="json")
        self.assertEqual(result.status_code, 200, result.data)
        estimate.refresh_from_db()
        self.assertEqual(estimate.status, decision)
        self.assertIsNotNone(estimate.responded_at)
        self.assertFalse(PartnerWorkOrder.objects.exists())
        self.assertFalse(LedgerEntry.objects.exists())
        self.save_admin(reverse("partner_admin:core_serviceestimate_changelist"),
                        {"convert_estimate": estimate.pk})

    def complete_order(self):
        order = PartnerWorkOrder.objects.get(booking=self.booking)
        self.assertEqual(order.vehicle_id, self.vehicle.pk)
        lines = list(order.lines.all())
        data = {
            "_work_order_version": order.updated_at.isoformat(), "status": "completed",
            "odometer_km": order.odometer_km, "quoted_total_krw": order.quoted_total_krw,
            "final_total_krw": order.quoted_total_krw, "paid_amount_krw": 0, "_save": "저장",
            "lines-TOTAL_FORMS": len(lines), "lines-INITIAL_FORMS": len(lines),
            "payments-TOTAL_FORMS": 0, "payments-INITIAL_FORMS": 0,
        }
        for index, line in enumerate(lines):
            for field in ("id", "kind", "description", "quantity", "unit", "unit_price_krw", "sort_order"):
                data[f"lines-{index}-{field}"] = getattr(line, field)
        url = reverse("partner_admin:core_partnerworkorder_change", args=[order.pk])
        self.save_admin(url, data)
        self.assert_push(self.owner, "partner_booking_status", "completed")
        order.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual((order.status, self.booking.status), ("completed", "completed"))
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.send.assert_not_called()

    def test_estimate_accepted_and_order_completed_creates_one_verified_entry(self):
        self.estimate_and_convert()
        self.assertEqual(self.app.get(self.ledger_url).json(), [])
        self.complete_order()
        self.assertEqual(self.app.get("/api/bookings/").json()[0]["status"], "completed")
        entry = LedgerEntry.objects.get()
        self.assertEqual((entry.vehicle, entry.partner, entry.verified_by), (self.vehicle, self.shop, self.staff))
        row, = self.app.get(self.ledger_url).json()
        self.assertEqual((row["id"], row["source"], row["kind"]), (entry.pk, "partner", "service"))
        self.assertTrue(row["integrity_valid"])
        self.assertIsNotNone(row["verified_at"])
        self.assertEqual((row["odometer_km"], row["amount_krw"]), (42000, 380000))
        self.assertEqual([(item["description"], item["amount_krw"]) for item in row["line_items"]],
                         [("런플랫 타이어 2짝", 340000), ("장착 공임", 40000)])
        self.app.force_authenticate(get_user_model().objects.create_user("fixture-other"))
        self.assertEqual(self.app.get(self.ledger_url).json(), [])

    def test_workshop_completion_only_and_private_resource(self):
        from .models import PartnerWorkResource
        bay = PartnerWorkResource.objects.create(name="업체 전용 작업대", kind="bay", partner=self.shop)
        PartnerBooking.objects.filter(pk=self.booking.pk).update(assigned_resource=bay)
        self.estimate_and_convert()
        owner_row, = self.app.get("/api/bookings/").json()
        self.assertIsNone(owner_row["assigned_resource"])
        self.assertNotIn("complete_in_erp", owner_row)
        staff = APIClient()
        staff.force_authenticate(self.staff)
        detail = f"/api/bookings/{self.booking.pk}/"
        self.assertTrue(staff.get(detail).json()["complete_in_erp"])
        self.assertEqual(staff.get("/api/bookings/").json()[0]["assigned_resource"], bay.pk)
        with self.captureOnCommitCallbacks(execute=True):
            result = staff.post(detail + "respond/", {"status": "completed"}, format="json")
        self.assertEqual(result.status_code, 409)
        self.send.assert_not_called()
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, "confirmed")
        self.assertFalse(LedgerEntry.objects.exists())
        self.complete_order()
        self.assertEqual(len(self.app.get(self.ledger_url).json()), 1)

    def test_handover_hides_itemized_amounts_and_descriptions(self):
        self.estimate_and_convert()
        self.complete_order()
        self.ownership.ended_at = timezone.now()
        self.ownership.save(update_fields=["ended_at"])
        other = get_user_model().objects.create_user("new-owner")
        VehicleOwnership.objects.create(user=other, vehicle=self.vehicle)
        self.app.force_authenticate(other)
        row, = self.app.get(self.ledger_url).json()
        self.assertTrue(row["details_redacted"])
        self.assertEqual(row["line_items"], [])
        self.assertIsNone(row["amount_krw"])
        self.assertNotIn("런플랫", json.dumps(row, ensure_ascii=False))

    def test_cancel_removes_only_pending_estimate_actions(self):
        estimate = ServiceEstimate.objects.create(booking=self.booking, status="sent", total_krw=20000)
        self.assertEqual(self.app.get("/api/service-estimates/").json()[0]["id"], estimate.pk)
        response = self.app.post(f"/api/bookings/{self.booking.pk}/cancel/",
                                 {"cancellation_reason": "일정 변경"}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.app.get("/api/service-estimates/").json(), [])
        estimate.refresh_from_db()
        self.assertEqual(estimate.status, "sent")

    def test_declined_estimate_does_not_convert(self):
        self.estimate_and_convert("declined")
        self.assertFalse(PartnerWorkOrder.objects.exists())
        self.assertFalse(LedgerEntry.objects.exists())

    def test_booking_status_alone_does_not_create_a_service_record(self):
        self.edit_booking("completed", self.visit)
        self.assert_push(self.owner, "partner_booking_status", "completed")
        self.assertFalse(PartnerWorkOrder.objects.exists())
        self.assertFalse(LedgerEntry.objects.exists())

    def test_ended_ownership_skips_ledger_even_if_order_completes(self):
        self.estimate_and_convert()
        self.ownership.ended_at = timezone.now()
        self.ownership.save(update_fields=["ended_at"])
        self.complete_order()
        self.assertFalse(LedgerEntry.objects.exists())

    def allow_staff_to_add_lines(self):
        # Django checks add permission on the inline independently of the booking role.
        self.staff.user_permissions.add(Permission.objects.get(
            content_type__app_label="core", codename="add_partnerworkorderline"))

    def add_zero_cost_order(self, status, *, save_and_continue=False):
        label = "[앱 연동 테스트] 실제 정비 없음 · 0원"
        response = self.save_admin(reverse("partner_admin:core_partnerworkorder_add"), {
            "partner": self.shop.pk, "booking": self.booking.pk, "status": status,
            "quoted_total_krw": 0, "final_total_krw": 0, "paid_amount_krw": 0,
            **({"_continue": "저장 및 편집 계속"} if save_and_continue else {"_save": "저장"}),
            "customer_concern": "", "work_notes": "",
            "lines-TOTAL_FORMS": 1, "lines-INITIAL_FORMS": 0,
            "lines-0-kind": "other", "lines-0-description": label,
            "lines-0-quantity": 1, "lines-0-unit_price_krw": 0, "lines-0-sort_order": 0,
            "payments-TOTAL_FORMS": 0, "payments-INITIAL_FORMS": 0,
        })
        order = PartnerWorkOrder.objects.get(booking=self.booking)
        self.assertEqual(order.lines.get().description, label)
        if save_and_continue:
            self.assertEqual(response.url, reverse("partner_admin:core_partnerworkorder_change", args=[order.pk]))
        return label

    def assert_zero_cost_ledger(self, label):
        self.booking.refresh_from_db()
        order = PartnerWorkOrder.objects.get(booking=self.booking)
        self.assertEqual((self.booking.status, order.status), ("completed", "completed"))
        self.assertEqual((order.final_total_krw, order.paid_amount_krw), (0, 0))
        self.assertIsNone(order.lines.get().part_id)
        row, = self.app.get(self.ledger_url).json()
        self.assertEqual((row["amount_krw"], row["gross_amount_krw"]), (0, 0))
        self.assertTrue(row["integrity_valid"])
        self.assertEqual(row["line_items"], [{"name": label, "description": label, "amount_krw": 0}])
        for model in (PartnerPayment, PartnerFinancialEntry, PartnerStockMovement,
                      PartnerPackageSettlement, RepairCase):
            self.assertFalse(model.objects.exists(), model.__name__)
        for purpose in ("ai", "training"):
            self.assertFalse(usable_cases(purpose).exists())

    def test_zero_cost_test_order_has_a_visible_line_and_no_review_or_payment(self):
        self.allow_staff_to_add_lines()
        label = self.add_zero_cost_order("completed")
        self.assert_push(self.owner, "partner_booking_status", "completed")
        self.assert_zero_cost_ledger(label)

    def test_verifying_the_zero_cost_line_before_completion_does_not_notify_customer(self):
        self.allow_staff_to_add_lines()
        label = self.add_zero_cost_order("received")
        self.send.assert_not_called()
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, "confirmed")
        self.assertFalse(LedgerEntry.objects.exists())
        self.complete_order()
        self.assert_zero_cost_ledger(label)

    def test_completed_order_is_read_only_for_superuser_and_partner_staff(self):
        admin = get_user_model().objects.create_superuser("fixture-admin")
        self.client.force_login(admin)
        label = self.add_zero_cost_order("completed", save_and_continue=True)
        self.assert_push(self.owner, "partner_booking_status", "completed")
        self.assert_zero_cost_ledger(label)
        order = PartnerWorkOrder.objects.get(booking=self.booking)
        url = reverse("partner_admin:core_partnerworkorder_change", args=[order.pk])
        for user in (admin, self.staff):
            with self.subTest(user=user.username):
                if user != admin:
                    self.client.force_login(user)
                response = self.client.get(url)
                self.assertContains(response, "정비 완료")
                self.assertFalse(response.context["has_change_permission"])
                for name in ("_save", "_continue", "_addanother", "_saveasnew"):
                    self.assertNotContains(response, f'name="{name}"')
                with self.captureOnCommitCallbacks(execute=True):
                    result = self.client.post(url, {
                        "_work_order_version": order.updated_at.isoformat(),
                        "status": "received", "_save": "저장",
                    })
                self.assertEqual(result.status_code, 403)
                self.send.assert_not_called()
                self.assert_zero_cost_ledger(label)

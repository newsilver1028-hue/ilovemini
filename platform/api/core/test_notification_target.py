"""Check owner push targets against the authenticated mobile API without delivery."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from .models import (
    LedgerEntry, Partner, PartnerBooking, PartnerStaff, PushDevice, Vehicle, VehicleOwnership,
)


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
class MaintenanceNotificationTargetTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.enterContext(patch("core.push._ensure_firebase", return_value=True))
        self.enterContext(patch("core.push.send_partner_web_push", return_value=0))
        self.send = self.enterContext(patch("firebase_admin.messaging.send_each_for_multicast"))
        self.owner, self.staff, self.other = [
            get_user_model().objects.create_user(f"target-{name}")
            for name in ("owner", "staff", "other")
        ]
        for user in (self.owner, self.staff, self.other):
            PushDevice.objects.create(user=user, installation_id=user.username, platform="android")
        self.partner = Partner.objects.create(name="알림 테스트 정비소", is_active=True)
        PartnerStaff.objects.create(
            user=self.staff, partner=self.partner, is_active=True,
            can_manage_bookings=True, can_verify_records=True,
        )

    @staticmethod
    def app(user):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}")
        return client

    def check_target(self, resource, kind, payload, initial_status):
        url = f"/api/{resource}/"
        with self.captureOnCommitCallbacks(execute=True):
            created = self.app(self.staff).post(url, payload, format="json")
            self.assertEqual(created.status_code, 201, created.data)
            self.send.assert_not_called()
        self.send.assert_called_once()
        message = self.send.call_args.args[0]
        self.assertEqual(message.tokens, [self.owner.username])
        self.assertEqual(message.data, {"type": kind, "request_id": str(created.data["id"])})
        self.assertTrue(message.notification.title)
        request_id = int(message.data["request_id"])
        member = self.app(self.owner)
        rows = member.get(url)
        self.assertEqual(rows.status_code, 200)
        row, = rows.json()
        self.assertEqual(row["id"], request_id)
        self.assertEqual(row["status"], initial_status)
        self.assertEqual(APIClient().get(url).status_code, 401)
        outsider = self.app(self.other)
        self.assertEqual(outsider.get(url).json(), [])
        respond = f"{url}{request_id}/respond/"
        decision = {"decision": "accepted"}
        self.assertEqual(outsider.post(respond, decision, format="json").status_code, 404)
        with self.captureOnCommitCallbacks(execute=True):
            result = member.post(respond, decision, format="json")
            self.assertEqual(result.status_code, 200, result.data)
        self.send.assert_called_once()
        updated, = member.get(url).json()
        self.assertEqual((updated["id"], updated["status"]), (request_id, "accepted"))

    def test_estimate_push_opens_owners_estimate_not_booking(self):
        booking = PartnerBooking.objects.create(
            pk=702, customer=self.owner, partner=self.partner,
            scheduled_at=timezone.now(), service_type="오일 교체",
        )
        self.check_target("service-estimates", "service_estimate", {
            "booking": booking.pk, "items": [{"title": "오일 필터", "amount_krw": 24000}],
        }, "sent")

    def test_recommendation_push_opens_owners_recommendation_not_ledger_entry(self):
        vehicle = Vehicle.objects.create(model_name="MINI")
        VehicleOwnership.objects.create(vehicle=vehicle, user=self.owner)
        entry = LedgerEntry.objects.create(
            pk=913, vehicle=vehicle, partner=self.partner, source="partner", kind="service",
        )
        self.check_target("maintenance-recommendations", "maintenance_recommendation", {
            "entry": entry.pk, "title": "와이퍼 교체", "due_odometer_km": 20000,
        }, "pending")

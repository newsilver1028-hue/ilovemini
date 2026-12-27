"""Member and partner API regression tests for a mixed-brand garage."""
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.test import APIClient

from .models import Partner, PartnerStaff, Vehicle


class MultiBrandBookingTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.member = APIClient()
        self.member.force_authenticate(get_user_model().objects.create_user("two-vehicle-owner"))

    def register(self, name, plate, **attributes):
        response = self.member.post("/api/vehicles/", {
            "model_name": name, "plate_number": plate, "use_relationship": "owned", **attributes,
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return response.json()

    def quote(self, vehicle):
        question = "타이어 교체 비용 얼마야?"
        with patch("core.assistant.complete") as remote:
            response = self.member.post("/api/v2/mini-assistant/turn/", {
                "request_id": str(uuid4()), "vehicle_id": vehicle["id"],
                "question": question, "guide_only": True,
            }, format="json")
            remote.assert_not_called()
        self.assertEqual(response.status_code, 200, response.data)
        result = response.json()
        self.assertEqual(result["kind"], "quote")
        self.assertEqual(result["booking_question"], question)
        self.assertFalse(result["charged"])
        return result

    def test_other_vehicle_quote_booking_calendar_and_confirmation_keep_primary_mini(self):
        mini = self.register("MINI 쿠퍼", "12가3456", manufacturer="MINI", generation="F56")
        preferences = "/api/me/preferences/"
        selected = self.member.patch(preferences, {"primary_vehicle_id": mini["id"]}, format="json")
        self.assertEqual(selected.status_code, 200, selected.data)
        other = self.register("현대 그랜저", "34나5678", manufacturer="현대")
        self.assertEqual(other["manufacturer"], "현대")
        quote = self.quote(other)

        shop = Partner.objects.create(name="테스트 타이어점", is_active=True, booking_enabled=True)
        staff = get_user_model().objects.create_user("test-booking-manager")
        PartnerStaff.objects.create(
            user=staff, partner=shop, is_active=True, can_manage_bookings=True, can_verify_records=True,
        )
        worker = APIClient()
        worker.force_authenticate(staff)
        visit = (timezone.localtime() + timedelta(days=2)).replace(hour=10, minute=0, second=0, microsecond=0)
        booking = self.member.post("/api/bookings/", {
            "partner": shop.pk, "vehicle": other["id"], "scheduled_at": visit.isoformat(),
            "service_type": "정비 점검 및 견적 문의", "customer_note": quote["booking_question"],
        }, format="json")
        self.assertEqual(booking.status_code, 201, booking.data)
        self.assertEqual(booking.data["vehicle"], other["id"])
        self.assertEqual(booking.data["vehicle_name"], "현대 그랜저")

        # The app calendar uses the bookings feed filtered by can_manage and status.
        path = f"/api/bookings/{booking.data['id']}/"
        for status in ("requested", "confirmed"):
            feed = worker.get("/api/bookings/")
            self.assertEqual(feed.status_code, 200, feed.data)
            self.assertEqual(len(feed.data), 1)
            row = feed.data[0]
            self.assertTrue(row["can_manage"])
            self.assertEqual(row["id"], booking.data["id"])
            self.assertEqual(row["status"], status)
            self.assertEqual(parse_datetime(row["scheduled_at"]), visit)
            self.assertEqual(row["vehicle"], other["id"])
            self.assertEqual(row["vehicle_name"], "현대 그랜저")
            self.assertEqual(row["vehicle_plate_number"], "34나5678")
            self.assertEqual(row["customer_note"], quote["booking_question"])
            if status == "requested":
                accepted = worker.post(path + "respond/", {"status": "confirmed"}, format="json")
                self.assertEqual(accepted.status_code, 200, accepted.data)

        confirmed = self.member.get(path).json()
        self.assertEqual(confirmed["status"], "confirmed")
        self.assertEqual(confirmed["vehicle_name"], "현대 그랜저")
        self.assertEqual(self.member.get(preferences).json()["primary_vehicle_id"], mini["id"])
        self.assertIn("MINI", self.quote(mini)["answer"])
        self.assertIn("현대", quote["answer"])
        self.assertNotIn("MINI", quote["answer"])

    def test_legacy_picker_omits_manufacturer(self):
        vehicle = self.register("현대 그랜저", "56다7890")
        self.assertEqual(vehicle["manufacturer"], "현대")
        self.assertEqual(Vehicle.objects.get(pk=vehicle["id"]).manufacturer, "현대")
        answer = self.quote(vehicle)["answer"]
        self.assertIn("현대", answer)
        self.assertNotIn("MINI", answer)

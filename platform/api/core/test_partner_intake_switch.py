"""Exercise the actual admin change list, app feed and customer write path."""
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework import serializers
from rest_framework.test import APIClient

from . import test_workshop_audit as fixture
from .models import AppRuntimeSettings, Partner, PartnerBooking, PartnerWeeklySchedule
from .serializers import PartnerBookingSerializer


@override_settings(CACHES={"default": {
    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
    "LOCATION": "booking-switch-partner_intake_switch",
}})
class PartnerIntakeSwitchTests(TestCase):
    def setUp(self):
        fixture.WorkshopAuditTests.setUp(self)
        AppRuntimeSettings.objects.get_or_create(pk=1)
        self.operator = get_user_model().objects.create_superuser("switch-admin")
        self.client.force_login(self.operator)
        self.api = APIClient()
        self.api.force_authenticate(self.owner)
        self.list_url = reverse("admin:core_partner_changelist")
        self.edit_url = reverse("admin:core_partner_change", args=[self.partner.pk])
        self.detail = f"/api/partners/{self.partner.pk}/"
        self.data = dict(partner=self.partner.pk, vehicle=self.vehicle.pk,
                         scheduled_at=self.start.isoformat(), service_type="점검")
        self.notification = self.enterContext(patch("core.push.send_booking_notification"))
        self.enterContext(patch("core.push.send_booking_status_notification"))

    def times(self):
        return self.api.get(self.detail + "booking-slots/",
                            {"date": self.day.isoformat(), "service_type": "점검"}).json()

    def post(self):
        return self.api.post("/api/bookings/", self.data, format="json")

    def switch(self, enabled):
        listing = self.client.get(self.list_url)
        self.assertContains(listing, "앱 예약")
        formset = listing.context["cl"].formset
        data = {"_save": "저장"}
        for field in formset.management_form:
            data[field.html_name] = str(field.value())
        for form in formset:
            row = form.instance
            for field in form:
                value = field.value()
                if field.name == "booking_enabled" and row.pk == self.partner.pk:
                    value = enabled
                if isinstance(value, bool):
                    if value:
                        data[field.html_name] = "on"
                elif value is not None:
                    data[field.html_name] = str(value)
        before = self.api.get("/api/app/sync/").json()["public_revision"]
        with self.captureOnCommitCallbacks(execute=True):
            result = self.client.post(self.list_url, data)
        self.assertEqual(result.status_code, 302)
        self.assertNotEqual(before, self.api.get("/api/app/sync/").json()["public_revision"])
        self.partner.refresh_from_db()
        self.other.refresh_from_db()
        self.assertEqual(self.partner.booking_enabled, enabled)
        self.assertFalse(self.other.booking_enabled)
        self.assertTrue(self.other.is_active and self.partner.is_active)
        self.assertEqual(self.api.get(self.detail).json()["booking_enabled"], enabled)
        rows = self.api.get("/api/partners/").json()
        flags = {row["id"]: row["booking_enabled"] for row in rows}
        self.assertEqual(flags[self.partner.pk], enabled)
        self.assertIs(flags[self.other.pk], False)

    def test_default_off_no_client_override_or_push(self):
        self.assertFalse(self.partner.booking_enabled)
        self.assertFalse(Partner.objects.create(name="신규 지점", is_active=True).booking_enabled)
        self.assertContains(self.client.get(self.edit_url), 'name="booking_enabled"')
        slots = self.times()
        self.assertFalse(slots["booking_enabled"])
        self.assertTrue(slots["configured"])
        self.assertEqual(slots["slots"], [])
        for url in ("/api/partners/", self.detail):
            self.assertIn("no-store", self.api.get(url)["Cache-Control"])
        self.data.update(booking_enabled=True, partner_booking_enabled=True)
        with self.captureOnCommitCallbacks(execute=True):
            rejected = self.post()
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("앱 예약", rejected.json()["partner"][0])
        self.assertFalse(PartnerBooking.objects.exists())
        self.notification.assert_not_called()

    def test_one_shop_on_off_preserves_calendar_and_existing_appointments(self):
        def hours():
            return list(PartnerWeeklySchedule.objects.filter(partner=self.partner).order_by("pk").values())
        initial_hours = hours()
        self.switch(True)
        self.assertIn(self.start.isoformat(), self.times()["slots"])
        with self.captureOnCommitCallbacks(execute=True):
            res = self.post()
        self.assertEqual(res.status_code, 201, res.content)
        self.notification.assert_called_once()
        self.assertTrue(res.json()["partner_booking_enabled"])
        url = f'/api/bookings/{res.json()["id"]}/'
        self.switch(False)
        self.assertEqual(self.times()["slots"], [])
        self.assertEqual(self.post().status_code, 400)
        self.assertFalse(self.api.get(url).json()["partner_booking_enabled"])
        self.assertEqual(hours(), initial_hours)
        staff = APIClient()
        staff.force_authenticate(self.worker)
        self.assertEqual(staff.post(url + "respond/", {"status":"confirmed"}, format="json").status_code, 200)
        self.assertEqual(self.api.post(url + "cancel/", {"cancellation_reason":"일정 변경"}, format="json").status_code, 200)
        self.assertEqual(PartnerBooking.objects.get().status, "cancelled")
        self.switch(True)
        self.assertIn(self.start.isoformat(), self.times()["slots"])

    def test_save_rechecks_state_after_form_validation(self):
        self.switch(True)
        form = PartnerBookingSerializer(data=self.data, context={"request": SimpleNamespace(user=self.owner)})
        self.assertTrue(form.is_valid(), form.errors)
        self.switch(False)
        with self.assertRaisesMessage(serializers.ValidationError, "앱 예약"):
            form.save(customer=self.owner)
        self.assertFalse(PartnerBooking.objects.exists())

    def test_detail_toggle_and_no_customer_writes(self):
        payload = dict(name=self.partner.name, is_active="on", display_order=100, _save="저장")
        for prefix in ("offers", "introduction_images"):
            payload[prefix+"-TOTAL_FORMS"] = payload[prefix+"-INITIAL_FORMS"] = 0
        self.assertEqual(self.client.post(self.edit_url, dict(payload, booking_enabled="on")).status_code, 302)
        self.assertTrue(self.api.get(self.detail).json()["booking_enabled"])
        self.assertEqual(self.api.patch(self.detail, {"booking_enabled": False}, format="json").status_code, 403)
        self.assertTrue(self.api.get(self.detail).json()["booking_enabled"])
        self.assertEqual(self.client.post(self.edit_url, payload).status_code, 302)
        self.assertFalse(self.api.get(self.detail).json()["booking_enabled"])

from datetime import time, timedelta
from io import BytesIO
from unittest.mock import patch
import os

from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from openpyxl import load_workbook

from . import test_package_settlements as packages
from .booking_schedule import available_slots, is_slot_available
from .models import OilOrder, PartnerBooking, PartnerScheduleBlock, PartnerScheduleException, PartnerWeeklySchedule
from .oil_checkout import reconcile


@override_settings(CACHES={"default": {
    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
    "LOCATION": "weekly-break-tests",
}})
class WeeklyBreakTests(TestCase):
    def setUp(self):
        packages.PackageTests.setUp(self)
        self.week = PartnerWeeklySchedule.objects.get(partner=self.partner, weekday=self.day.weekday())
        self.week.break_start, self.week.break_end = time(12), time(13)
        self.week.full_clean()
        self.week.save()
        self.at = self.start + timedelta(hours=2, minutes=30)

    def test_break_pair_and_opening_boundaries(self):
        for start, end in [(None, time(13)), (time(12), None), (time(12), time(12)),
                           (time(13), time(12)), (time(8), time(10)), (time(17), time(19))]:
            with self.subTest(start=start, end=end), self.assertRaises(ValidationError):
                self.week.break_start, self.week.break_end = start, end
                self.week.full_clean()
        self.week.break_start = self.week.break_end = None
        self.week.full_clean()

    def test_slots_match_submission_across_recurrences_and_exceptions(self):
        PartnerScheduleException.objects.create(partner=self.partner, date=self.day,
                                                opens_at=time(10), closes_at=time(17))
        for offset in (0, 7):
            with CaptureQueriesContext(connection) as queries:
                slots = available_slots(self.partner, self.day + timedelta(days=offset), "검수")["slots"]
            self.assertEqual(sum("core_partnerweeklyschedule" in q["sql"] for q in queries), 1)
            for minutes, allowed in [(-30, True), (0, False), (30, False), (60, False), (90, True)]:
                start = self.at + timedelta(days=offset, minutes=minutes)
                self.assertEqual(start.isoformat() in slots, allowed)
                self.assertEqual(is_slot_available(self.partner, start, 60)[0], allowed)
        self.assertTrue(is_slot_available(self.partner, self.at + timedelta(days=1), 60)[0])
        self.assertFalse(is_slot_available(self.partner, self.at - timedelta(hours=1), 180)[0])
        self.assertTrue(is_slot_available(self.other, self.at, 60)[0])

    def test_closed_day_and_manual_block_still_apply(self):
        later = self.at + timedelta(hours=2)
        PartnerScheduleBlock.objects.create(partner=self.partner, starts_at=later, ends_at=later+timedelta(hours=1))
        self.assertNotIn(later.isoformat(), available_slots(self.partner, self.day, "검수")["slots"])
        self.assertFalse(is_slot_available(self.partner, later, 60)[0])
        PartnerScheduleException.objects.create(partner=self.partner, date=self.day, is_closed=True)
        self.assertFalse(available_slots(self.partner, self.day, "검수")["slots"])
        self.assertFalse(is_slot_available(self.partner, self.start, 60)[0])

    def test_ordinary_booking_and_duration_extension(self):
        response = self.api.post("/api/bookings/", {"scheduled_at": self.at.isoformat(), "service_type":"검수",
            "partner":self.partner.pk, "vehicle":self.vehicle.pk}, format="json")
        self.assertContains(response, "휴게시간", status_code=400)
        booking = PartnerBooking.objects.create(partner=self.partner, customer=self.owner,
            scheduled_at=self.at - timedelta(minutes=30), service_type="검수", status="confirmed")
        response = self.client.post(reverse("partner_admin:core_partnerbooking_change",args=[booking.pk]), {
            "scheduled_at_0": str(self.day), "scheduled_at_1":"11:00:00", "duration_minutes":90,
            "status":"confirmed","assigned_resource":"","partner_note":"","_booking_version":booking.updated_at.isoformat(),
            "_save":"저장"})
        self.assertContains(response, "휴게시간")
        booking.refresh_from_db()
        self.assertEqual(booking.duration_minutes, 60)

    @patch.dict(os.environ, UM_OIL_CHECKOUT="live", PORTONE_STORE_ID="test-store",
                PORTONE_CHANNEL_KEY="test-channel", PORTONE_API_SECRET="fake", PORTONE_WEBHOOK_SECRET="fake")
    def test_prepaid_before_and_after_schedule_change(self):
        response = self.api.post(self.checkout, dict(self.data,scheduled_at=self.at.isoformat()),format="json")
        self.assertContains(response, "휴게시간", status_code=400)
        self.assertFalse(OilOrder.objects.exists())
        packages.PackageTests.prepare(self)
        payment_url = self.api.post(self.checkout, self.data, format="json").json()["url"]
        self.week.break_start = time(9,30)
        self.week.save()
        self.assertContains(self.api.post(self.checkout, self.data, format="json"), "휴게시간", status_code=409)
        self.assertContains(self.client.get(payment_url), "휴게시간", status_code=409)
        self.assertContains(self.client.get(payment_url + "?return=1"), "결제 결과 확인")
        self.assertEqual(reconcile(self.ref,self.payment), "review")
        self.assertFalse(PartnerBooking.objects.exists())

    def test_partner_edit_and_export(self):
        url = reverse("partner_admin:core_partnerweeklyschedule_change", args=[self.week.pk])
        response = self.client.post(url, {"partner":self.partner.pk, "weekday":self.day.weekday(),
            "opens_at":"09:00","closes_at":"18:00","slot_interval_minutes":"30",
            "break_start":"12:00","break_end":"13:30","_save":"저장"})
        self.assertEqual(response.status_code,302)
        self.week.refresh_from_db()
        self.assertEqual(self.week.break_end, time(13,30))
        listing = self.client.get(reverse("partner_admin:core_partnerweeklyschedule_changelist"))
        self.assertContains(listing, "-break_start")
        self.assertContains(listing, "-break_end")
        response = self.client.get(reverse("partner_admin:partner-workshop-export"))
        sheet = load_workbook(BytesIO(response.content))["주간일정"]
        rows = list(sheet.values)
        self.assertEqual(rows[0][-2:], ("휴게 시작", "휴게 종료"))
        self.assertEqual(rows[self.day.weekday()+1][-2:], ("12:00:00", "13:30:00"))

from datetime import datetime, time, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.models.query import QuerySet
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from .booking_schedule import available_slots, is_slot_available
from .models import (
    Partner, PartnerBooking as Booking, PartnerStaff, PartnerWorkOrder as Order, PartnerWorkResource as Resource,
)
from .partner_admin import partner_admin_site


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
class AssignmentTests(TestCase):
    def setUp(self):
        self.shop = Partner.objects.create(name="배정 검수", is_active=True, booking_enabled=True)
        self.staff = staff = get_user_model().objects.create_user("assignment-test")
        PartnerStaff.objects.create(partner=self.shop, user=staff, can_manage_bookings=True)
        self.client.force_login(staff)
        self.tech = self.resource("기사 1", "technician")
        self.bay = self.resource("리프트 1", "bay")
        self.day = timezone.localdate() + timedelta(days=7)
        self.start = timezone.make_aware(datetime.combine(self.day, time(10)))
        self.booking, self.order = self.create_job()
        self.board = reverse("partner_admin:workshop-board")

    def resource(self, name, kind):
        return Resource.objects.create(partner=self.shop, kind=kind, name=name)

    def create_job(self, minutes=0):
        booking = Booking.objects.create(
            partner=self.shop, scheduled_at=self.start + timedelta(minutes=minutes),
            service_type="점검", status="confirmed", duration_minutes=60,
        )
        return booking, Order.objects.create(partner=self.shop, booking=booking, status="inspecting")

    def assign(self, order, technician="", bay=None):
        return self.client.post(self.board, {
            "work_order_id": order.pk, "version": order.updated_at.isoformat(),
            "technician_name": technician, "bay": bay.pk if bay else "",
        })

    def edit_order(self, order, technician="", resource=None):
        return self.client.post(reverse("partner_admin:core_partnerworkorder_change", args=[order.pk]), {
            "_work_order_version": order.updated_at.isoformat(), "status": "inspecting",
            "technician_name": technician, "assigned_resource": resource.pk if resource else "",
            "quoted_total_krw": 0, "final_total_krw": 0, "paid_amount_krw": 0, "_save": "저장",
            "lines-TOTAL_FORMS": 0, "lines-INITIAL_FORMS": 0, "payments-TOTAL_FORMS": 0, "payments-INITIAL_FORMS": 0,
        })

    def calendar(self, booking, resource, hour=10, duration=60):
        return self.client.post(reverse("partner_admin:core_partnerbooking_change", args=[booking.pk]), {
            "_booking_version": booking.updated_at.isoformat(), "status": "confirmed",
            "scheduled_at_0": str(self.day), "scheduled_at_1": f"{hour}:00:00", "duration_minutes": duration,
            "assigned_resource": resource.pk if resource else "", "partner_note": "", "_save": "저장",
        })

    def assert_slot(self, expected):
        slots = available_slots(self.shop, self.day, "점검")["slots"]
        self.assertEqual(self.start.isoformat() in slots, expected)
        self.assertEqual(is_slot_available(self.shop, self.start, 60)[0], expected)

    def test_secondary_resource_consumes_capacity_until_released(self):
        self.resource("리프트 2", "bay")
        self.assertEqual(self.assign(self.order, self.tech.name, self.bay).status_code, 302)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.assigned_resource, self.bay)
        self.assert_slot(False)  # Both lifts exist, but the only mechanic is occupied.
        self.assertFalse(is_slot_available(self.shop, self.start, 60, resource_id=self.tech.pk)[0])
        self.resource("기사 2", "technician")
        self.assert_slot(True)
        self.order.refresh_from_db()
        self.assertEqual(self.assign(self.order).status_code, 302)
        self.booking.refresh_from_db()
        self.assertIsNone(self.booking.assigned_resource)
        self.assert_slot(False)  # An unassigned booking still blocks the shop.

    def test_app_slots_and_staff_calendar_observe_both_assignments(self):
        self.resource("리프트 2", "bay")
        self.assertEqual(self.assign(self.order, self.tech.name, self.bay).status_code, 302)
        calendar = self.client.get(reverse("partner_admin:core_partnerbooking_changelist"), {
            "scheduled_at__year": self.day.year, "scheduled_at__month": self.day.month,
        })
        self.assertContains(calendar, self.tech.name)
        self.assertContains(calendar, self.bay.name)
        url = f"/api/partners/{self.shop.pk}/booking-slots/"
        params = {"date": self.day.isoformat(), "service_type": "점검"}
        closed = self.client.get(url, params).json()
        self.assertNotIn(self.start.isoformat(), closed["slots"])
        self.assertNotIn(self.tech.name, str(closed))
        self.resource("기사 2", "technician")
        self.assertIn(self.start.isoformat(), self.client.get(url, params).json()["slots"])

    def test_overlaps_rejected_from_board_and_order_and_adjacent_allowed(self):
        self.assertEqual(self.edit_order(self.order, self.tech.name, self.bay).status_code, 302)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.assigned_resource, self.bay)
        other_bay = self.resource("리프트 2", "bay")
        other_booking, other = self.create_job(30)
        for name, bay in [("기사1", other_bay), ("다른 기사", self.bay)]:
            self.assertContains(self.assign(other, name, bay), "이미 배정", status_code=409)
            self.assertContains(self.edit_order(other, name, bay), "이미 배정")
        other_booking.refresh_from_db()
        self.assertIsNone(other_booking.assigned_resource)
        other.refresh_from_db()
        self.assertIsNone(other.assigned_resource)
        self.assertEqual(self.assign(other, "다른 기사", other_bay).status_code, 302)
        _, adjacent = self.create_job(60)
        self.assertEqual(self.assign(adjacent, self.tech.name, self.bay).status_code, 302)

    def test_calendar_edits_preserve_lift_and_block_secondary_and_extension_conflicts(self):
        self.assertEqual(self.assign(self.order, self.tech.name, self.bay).status_code, 302)
        self.assertContains(self.calendar(self.booking, self.tech), "다른 화면에서 변경")
        self.booking.refresh_from_db()
        next_tech = self.resource("기사 2", "technician")
        self.assertEqual(self.calendar(self.booking, next_tech).status_code, 302)
        self.assertContains(self.assign(self.order, "다른 기사"), "다른 화면에서 변경", status_code=409)
        self.order.refresh_from_db()
        self.assertEqual((self.order.technician_name, self.order.assigned_resource), (next_tech.name, self.bay))
        other_bay = self.resource("리프트 2", "bay")
        second, other = self.create_job(60)
        self.assertEqual(self.assign(other, next_tech.name, other_bay).status_code, 302)
        second.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertContains(self.calendar(second, other_bay, hour=10), "다른 예약이 있습니다")
        self.assertContains(self.calendar(self.booking, next_tech, duration=90), "다른 예약이 있습니다")
        self.assertEqual(self.calendar(self.booking, None).status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual((self.order.assigned_resource, self.order.technician_name), (None, ""))

    def test_walk_ins_conflict_now_and_release_on_completion_without_blocking_next_week(self):
        first = Order.objects.create(partner=self.shop)
        second = Order.objects.create(partner=self.shop)
        self.assertEqual(self.assign(first, self.tech.name, self.bay).status_code, 302)
        self.assertEqual(self.assign(second, self.tech.name).status_code, 409)
        self.assertContains(self.edit_order(second, "", self.bay), "이미 배정")
        self.assertEqual(self.assign(self.order, self.tech.name, self.bay).status_code, 302)
        Order.objects.filter(pk=first.pk).update(status="completed")
        self.assertEqual(self.assign(second, self.tech.name, self.bay).status_code, 302)

    def test_dispatch_paths_lock_shop_first_and_slot_listing_uses_constant_queries(self):
        locked = []
        original = QuerySet.select_for_update
        def track(qs, *args, **kwargs):
            locked.append(qs.model)
            return original(qs, *args, **kwargs)
        with patch.object(QuerySet, "select_for_update", track):
            self.assertEqual(self.assign(self.order, self.tech.name).status_code, 302)
            self.assertIs(locked[0], Partner)
            locked.clear()
            self.order.refresh_from_db()
            self.assertEqual(self.edit_order(self.order, self.tech.name, self.bay).status_code, 302)
            self.assertIs(locked[0], Partner)
        with CaptureQueriesContext(connection) as before:
            self.assert_slot(False)
        for offset in (60, 120, 180, 240):
            _, other = self.create_job(offset)
            self.assertEqual(self.assign(other, self.tech.name, self.bay).status_code, 302)
        with CaptureQueriesContext(connection) as after:
            self.assert_slot(False)
        self.assertEqual(len(before), len(after))

    def test_direct_admin_saves_without_forms_share_the_same_validation_and_version(self):
        request = RequestFactory().post("/partner-admin/")
        request.user = self.staff
        orders = partner_admin_site.get_model_admin(Order)
        calendar = partner_admin_site.get_model_admin(Booking)
        self.order.assigned_resource = self.bay
        self.order.technician_name = self.tech.name
        orders.save_model(request, self.order, None, True)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.assigned_resource, self.bay)
        second, other = self.create_job(60)
        other.assigned_resource = self.tech
        orders.save_model(request, other, None, True)
        second.refresh_from_db()
        second.scheduled_at = self.start
        with self.assertRaises(ValidationError):
            calendar.save_model(request, second, None, True)
        second.refresh_from_db()
        self.assertEqual(second.scheduled_at, self.start + timedelta(hours=1))
        second.assigned_resource = self.bay
        calendar.save_model(request, second, None, True)
        other.refresh_from_db()
        self.assertEqual(other.assigned_resource, self.bay)
        self.assertEqual(other.technician_name, self.tech.name)

    def test_unregistered_names_also_block_time_change_with_null_booking_resource(self):
        self.assertEqual(self.assign(self.order, "직접 입력").status_code, 302)
        second, other = self.create_job(60)
        self.assertEqual(self.assign(other, "직접입력").status_code, 302)
        second.refresh_from_db()
        self.assertIsNone(second.assigned_resource_id)
        self.assertContains(self.calendar(second, None), "다른 예약이 있습니다")

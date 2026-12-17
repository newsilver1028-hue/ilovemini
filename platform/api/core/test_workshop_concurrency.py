from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connections
from django.test import Client, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from .models import (Partner, PartnerBooking, PartnerStaff, PartnerWorkOrder, PartnerWorkResource,
                     Vehicle, VehicleOwnership)


@skipUnlessDBFeature("has_select_for_update")
class WorkshopConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.shop = Partner.objects.create(name="병렬 확인", is_active=True)
        self.visit = (timezone.localtime() + timedelta(days=4)).replace(hour=10, minute=0, second=0, microsecond=0)
        self.members = [get_user_model().objects.create_user(f"staff-{i}") for i in range(2)]
        self.browsers = []
        for member in self.members:
            PartnerStaff.objects.create(partner=self.shop, user=member, can_manage_bookings=True)
            browser = Client()
            browser.force_login(member)
            self.browsers.append(browser)

    def race(self, task):
        barrier = Barrier(2, timeout=10)
        def invoke(index):
            try:
                barrier.wait()
                return task(index)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(invoke, range(2)))

    def test_two_confirmations_only_one_status_event(self):
        visit = PartnerBooking.objects.create(partner=self.shop, scheduled_at=self.visit, status="requested")
        data = {"booking": visit.pk, "version": visit.updated_at.isoformat(), "decision": "confirmed"}
        with patch("core.push.send_booking_status_notification") as notify:
            statuses = self.race(lambda i: self.browsers[i].post(reverse("partner_admin:intake"), data).status_code)
        self.assertEqual(statuses, [302, 302])
        notify.assert_called_once()
        visit.refresh_from_db()
        self.assertEqual(visit.status, "confirmed")

    def test_concurrent_board_edits_only_one_lift_owner(self):
        bay = PartnerWorkResource.objects.create(partner=self.shop, name="1번", kind="bay")
        jobs = []
        for _ in range(2):
            visit = PartnerBooking.objects.create(partner=self.shop, scheduled_at=self.visit, status="confirmed")
            jobs.append(PartnerWorkOrder.objects.create(partner=self.shop, booking=visit, status="inspecting"))
        def assign(i):
            return self.browsers[i].post(reverse("partner_admin:workshop-board"), {
                "work_order_id": jobs[i].pk, "version": jobs[i].updated_at.isoformat(), "bay": bay.pk, "technician_name": "",
            }).status_code
        self.assertEqual(sorted(self.race(assign)), [302, 409])
        saved = PartnerWorkOrder.objects.get(assigned_resource=bay)
        self.assertEqual(PartnerBooking.objects.get(assigned_resource=bay).pk, saved.booking_id)

    def test_same_slot_only_one_booking(self):
        vehicles = []
        for i, member in enumerate(self.members):
            vehicle = Vehicle.objects.create(plate_number=f"검수000{i}", model_name="MINI")
            VehicleOwnership.objects.create(user=member, vehicle=vehicle)
            vehicles.append(vehicle)
        def book(i):
            api = APIClient()
            api.force_authenticate(self.members[i])
            return api.post("/api/bookings/", {"partner": self.shop.pk, "vehicle": vehicles[i].pk,
                "scheduled_at": self.visit.isoformat(), "service_type": "점검"}, format="json").status_code
        with patch("core.push.send_booking_notification") as notify:
            self.assertEqual(sorted(self.race(book)), [201, 400])
        notify.assert_called_once()
        self.assertEqual(PartnerBooking.objects.count(), 1)

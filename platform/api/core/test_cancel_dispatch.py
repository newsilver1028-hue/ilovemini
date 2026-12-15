"""Cancelled mobile bookings must not authorize dispatch or a shared quote."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from .models import (
    Partner, PartnerBooking, PartnerStaff, PartnerWorkOrder, PartnerWorkResource, ServiceEstimate,
)


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
class CancelDispatchTests(TestCase):
    def setUp(self):
        staff = get_user_model().objects.create_user("cancel-advisor")
        owner = get_user_model().objects.create_user("cancel-member")
        self.client.force_login(staff)
        self.app = APIClient()
        self.app.force_authenticate(owner)
        shop = Partner.objects.create(name="검수점", is_active=True)
        PartnerStaff.objects.create(partner=shop, user=staff, is_active=True, can_manage_bookings=True)
        self.booking = PartnerBooking.objects.create(
            partner=shop, customer=owner, scheduled_at=timezone.now(), status="confirmed", service_type="점검",
        )
        self.bay = PartnerWorkResource.objects.create(partner=shop, kind="bay", name="작업대 1")
        self.order = PartnerWorkOrder.objects.create(
            partner=shop, booking=self.booking, plate_number="검수0001", status="received",
            assigned_resource=self.bay, technician_name="기존 담당자", quoted_total_krw=30000,
        )
        self.share_url = reverse("partner_admin:partner-workorder-quote-share", args=[self.order.pk])

    def cancel(self):
        with patch("core.push.send_booking_cancel_notification", return_value=1):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.app.post(f"/api/bookings/{self.booking.pk}/cancel/",
                                         {"cancellation_reason": "일정 변경"}, format="json")
        self.assertEqual(response.status_code, 200)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, "cancelled")

    def test_cancel_keeps_order_and_previous_dispatch_but_blocks_stale_form(self):
        url = reverse("partner_admin:workshop-board")
        self.assertContains(self.client.get(url), "배정 변경")
        before = self.order.updated_at
        self.cancel()
        for group in ("technician", "bay"):
            board = self.client.get(url, {"group": group})
            self.assertContains(board, "검수0001")
            self.assertContains(board, "예약 취소 · 배정 불가")
            self.assertNotContains(board, "배정 변경")
        response = self.client.post(url, {
            "work_order_id": self.order.pk, "version": before.isoformat(),
            "technician_name": "다른 담당자", "bay": "",
        })
        self.assertContains(response, "연결된 예약이 취소", status_code=409)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "received")
        self.assertEqual(self.order.technician_name, "기존 담당자")
        self.assertEqual(self.order.assigned_resource_id, self.bay.pk)
        self.assertEqual(self.order.updated_at, before)

    def test_cancel_blocks_existing_and_new_links_and_both_decisions(self):
        public = Client()
        url = self.client.post(self.share_url).json()["url"]
        self.assertEqual(public.get(url).status_code, 200)
        self.order.refresh_from_db()
        before = self.order.updated_at
        self.cancel()
        self.assertEqual(public.get(url).status_code, 404)
        for decision in ("approved", "declined"):
            self.assertEqual(public.post(url, {"decision": decision}).status_code, 404)
        self.assertEqual(self.client.post(self.share_url).status_code, 409)
        self.order.refresh_from_db()
        self.assertEqual(self.order.updated_at, before)
        self.assertEqual((self.order.status, self.order.quote_status), ("waiting_approval", "sent"))
        self.assertIsNone(self.order.quote_responded_at)
        self.assertEqual(self.order.quote_shares.count(), 1)

    def test_cancel_blocks_read_only_estimate_share(self):
        estimate = ServiceEstimate.objects.create(booking=self.booking, status="sent", total_krw=30000)
        endpoint = reverse("partner_admin:partner-estimate-quote-share", args=[estimate.pk])
        url = self.client.post(endpoint).json()["url"]
        public = Client()
        self.assertEqual(public.get(url).status_code, 200)
        self.cancel()
        self.assertEqual(public.get(url).status_code, 404)
        self.assertEqual(self.client.post(endpoint).status_code, 409)

    def test_active_booking_quote_still_accepts_response(self):
        url = self.client.post(self.share_url).json()["url"]
        self.assertEqual(Client().post(url, {"decision": "approved"}).status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual((self.order.status, self.order.quote_status), ("in_progress", "approved"))

    def test_cancel_also_blocks_direct_edit_but_allows_closing_as_cancelled(self):
        self.cancel()
        url = reverse("partner_admin:core_partnerworkorder_change", args=[self.order.pk])
        data = {"_work_order_version": self.order.updated_at.isoformat(), "status": "received",
                "quoted_total_krw": 30000, "final_total_krw": 0, "paid_amount_krw": 0, "_save": "저장",
                "lines-TOTAL_FORMS": 0, "lines-INITIAL_FORMS": 0,
                "payments-TOTAL_FORMS": 0, "payments-INITIAL_FORMS": 0}
        self.assertContains(self.client.post(url, dict(data, technician_name="변경 시도")), "연결된 예약이 취소")
        self.assertContains(self.client.post(url, dict(data, status="in_progress")), "연결된 예약이 취소")
        self.order.refresh_from_db()
        self.assertEqual((self.order.technician_name, self.order.status), ("기존 담당자", "received"))
        self.assertEqual(self.client.post(url, dict(data, status="cancelled")).status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "cancelled")

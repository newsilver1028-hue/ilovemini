from datetime import timedelta
from html import unescape
import re

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import (
    Partner, PartnerBooking, PartnerFinancialEntry, PartnerStaff,
    PartnerWorkOrder, PartnerWorkResource, Vehicle,
)


class WorkshopDeskTests(TestCase):
    def setUp(self):
        self.shop = Partner.objects.create(name="정비 테스트", is_active=True)
        self.other = Partner.objects.create(name="타 업체", is_active=True)
        self.worker = get_user_model().objects.create_user("desk_worker")
        PartnerStaff.objects.create(user=self.worker, partner=self.shop, is_active=True, can_manage_bookings=True)
        self.client.force_login(self.worker)
        self.today = timezone.localtime().replace(hour=10, minute=0, second=0, microsecond=0)
        self.last_month = self.today.replace(day=1) - timedelta(days=1)
        self.home = reverse("partner_admin:index")
        self.report = reverse("partner_admin:partner-operations-report")
        self.orders = reverse("partner_admin:core_partnerworkorder_changelist")
        self.visits = reverse("partner_admin:core_partnerbooking_changelist")
        self.add = reverse("partner_admin:core_partnerworkorder_add")

    def booking(self, status="confirmed", **kwargs):
        return PartnerBooking.objects.create(status=status, partner=kwargs.pop("partner", self.shop),
            scheduled_at=kwargs.pop("scheduled_at", self.today), service_type="점검", **kwargs)

    def follow_metric(self, label, source=None):
        html = self.client.get(source or self.home).content.decode()
        href = re.search(r'<a [^>]*href="([^"]+)"[^>]*>\s*<span>' + re.escape(label) + r'</span>', html)
        self.assertIsNotNone(href, label)
        response = self.client.get(unescape(href[1]))
        self.assertEqual(response.status_code, 200, response.get("Location"))
        return list(response.context["cl"].queryset)

    def test_visits_scoped_to_local_day_sorted_and_excluding_cancellations(self):
        late = self.booking("requested", scheduled_at=self.today.replace(hour=23))
        early = self.booking("completed", scheduled_at=self.today.replace(hour=0))
        self.booking("rejected")
        self.booking("cancelled")
        self.booking(partner=self.other)
        self.booking(scheduled_at=self.today + timedelta(days=1))
        self.assertEqual(self.client.get(self.home).context["partner_dashboard"]["today_bookings"], 2)
        self.assertEqual(self.follow_metric("오늘 예약"), [early, late])

    def test_booking_to_order_prefills_only_authorized_unassigned_confirmed_booking(self):
        vehicle = Vehicle.objects.create(plate_number="검수0123", model_name="MINI", current_odometer_km=12000)
        booking = self.booking(vehicle=vehicle, contact_phone="010-0000-0000", customer_note="진단")
        link = f"{self.add}?from_booking={booking.pk}"
        self.assertContains(self.client.get(self.visits, {"visit": "today"}), link)
        page = self.client.get(link)
        form = page.context["adminform"].form
        self.assertEqual(form.initial["partner"], self.shop.pk)
        self.assertEqual(form.initial["booking"], booking.pk)
        self.assertEqual(form.initial["odometer_km"], 12000)
        self.assertEqual(form.initial["plate_number"], vehicle.plate_number)
        self.assertEqual(form.initial["contact_phone"], booking.contact_phone)
        self.assertIn("진단", form.initial["customer_concern"])
        self.assertFalse(PartnerWorkOrder.objects.exists())
        for row in [self.booking(partner=self.other), self.booking("cancelled"), self.booking("requested")]:
            self.assertEqual(self.client.get(self.add, {"from_booking":row.pk}).status_code, 404)
        order = PartnerWorkOrder.objects.create(partner=self.shop, booking=booking)
        self.assertEqual(self.client.get(link).status_code, 404)
        self.assertContains(self.client.get(self.visits, {"visit":"today"}),
                            reverse("partner_admin:core_partnerworkorder_change", args=[order.pk]))

    def test_booking_intake_posts_once_and_does_not_complete_booking(self):
        vehicle = Vehicle.objects.create(plate_number="검수1234", model_name="MINI", current_odometer_km=12000)
        booking = self.booking(vehicle=vehicle, contact_phone="010-0000-0000")
        link = f"{self.add}?from_booking={booking.pk}"
        form = self.client.get(link).context["adminform"].form
        post = {**form.initial, "status":"received", "quoted_total_krw":0, "final_total_krw":0,
                "paid_amount_krw":0, "_save":"저장", "lines-TOTAL_FORMS":0,
                "lines-INITIAL_FORMS":0, "payments-TOTAL_FORMS":0, "payments-INITIAL_FORMS":0}
        self.assertEqual(self.client.post(link, post).status_code, 302)
        self.assertEqual(self.client.post(link, post).status_code, 200)
        saved = PartnerWorkOrder.objects.get()
        booking.refresh_from_db()
        self.assertEqual(booking.status, "confirmed")
        self.assertEqual((saved.partner, saved.vehicle, saved.booking), (self.shop, vehicle, booking))

    def test_cancelled_while_entering_intake(self):
        booking = self.booking()
        link = f"{self.add}?from_booking={booking.pk}"
        self.assertEqual(self.client.get(link).status_code, 200)
        PartnerBooking.objects.filter(pk=booking.pk).update(status="cancelled")
        page = self.client.post(link, {"partner": self.shop.pk, "booking": booking.pk, "status":"received",
            "quoted_total_krw":0, "final_total_krw":0, "paid_amount_krw":0, "_save":"저장",
            "lines-TOTAL_FORMS":0, "lines-INITIAL_FORMS":0, "payments-TOTAL_FORMS":0, "payments-INITIAL_FORMS":0})
        self.assertContains(page, "예약 상태가 변경")
        self.assertFalse(PartnerWorkOrder.objects.exists())

    def test_positive_balances_do_not_offset_other_work_or_include_cancelled(self):
        due = PartnerWorkOrder.objects.create(partner=self.shop, status="completed",
            final_total_krw=100000, paid_amount_krw=40000)
        advance = PartnerWorkOrder.objects.create(partner=self.shop, status="in_progress", paid_amount_krw=90000)
        old = PartnerWorkOrder.objects.create(partner=self.shop, status="completed", final_total_krw=15000)
        PartnerWorkOrder.objects.filter(pk=old.pk).update(created_at=self.last_month)
        PartnerWorkOrder.objects.create(partner=self.shop, status="cancelled", final_total_krw=60000)
        PartnerWorkOrder.objects.create(partner=self.other, final_total_krw=200000)
        dashboard = self.client.get(self.home).context["partner_dashboard"]
        self.assertEqual((dashboard["receivable"], dashboard["excess"], dashboard["due_count"]), (75000,90000,2))
        self.assertEqual(self.follow_metric("진행 중 작업"), [advance])
        self.assertEqual(self.follow_metric("미수 작업 · 전체 기간"), [due, old])
        self.assertEqual(self.follow_metric("작업 미수 잔액", self.report), [due])
        self.assertEqual(self.follow_metric("선수·초과 수납", self.report), [advance])
        monthly = self.client.get(self.report)
        self.assertEqual((monthly.context["receivable"], monthly.context["excess"]), (60000, 90000))
        self.assertContains(self.client.get(self.orders, {"flow":"due"}), "미수 60,000원")

    def test_search_preserves_scope_and_filters(self):
        resource = PartnerWorkResource.objects.create(partner=self.shop, name="검수리프트")
        row = PartnerWorkOrder.objects.create(partner=self.shop, technician_name="정비장",
            assigned_resource=resource, contact_phone="010-0000-1234", status="waiting_approval")
        PartnerWorkOrder.objects.create(partner=self.other, technician_name="정비장", contact_phone=row.contact_phone)
        PartnerWorkOrder.objects.create(partner=self.shop, status="completed", technician_name="정비장", contact_phone=row.contact_phone)
        self.assertEqual(self.follow_metric("고객 승인 대기"), [row])
        for query in ("정비장", "검수리프트", "01000001234", f"WO-{row.pk}", f"WO-{self.today:%y%m%d}-{row.pk:05d}"):
            with self.subTest(term=query):
                response = self.client.get(self.orders, {"flow":"active", "q":query})
                self.assertEqual(list(response.context["cl"].queryset), [row])
        self.assertFalse(self.client.get(self.orders, {"q":"WO-991332-00001"}).context["cl"].queryset.exists())

    def test_monthly_ledger_drilldown(self):
        for kind, label in (("income", "이번 달 장부 입금"), ("expense", "이번 달 장부 경비")):
            row = PartnerFinancialEntry.objects.create(partner=self.shop,kind=kind,amount_krw=1000)
            PartnerFinancialEntry.objects.create(partner=self.shop,kind=kind,amount_krw=500,occurred_at=self.last_month.date())
            self.assertEqual(self.follow_metric(label), [row])

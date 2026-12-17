from datetime import datetime, timedelta, timezone as dt_timezone
from io import BytesIO

from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from . import test_workshop_audit as fixtures
from .test_settlement_booking_links import paid_booking
from .models import (PartnerBooking, PartnerCustomer, PartnerPackageSettlement as Entry,
                     PartnerPart, PartnerPayment, PartnerStockMovement, PartnerWorkOrder)


class PartnerBookingHoldTests(TestCase):
    def setUp(self):
        fixtures.WorkshopAuditTests.setUp(self)

    def complete(self, booking):
        return self.client.post(reverse("partner_admin:core_partnerbooking_change", args=[booking.pk]), {
            "scheduled_at_0": str(self.day), "scheduled_at_1": "09:00:00",
            "duration_minutes": booking.duration_minutes, "assigned_resource": "",
            "status": "completed", "partner_note": "", "_save": "저장",
            "_booking_version": booking.updated_at.isoformat(),
        })

    def test_payment_held_after_opening_form_cannot_complete(self):
        booking = fixtures.WorkshopAuditTests.booking(self)
        entry = Entry.objects.create(partner=self.partner, booking=booking, reference="um-test", labor=10000)
        self.client.get(reverse("partner_admin:core_partnerbooking_change", args=[booking.pk]))
        for state in (Entry.State.REVIEW, Entry.State.VOID):
            with self.subTest(state=state):
                Entry.objects.filter(pk=entry.pk).update(state=state)
                with self.captureOnCommitCallbacks() as callbacks:
                    response = self.complete(booking)
                self.assertContains(response, "결제 상태를 먼저 확인하세요.")
                self.assertFalse(callbacks)
                booking.refresh_from_db()
                entry.refresh_from_db()
                self.assertEqual(booking.status, PartnerBooking.Status.CONFIRMED)
                self.assertEqual(entry.state, state)
                self.assertIsNone(entry.completed_at)

    def test_ordinary_and_open_prepaid_bookings_can_complete(self):
        ordinary = fixtures.WorkshopAuditTests.booking(self)
        self.assertEqual(self.complete(ordinary).status_code, 302)
        ordinary.refresh_from_db()
        self.assertEqual(ordinary.status, PartnerBooking.Status.COMPLETED)
        prepaid = fixtures.WorkshopAuditTests.booking(self)
        entry = paid_booking(prepaid)
        self.assertEqual(self.complete(prepaid).status_code, 302)
        entry.refresh_from_db()
        self.assertEqual(entry.state, Entry.State.DUE)
        self.assertEqual(PartnerWorkOrder.objects.get(booking=prepaid).verified_entry.amount_krw, 165000)

    def test_queue_and_export_show_korean_dates_without_changing_work_order_id(self):
        at = datetime(2024, 12, 31, 15, 20, tzinfo=dt_timezone.utc)
        PartnerBooking.objects.create(partner=self.partner, customer=self.owner, scheduled_at=self.start,
                                      requested_at=at, service_type="검수")
        customer = PartnerCustomer.objects.create(partner=self.partner, name="고객")
        PartnerCustomer.objects.filter(pk=customer.pk).update(created_at=at)
        order = PartnerWorkOrder.objects.create(partner=self.partner, customer=customer)
        PartnerWorkOrder.objects.filter(pk=order.pk).update(created_at=at, updated_at=at)
        part = PartnerPart.objects.create(partner=self.partner, name="필터")
        movement = PartnerStockMovement.objects.create(partner=self.partner, part=part, direction="in", quantity=1)
        PartnerStockMovement.objects.filter(pk=movement.pk).update(created_at=at)
        PartnerPayment.objects.create(partner=self.partner, work_order=order, amount_krw=1000, method="cash",
                                      provider_transaction_id="demo", paid_at=at, status="cancelled",
                                      cancelled_amount_krw=1000, cancelled_at=at + timedelta(minutes=3))
        dashboard = self.client.get(reverse("partner_admin:index"))
        self.assertContains(dashboard, "01-01 00:20 변경")
        self.assertContains(dashboard, "01-01 00:20 요청")
        response = self.client.get(reverse("partner_admin:partner-workshop-export"))
        book = load_workbook(BytesIO(response.content))
        self.assertEqual(book["고객"]["I2"].value, "2025-01-01")
        self.assertEqual(book["작업지시"]["A2"].value, f"WO-241231-{order.pk:05d}")
        for sheet, cell in (("작업지시","C2"), ("재고이동","A2"), ("POS결제","D2")):
            self.assertEqual(book[sheet][cell].value, "2025-01-01 00:20")
        self.assertEqual(book["POS결제"]["E2"].value, "2025-01-01 00:23")

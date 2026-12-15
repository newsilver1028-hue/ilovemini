from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from . import test_workshop_audit as fixture
from .models import (
    LedgerEntry, PartnerBooking, PartnerPackageSettlement, PartnerPart,
    PartnerStockMovement, PartnerWorkOrder, PartnerWorkOrderLine,
)


class WorkOrderBookingSyncTests(TestCase):
    def setUp(self):
        fixture.WorkshopAuditTests.setUp(self)
        self.booking = fixture.WorkshopAuditTests.booking(self)
        self.order = PartnerWorkOrder.objects.create(
            partner=self.partner, booking=self.booking, vehicle=self.vehicle, status="in_progress",
        )
        self.url = reverse("partner_admin:core_partnerworkorder_change", args=[self.order.pk])
        self.data = {
            "_work_order_version": self.order.updated_at.isoformat(),
            "status": "completed", "quoted_total_krw": 0, "final_total_krw": 0,
            "paid_amount_krw": 0, "_save": "저장",
            "lines-TOTAL_FORMS": 0, "lines-INITIAL_FORMS": 0,
            "payments-TOTAL_FORMS": 0, "payments-INITIAL_FORMS": 0,
        }

    def prepaid(self, state="open"):
        return PartnerPackageSettlement.objects.create(
            partner=self.partner, booking=self.booking, reference="um-test",
            labor=44000, filters=22000, state=state,
        )

    def complete(self, notifications):
        with patch("core.push.send_booking_status_notification") as notify:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(self.url, self.data)
                notify.assert_not_called()
            self.assertEqual(notify.call_count, notifications)
            if notifications:
                self.assertEqual(notify.call_args.args[0].pk, self.booking.pk)
        self.order.refresh_from_db()
        self.booking.refresh_from_db()
        return response

    def test_prepaid_completion_creates_one_record_and_marks_due(self):
        prepaid = self.prepaid()
        self.assertEqual(self.complete(1).status_code, 302)
        prepaid.refresh_from_db()
        self.assertEqual((self.order.status, self.booking.status, prepaid.state),
                         ("completed", "completed", "due"))
        self.assertIsNotNone(prepaid.completed_at)
        self.assertEqual(LedgerEntry.objects.count(), 1)
        self.assertFalse(self.order.payments.exists())

    def test_ordinary_booking_completion(self):
        self.assertEqual(self.complete(1).status_code, 302)
        self.assertEqual(self.booking.status, "completed")
        self.assertFalse(PartnerPackageSettlement.objects.exists())

    def test_already_completed_booking_is_not_saved_or_notified_again(self):
        self.booking.status = "completed"
        self.booking.save()
        previous = self.booking.updated_at
        self.assertEqual(self.complete(0).status_code, 302)
        self.assertEqual(self.booking.updated_at, previous)
        self.assertEqual(self.order.status, "completed")

    def test_held_or_void_prepaid_blocks_completion(self):
        prepaid = self.prepaid()
        for state in ("review", "void"):
            with self.subTest(state=state):
                PartnerPackageSettlement.objects.filter(pk=prepaid.pk).update(state=state)
                self.assertContains(self.complete(0), "결제 상태를 먼저 확인하세요.")
                prepaid.refresh_from_db()
                self.assertEqual((self.order.status, self.booking.status, prepaid.state),
                                 ("in_progress", "confirmed", state))
                self.assertFalse(LedgerEntry.objects.exists())

    def test_unconfirmed_bookings_cannot_be_completed(self):
        for status in ("requested", "rejected", "cancelled"):
            with self.subTest(status=status):
                PartnerBooking.objects.filter(pk=self.booking.pk).update(status=status)
                self.assertContains(self.complete(0), "예약 상태를 확인해 주세요.")
                self.assertEqual((self.order.status, self.booking.status), ("in_progress", status))
                self.assertFalse(LedgerEntry.objects.exists())

    def test_stock_shortage_leaves_booking_and_settlement_pending(self):
        prepaid = self.prepaid()
        part = PartnerPart.objects.create(partner=self.partner, name="필터", stock_quantity=0)
        line = PartnerWorkOrderLine.objects.create(
            work_order=self.order, part=part, kind="part", description="필터", quantity=1, unit_price_krw=22000,
        )
        self.data.update({
            "lines-TOTAL_FORMS": 1, "lines-INITIAL_FORMS": 1,
            "lines-0-id": line.pk, "lines-0-kind": "part", "lines-0-part": part.pk,
            "lines-0-description": "필터", "lines-0-quantity": 1, "lines-0-unit": "개",
            "lines-0-unit_price_krw": 22000, "lines-0-sort_order": 0,
        })
        self.assertEqual(self.complete(0).status_code, 302)
        prepaid.refresh_from_db()
        self.assertEqual((self.order.status, self.booking.status, prepaid.state),
                         ("in_progress", "confirmed", "open"))
        self.assertIsNone(prepaid.completed_at)
        self.assertFalse(PartnerStockMovement.objects.exists())
        self.assertFalse(LedgerEntry.objects.exists())

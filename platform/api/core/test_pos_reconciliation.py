"""Exercise the shop POS receiver and its effects on receipts and business days."""
import hashlib
from datetime import datetime, time, timedelta, timezone as dt_timezone

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import test_workshop_receipts as receipts
from .models import (
    PartnerBooking, PartnerDailyClose as Close, PartnerFinancialEntry, PartnerPackageSettlement,
    PartnerPayment as Payment, PartnerPosIntegration, PartnerWorkOrder as Order, WorkshopReceipt,
)
from .partner_accounting import daily_collections, pos_totals


class PosReconciliationTests(TestCase):
    job_for = receipts.ReceiptTests.job_for
    body = receipts.ReceiptTests.body

    def setUp(self):
        receipts.ReceiptTests.setUp(self)
        self.job.paid_amount_krw = 0
        self.job.save(update_fields=["paid_amount_krw"])
        self.day = timezone.localdate()
        self.integration = PartnerPosIntegration.objects.create(
            partner=self.shop, provider_name="Fixture", is_active=True,
            token_hash=hashlib.sha256(b"pos-test-token").hexdigest(),
        )
        self.sale = dict(event_id="sale-1", work_order_id=self.job.pk, status="approved",
                         method="card", amount_krw=20000)

    def post_event(self, **changes):
        return self.client.post(reverse("partner_pos_event"), self.sale | changes,
                                content_type="application/json", HTTP_AUTHORIZATION="Bearer pos-test-token")

    def accounting(self):
        return {
            model.__name__: list(model.objects.order_by("pk").values())
            for model in (Order, Payment, PartnerFinancialEntry, WorkshopReceipt, Close, PartnerPackageSettlement)
        }

    def rejected(self, *, code=None, **changes):
        before = self.accounting()
        response = self.post_event(**changes)
        self.assertIn(response.status_code, range(400, 500), response.content)
        if code is not None:
            self.assertEqual(response.status_code, code, response.content)
        self.assertEqual(self.accounting(), before)

    def accepted(self, *, duplicate=False, **changes):
        before = self.accounting() if duplicate else None
        response = self.post_event(**changes)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIs(response.json()["duplicate"], duplicate)
        if duplicate:
            self.assertEqual(self.accounting(), before)
        return response.json()["payment_id"]

    def manual(self, amount):
        response = self.client.post(self.url, self.body(method="card", amount=amount))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(WorkshopReceipt.objects.get().entry.amount_krw, amount)

    def test_delayed_pos_cannot_double_a_fully_collected_manual_payment(self):
        self.manual(50000)
        close = Close.objects.create(partner=self.shop, business_date=self.day, counted_card_krw=50000)
        self.rejected(code=409, amount_krw=50000)
        close.refresh_from_db()
        self.assertIsNone(close.reopened_at)
        self.assertEqual(daily_collections(close)["expected"], 50000)

    def test_split_manual_and_two_pos_payments_replay_then_single_full_reversal(self):
        self.manual(10000)
        first = self.accepted()
        self.accepted(event_id="sale-2", method="transfer")
        self.job.refresh_from_db()
        self.assertEqual(self.job.paid_amount_krw, 50000)
        self.assertEqual(self.accepted(duplicate=True), first)
        start = timezone.now()
        self.assertEqual(self.accepted(status="cancelled"), first)
        payment = Payment.objects.get(pk=first)
        self.assertLessEqual(start, payment.cancelled_at)
        self.assertLessEqual(payment.cancelled_at, timezone.now())
        self.accepted(status="cancelled", duplicate=True)
        self.accepted(duplicate=True)
        self.job.refresh_from_db()
        self.assertEqual(self.job.paid_amount_krw, 30000)
        close = Close(partner=self.shop, business_date=self.day, **pos_totals(self.shop.pk, self.day))
        totals = daily_collections(close)
        self.assertEqual((totals["manual"], totals["refund"], totals["expected"]), (10000, 20000, 30000))

    def test_reject_one_won_over_remaining_after_mixed_payments(self):
        self.manual(10000)
        self.accepted()
        self.rejected(code=409, event_id="sale-2", amount_krw=20001)

    def test_prepaid_has_no_local_balance_until_extras_are_added(self):
        booking = PartnerBooking.objects.create(partner=self.shop, customer=self.worker, status="completed",
                                                service_type="오일", scheduled_at=timezone.now())
        PartnerPackageSettlement.objects.create(partner=self.shop, booking=booking, reference="um-pos-fixture",
                                                labor=44000, filters=22000, state="due")
        self.job.booking = booking
        self.job.final_total_krw = 0
        self.job.save()
        self.rejected(code=409, amount_krw=66000, extra_only=True)
        self.job.final_total_krw = 20000
        self.job.save(update_fields=["final_total_krw"])
        self.rejected(code=409)
        self.rejected(code=409, extra_only=False)
        self.rejected(code=409, extra_only="true")
        self.accepted(extra_only=True)
        self.assertEqual(PartnerPackageSettlement.objects.get().state, "due")
        self.assertEqual(pos_totals(self.shop.pk, self.day)["expected_card_krw"], 20000)

    def test_cancelled_order_rejects_new_payment(self):
        cancelled = self.job_for(status=Order.Status.CANCELLED)
        self.rejected(code=409, work_order_id=cancelled.pk)

    def test_reject_conflicting_replays_partial_cancellation_and_unknown_status(self):
        self.accepted()
        other = self.job_for()
        foreign = self.job_for(partner=self.other)
        for changes in (
            {"amount_krw": 20001}, {"method": "transfer"}, {"work_order_id": other.pk},
            {"status": "cancelled", "work_order_id": other.pk},
            {"status": "cancelled", "cancelled_amount_krw": 10000},
            {"status": "cancelled", "event_id": "unknown"},
            {"status": "pending", "event_id": "sale-2"},
            {"event_id": "foreign", "work_order_id": foreign.pk},
        ):
            with self.subTest(changes=changes):
                self.rejected(**changes)

    def test_provider_rename_does_not_change_event_identity(self):
        payment_id = self.accepted()
        self.integration.provider_name = "New display name"
        self.integration.save(update_fields=["provider_name"])
        self.assertEqual(self.accepted(duplicate=True), payment_id)
        self.assertEqual(self.accepted(status="cancelled"), payment_id)
        self.accepted(status="cancelled", duplicate=True)
        self.job.refresh_from_db()
        self.assertEqual(self.job.paid_amount_krw, 0)
        self.assertEqual(Payment.objects.get().status, Payment.Status.CANCELLED)

    def test_transaction_id_can_be_reused_by_another_shop(self):
        other_sale = Payment.objects.create(
            partner=self.other, work_order=self.job_for(partner=self.other, paid_amount_krw=20000),
            provider_name=self.integration.provider_name, provider_transaction_id=self.sale["event_id"],
            method="card", amount_krw=20000,
        )
        self.assertNotEqual(self.accepted(), other_sale.pk)
        self.accepted(status="cancelled")
        other_sale.refresh_from_db()
        self.assertEqual(other_sale.status, Payment.Status.APPROVED)
        self.assertEqual(other_sale.work_order.paid_amount_krw, 20000)

    def test_invalid_or_earlier_cancellation_time_does_not_modify_payments_or_closes(self):
        paid = timezone.now() - timedelta(hours=1)
        self.accepted(paid_at=paid.isoformat())
        day = timezone.localdate(paid)
        Close.objects.create(partner=self.shop, business_date=day, **pos_totals(self.shop.pk, day))
        for stamp in ((paid - timedelta(seconds=1)).isoformat(), "not-a-date"):
            with self.subTest(stamp=stamp):
                self.rejected(code=400, status="cancelled", cancelled_at=stamp)

    def test_late_refund_uses_local_cancellation_day_and_reopens_only_that_close(self):
        paid_day = self.day - timedelta(days=2)
        paid = timezone.make_aware(datetime.combine(paid_day, time(23, 55)))
        cancelled = paid + timedelta(minutes=10)
        refund_day = timezone.localdate(cancelled)
        self.accepted(paid_at=paid.isoformat())
        for day in (paid_day, refund_day, self.day):
            Close.objects.create(partner=self.shop, business_date=day, **pos_totals(self.shop.pk, day))
        # Wire date is still the previous UTC day at 00:05 in Seoul.
        stamp = cancelled.astimezone(dt_timezone.utc).isoformat().replace("+00:00", "Z")
        self.accepted(status="cancelled", cancelled_at=stamp)
        self.assertEqual(Payment.objects.get().cancelled_at, cancelled)
        self.assertEqual(Close.objects.get(business_date=paid_day).expected_card_krw, 20000)
        self.assertEqual(Close.objects.get(business_date=refund_day).expected_refund_krw, 20000)
        self.assertEqual(Close.objects.get(business_date=self.day).expected_refund_krw, 0)
        self.assertEqual(Close.objects.get(reopened_at__isnull=False).business_date, refund_day)
        self.accepted(status="cancelled", cancelled_at=stamp, duplicate=True)

    def test_partial_manual_equal_tender_requires_distinct_payment_confirmation(self):
        self.manual(20000)
        self.rejected(code=409)
        self.rejected(code=409, separate_payment="true")
        self.accepted(separate_payment=True)
        self.rejected(code=409, event_id="excess", separate_payment=True)

    def test_unfinished_job_invalid_dates_and_future_events_leave_ledger_untouched(self):
        received = self.job_for(status=Order.Status.RECEIVED)
        self.rejected(code=409, work_order_id=received.pk)
        future = (timezone.now() + timedelta(hours=1)).isoformat()
        for stamp in (future, "bad", "", None):
            self.rejected(code=400, paid_at=stamp)
        self.accepted()
        self.rejected(code=400, status="cancelled", cancelled_at=future)

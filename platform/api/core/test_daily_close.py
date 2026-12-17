"""Daily reconciliation must cover manual receipts as well as POS events."""
import hashlib
from datetime import timedelta

from django.contrib.admin.models import LogEntry
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import test_workshop_receipts as fixtures
from .models import (
    PartnerDailyClose as Close, PartnerFinancialEntry as Entry, PartnerPayment as Payment,
    PartnerPosIntegration, WorkshopReceipt,
)
from .partner_accounting import daily_collections


class DailyCloseTests(TestCase):
    job_for = fixtures.ReceiptTests.job_for
    body = fixtures.ReceiptTests.body

    def setUp(self):
        fixtures.ReceiptTests.setUp(self)
        self.job.final_total_krw = 380000
        self.job.paid_amount_krw = 0
        self.job.completed_at = timezone.now()
        self.job.save()
        self.day = timezone.localdate()
        self.add = reverse("partner_admin:core_partnerdailyclose_add")
        for method, amount in (("card", 520000), ("cash", 85000), ("transfer", 88000)):
            Payment.objects.create(
                partner=self.shop, work_order=self.job_for(), amount_krw=amount,
                method=method, provider_transaction_id="fixture-" + method,
            )
        self.client.post(self.url, self.body(method="card", amount=100000))
        self.totals = dict(partner=self.shop.pk, business_date=self.day.isoformat(),
                           counted_cash_krw=85000, counted_card_krw=620000, counted_transfer_krw=88000,
                           counted_refund_krw=0, note="현장 검수", _save="저장")

    def close_day(self):
        res = self.client.post(self.add, self.totals)
        self.assertEqual(res.status_code, 302)
        self.close = Close.objects.get()
        self.assertEqual(self.close.closed_by, self.worker)
        self.change = reverse("partner_admin:core_partnerdailyclose_change", args=[self.close.pk])
        self.reopen = reverse("partner_admin:partner-daily-reopen", args=[self.close.pk])
        screen = self.client.get(self.change)
        self.assertEqual(screen.context["collections"]["expected"], 793000)
        self.assertEqual(screen.context["collections"]["difference"], 0)
        self.assertContains(screen, "마감 다시 열기")
        self.version = screen.context["close_version"]

    def test_per_method_check_including_equal_net_wrong_method_and_refunds(self):
        form = self.client.get(self.add).context["adminform"].form
        self.assertEqual(form.initial["partner"], self.shop.pk)
        self.assertEqual(form.initial["business_date"], self.day)
        for changes in (
            {"counted_cash_krw": 84000},
            {"counted_cash_krw": 84000, "counted_card_krw": 621000},
            {"counted_cash_krw": 86000, "counted_refund_krw": 1000},
        ):
            res = self.client.post(self.add, {**self.totals, **changes})
            self.assertContains(res, "저장하지 않았습니다")
            self.assertEqual(res.context["collections"]["expected"], 793000)
            for field in changes:
                self.assertIn(field, res.context["adminform"].form.errors)
            self.assertFalse(Close.objects.exists())
        self.close_day()
        self.assertEqual(self.client.post(self.add, self.totals).status_code, 200)
        self.assertEqual(Close.objects.count(), 1)

    def test_closed_day_stops_collection_void_and_backdated_income(self):
        extra = self.body(method="cash", amount=20000)
        token = self.client.get(self.detail).context["page"][0].token
        self.close_day()
        self.assertContains(self.client.get(self.detail), "오늘 마감 다시 열기")
        self.assertContains(self.client.post(self.url, extra, follow=True), "이미 마감했습니다")
        self.client.post(self.url, dict(action="void", token=token, verified="on", reason="취소 시도"))
        self.assertEqual(self.client.post(self.change, self.totals).status_code, 403)
        self.assertIsNone(WorkshopReceipt.objects.get().voided_at)
        manual = reverse("partner_admin:core_partnerfinancialentry_add")
        res = self.client.post(manual, dict(partner=self.shop.pk, kind="income", occurred_at=self.day.isoformat(),
                                            category="현금", amount_krw=20000, payment_method="cash", _save="저장"))
        self.assertIn("occurred_at", res.context["adminform"].form.errors)
        self.assertEqual(Entry.objects.count(), 1)
        self.job.refresh_from_db()
        self.assertEqual(self.job.paid_amount_krw, 100000)
        self.assertEqual(daily_collections(self.close)["difference"], 0)

    def test_paid_work_order_edit_after_close_is_blocked(self):
        job = self.job_for(status="received")
        self.close_day()
        url = reverse("partner_admin:core_partnerworkorder_change", args=[job.pk])
        body = {"partner": self.shop.pk, "status": "received", "quoted_total_krw": 0,
                "final_total_krw": 50000, "paid_amount_krw": 20000, "payment_method": "cash",
                "quote_revision": 0, "lines-TOTAL_FORMS": 0, "lines-INITIAL_FORMS": 0,
                "payments-TOTAL_FORMS": 0, "payments-INITIAL_FORMS": 0,
                "_work_order_version": job.updated_at.isoformat(), "_save": "저장"}
        res = self.client.post(url, body)
        self.assertIn("paid_amount_krw", res.context["adminform"].form.errors)
        job.refresh_from_db()
        self.assertEqual(job.paid_amount_krw, 0)

    def test_reopen_requires_shop_scope_reason_current_version_and_recount(self):
        self.close_day()
        old_time = self.close.closed_at
        other = Close.objects.create(partner=self.other, business_date=self.day)
        other_url = reverse("partner_admin:partner-daily-reopen", args=[other.pk])
        self.assertEqual(self.client.post(other_url, dict(version=other.closed_at.isoformat(), reason="타사")).status_code, 404)
        self.assertEqual(self.client.get(self.reopen).status_code, 405)
        self.client.post(self.reopen, dict(version=self.version, reason="   "))
        self.client.post(self.reopen, dict(version="", reason="잘못된 화면"))
        self.close.refresh_from_db()
        self.assertIsNone(self.close.reopened_at)
        self.client.post(self.reopen, dict(version=self.version, reason="저녁 현금 수납 누락"))
        screen = self.client.get(self.change)
        self.assertContains(screen, "재마감 대기")
        token = screen.context["reopen_version"]
        self.assertTrue(token)
        self.client.post(self.url, self.body(method="cash", amount=20000))
        self.assertEqual(self.client.post(self.change, dict(self.totals, _reopen_version=token)).status_code, 200)
        corrected = dict(self.totals, counted_cash_krw=105000)
        self.assertEqual(self.client.post(self.change, corrected).status_code, 200)
        self.assertEqual(self.client.post(self.change, dict(corrected, _reopen_version=token)).status_code, 302)
        self.client.post(self.reopen, dict(version=self.version, reason="이전 화면에서 재시도"))
        self.close.refresh_from_db()
        self.assertIsNone(self.close.reopened_at)
        self.assertGreater(self.close.closed_at, old_time)
        summary = daily_collections(self.close)
        self.assertEqual((summary["counted"], summary["difference"]), (813000, 0))
        self.assertTrue(LogEntry.objects.filter(user=self.worker, change_message__contains="저녁 현금 수납 누락").exists())
        self.assertTrue(LogEntry.objects.filter(user=self.worker, change_message__contains="재마감 전 내역").exists())

    def test_late_pos_reopens_day_but_replay_keeps_completed_recount(self):
        self.close_day()
        key = "day-close-fixture"
        PartnerPosIntegration.objects.create(partner=self.shop, provider_name="fixture", is_active=True,
                                              token_hash=hashlib.sha256(key.encode()).hexdigest())

        def post(event):
            return self.client.post("/api/partner-pos/events/", event, content_type="application/json",
                                    HTTP_AUTHORIZATION="Bearer " + key)

        event = dict(work_order_id=self.job.pk, event_id="late", method="card", amount_krw=20000, status="approved")
        self.assertEqual(post(event).status_code, 200)
        self.close.refresh_from_db()
        self.assertIsNotNone(self.close.reopened_at)
        self.assertEqual(daily_collections(self.close)["difference"], -20000)
        corrected = dict(self.totals, counted_card_krw=640000, _reopen_version=self.close.reopened_at.isoformat())
        self.assertEqual(self.client.post(self.change, corrected).status_code, 302)
        self.assertTrue(post(event).json()["duplicate"])
        self.close.refresh_from_db()
        self.assertIsNone(self.close.reopened_at)
        self.assertEqual(post(dict(event, status="cancelled")).status_code, 200)
        self.close.refresh_from_db()
        self.assertIsNotNone(self.close.reopened_at)
        self.assertEqual(daily_collections(self.close)["refund"], 20000)

    def test_void_checks_original_day_while_new_day_allows_receipts(self):
        yesterday = self.day - timedelta(days=1)
        Entry.objects.update(occurred_at=yesterday)
        token = self.client.get(self.detail).context["page"][0].token
        Close.objects.create(partner=self.shop, business_date=yesterday, counted_card_krw=100000)
        self.client.post(self.url, dict(action="void", token=token, verified="on", reason="정정"))
        self.assertIsNone(WorkshopReceipt.objects.get().voided_at)
        self.client.post(self.url, self.body(amount=20000))
        self.assertEqual(WorkshopReceipt.objects.count(), 2)

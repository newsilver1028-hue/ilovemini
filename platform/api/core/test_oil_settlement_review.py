import os
from datetime import timedelta
from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.core import signing
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import test_workshop_audit as workshop, test_workshop_receipts as receipts
from .models import (LedgerEntry, OilOrder, OilPackage, OilSettlementCheck as Check, PartnerBooking, PartnerDailyClose,
                     PartnerFinancialEntry as Income, PartnerPackageSettlement as Entry,
                     PartnerPayment, WorkshopReceipt)
from .oil_checkout import reconcile
from .partner_accounting import daily_collections, refresh_daily_close_expected


class SettlementReviewTests(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, PORTONE_STORE_ID="mock-shop", PORTONE_CHANNEL_KEY="mock-channel",
                                     PORTONE_API_SECRET="mock", PORTONE_WEBHOOK_SECRET="mock"))
        workshop.WorkshopAuditTests.setUp(self)
        self.operator = get_user_model().objects.create_superuser(username="test-reconcile")
        self.client.force_login(self.operator)
        self.package = OilPackage.objects.create(partner=self.partner, name="테스트", price=165000,
                                                 labor=44000, filters=22000)
        self.fetch = self.enterContext(patch("core.oil_checkout.requests.get"))
        self.enterContext(patch("core.oil_checkout.requests.post", side_effect=AssertionError("no transfers")))
        self.make_order("um-review-fixture")

    def make_order(self, ref):
        self.order = OilOrder.objects.create(reference=ref, package=self.package, partner=self.partner,
            customer=self.owner, vehicle=self.vehicle, scheduled_at=self.start, name=self.package.name,
            price=self.package.price, labor=self.package.labor, filters=self.package.filters,
            duration_minutes=60, expires=timezone.now() + timedelta(minutes=10))
        self.payment = dict(id=ref, storeId="mock-shop", channel=dict(key="mock-channel", type="LIVE"),
                           currency="KRW", amount=dict(total=self.order.price, cancelled=0), status="PAID")
        self.fetch.return_value.json.return_value = self.payment
        self.assertEqual(reconcile(ref, self.payment), "paid")
        self.entry = Entry.objects.get(reference=ref)
        self.url = reverse("admin:core_oilorder_review", args=[self.order.pk])

    def refund(self, amount):
        self.payment["amount"]["cancelled"] = amount
        self.payment["status"] = "CANCELLED" if amount == self.order.price else "PARTIAL_CANCELLED"
        return reconcile(self.order.reference, self.payment)

    def complete(self):
        booking = self.entry.booking
        booking.status = "completed"
        booking.save(update_fields=["status"])
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.state, "due")

    def preview(self):
        response = self.client.post(self.url, {"action": "check"})
        self.assertEqual(response.status_code, 200)
        return response

    def decision(self, action, **kwargs):
        page = self.preview()
        self.assertIn(action, page.context["actions"])
        return dict(action=action, verified="on", reason="모의 은행 거래내역 확인",
                    token=page.context["token"], net=page.context["net"], **kwargs)

    def payout(self):
        return self.decision("paid", bank_reference="TEST-123456", transferred=self.entry.total)

    def test_superuser_only_and_no_request_on_get(self):
        self.assertContains(self.client.get("/admin/core/oilorder/"), self.url)
        self.assertContains(self.client.get(self.url), "포트원 내역 다시 조회")
        self.worker.is_staff = True
        self.worker.save(update_fields=["is_staff"])
        self.client.force_login(self.worker)
        self.assertEqual(self.client.post(self.url, {"action":"check"}).status_code, 403)
        self.fetch.assert_not_called()

    def test_partial_release_replay_new_refund_and_stale_confirmation(self):
        self.assertEqual(self.refund(20000), "review")
        body = self.decision("keep")
        self.assertEqual(self.client.post(self.url, {**body, "net": 1}).status_code, 400)
        self.assertEqual(self.client.post(self.url, body).status_code, 302)
        self.assertEqual(self.client.post(self.url, body).status_code, 409)
        self.assertEqual(self.refund(20000), "paid")
        payment_url = reverse("oil-pay", args=[signing.dumps(self.order.reference, salt="um-oil")])
        self.assertContains(self.client.get(payment_url), "145,000원")
        self.entry.refresh_from_db()
        self.assertEqual((self.entry.state, self.entry.total), ("open", 66000))
        self.assertEqual(self.refund(21000), "review")
        body = self.decision("keep")
        self.payment["amount"]["cancelled"] = 22000
        self.assertEqual(self.client.post(self.url, body).status_code, 409)
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.state, "review")
        self.assertEqual(Check.objects.filter(action="keep").count(), 1)

    def test_pending_regressed_or_invalid_payment_cannot_release(self):
        self.assertEqual(self.refund(20000), "review")
        self.payment["status"] = "CANCEL_PENDING"
        self.assertNotIn("token", self.preview().context)
        self.payment.update(status="PAID", amount=dict(total=self.order.price, cancelled=0))
        self.assertNotIn("token", self.preview().context)
        self.payment["currency"] = "USD"
        self.assertNotIn("token", self.preview().context)
        self.fetch.side_effect = requests.Timeout()
        self.assertEqual(self.client.post(self.url, {"action":"check"}).status_code, 503)
        self.assertEqual(Entry.objects.get().state, "review")

    def test_customer_record_after_review_uses_net_not_settlement(self):
        self.assertEqual(self.refund(20000), "review")
        self.assertEqual(self.client.post(self.url, self.decision("keep")).status_code, 302)
        self.client.force_login(self.worker)
        url = reverse("partner_admin:package-settlements")
        self.assertEqual(self.client.post(url, {"action": "due", "id": self.entry.pk}).status_code, 302)
        entry = LedgerEntry.objects.get()
        self.assertEqual((entry.amount_krw, entry.line_items[0]["amount_krw"]), (145000, 145000))
        self.assertEqual(self.client.get(url).context["due"], 66000)

    def test_shop_cannot_verify_a_mismatched_transfer_even_with_correct_input(self):
        self.complete()
        self.assertEqual(self.client.post(self.url, self.payout()).status_code, 302)
        Check.objects.filter(action="paid").update(settlement_krw=65000)
        self.client.force_login(self.worker)
        url = reverse("partner_admin:package-settlements")
        self.assertNotContains(self.client.get(url), 'name="received_amount"')
        body = dict(id=self.entry.pk, action="received", verified="on", received_amount=66000)
        self.assertEqual(self.client.post(url, body).status_code, 409)
        self.entry.refresh_from_db()
        self.assertEqual((self.entry.state, self.entry.received_at), ("due", None))

    def test_paid_then_full_refund_preserves_receipt_and_prevents_repayment(self):
        self.complete()
        request = self.payout()
        self.assertEqual(self.client.post(self.url, {**request, "transferred": 1}).status_code, 400)
        self.assertEqual(self.client.post(self.url, request).status_code, 302)
        self.assertEqual(self.client.post(self.url, request).status_code, 409)
        self.assertContains(self.client.get("/admin/core/oilorder/?transfer=paid"), self.order.reference)
        self.client.force_login(self.worker)
        url = reverse("partner_admin:package-settlements")
        response = self.client.get(url)
        self.assertContains(response, "본사 실지급 대조 완료")
        self.assertNotContains(response, "TEST123456")
        data = dict(id=self.entry.pk, action="received", verified="on", received_amount=1)
        self.assertEqual(self.client.post(url, data).status_code, 400)
        self.assertEqual(self.client.post(url, {**data, "received_amount": self.entry.total}).status_code, 302)
        self.entry.refresh_from_db()
        received_at = self.entry.received_at
        self.client.force_login(self.operator)
        self.assertEqual(self.refund(self.order.price), "review")
        self.assertEqual(self.preview().context["actions"], ["keep"])
        body = self.decision("keep")
        self.assertEqual(self.client.post(self.url, body).status_code, 302)
        self.entry.refresh_from_db()
        self.assertEqual((self.entry.state, self.entry.received_at), ("received", received_at))
        self.assertEqual(self.refund(self.order.price), "cancelled")
        self.assertNotIn("token", self.preview().context)
        self.assertEqual(Check.objects.filter(action="paid").count(), 1)
        self.assertEqual(self.entry.booking.status, "completed")

    def test_settlement_waiver_needs_full_refund_and_explicit_consent(self):
        self.complete()
        self.refund(20000)
        self.assertNotIn("waive", self.preview().context["actions"])
        self.refund(self.order.price)
        body = self.decision("waive")
        self.assertEqual(self.client.post(self.url, body).status_code, 400)
        self.assertEqual(self.client.post(self.url, {**body, "no_debt":"on"}).status_code, 302)
        self.entry.refresh_from_db()
        self.assertEqual((self.entry.state, self.entry.booking.status), ("void", "completed"))
        self.assertEqual(Check.objects.get(action="waive").settlement_krw, 0)
        self.assertNotIn("token", self.preview().context)

    def test_bank_reference_cannot_be_reused_on_second_order(self):
        self.complete()
        self.assertEqual(self.client.post(self.url, self.payout()).status_code, 302)
        self.start += timedelta(days=1)
        self.make_order("um-second")
        self.complete()
        again = dict(self.payout(), bank_reference="test123456")
        self.assertEqual(self.client.post(self.url, again).status_code, 409)
        self.assertEqual(Check.objects.filter(action="paid").count(), 1)

    def test_broken_partner_link_cannot_move_another_settlement(self):
        Entry.objects.filter(pk=self.entry.pk).update(partner=self.other)
        self.assertEqual(self.refund(self.order.price), "review")
        self.assertNotIn("token", self.preview().context)
        self.assertEqual(PartnerBooking.objects.get().status, "confirmed")
        self.assertEqual(Entry.objects.get().state, "open")


class CloseCollectionsTests(TestCase):
    setUp = receipts.ReceiptTests.setUp
    job_for = receipts.ReceiptTests.job_for
    body = receipts.ReceiptTests.body

    def test_work_order_only_payment_is_shown_but_not_double_counted(self):
        self.job.completed_at = timezone.now()
        self.job.save(update_fields=["completed_at"])
        self.client.post(self.url, self.body())
        close = PartnerDailyClose.objects.create(partner=self.shop, business_date=timezone.localdate())
        summary = daily_collections(close)
        self.assertEqual((summary["work_order_only"], summary["expected"]), (10000, 15000))
        path = reverse("partner_admin:core_partnerdailyclose_change", args=[close.pk])
        self.assertContains(self.client.get(path), "확인되지 않는 수납 10,000원")

    def test_other_tender_and_its_refund_remain_separate(self):
        day = timezone.localdate()
        close = PartnerDailyClose.objects.create(partner=self.shop, business_date=day)
        PartnerPayment.objects.create(partner=self.shop, work_order=self.job, amount_krw=10000,
                                      method="other", provider_transaction_id="qa-other", status="cancelled",
                                      cancelled_at=timezone.now(), cancelled_amount_krw=10000)
        refresh_daily_close_expected(self.shop.pk, day)
        close.refresh_from_db()
        summary = daily_collections(close)
        self.assertEqual((summary["other_refund"], summary["other_pos"], summary["difference"]), (10000,10000,0))
        self.assertEqual(close.expected_refund_krw, 10000)

    def test_actual_pos_manual_and_void_no_double_count_or_cross_shop(self):
        day = timezone.localdate()
        close = PartnerDailyClose.objects.create(partner=self.shop, business_date=day,
                                                counted_card_krw=10000, counted_cash_krw=15000)
        PartnerPayment.objects.create(partner=self.shop, work_order=self.job, amount_krw=10000,
                                      method="easy_pay", provider_transaction_id="qa-sent")
        refresh_daily_close_expected(self.shop.pk, day)
        close.refresh_from_db()
        self.client.post(self.url, self.body())
        for shop in (self.shop, self.other):
            Income.objects.create(partner=shop, amount_krw=33000, kind="income", category="일반 장부")
        summary = daily_collections(close)
        self.assertEqual((summary["manual"], summary["other_income"], summary["difference"]), (15000,33000,0))
        path = reverse("partner_admin:core_partnerdailyclose_change", args=[close.pk])
        self.assertContains(self.client.get(path), "25,000")
        self.assertContains(self.client.get(reverse("partner_admin:core_partnerdailyclose_changelist")),
                            "POS + 미수 회수")
        token = self.client.get(self.detail).context["page"][0].token
        self.client.post(self.url, {"token":token,"action":"void","reason":"오류","verified":"on"})
        self.assertIsNotNone(WorkshopReceipt.objects.get().voided_at)
        self.assertEqual(daily_collections(close)["difference"], 15000)
        self.assertContains(self.client.get(path), "순수납 차이 15,000원")
        self.assertEqual(close.expected_card_krw, 10000)

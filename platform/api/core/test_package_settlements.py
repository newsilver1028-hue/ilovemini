import base64
import hashlib
import hmac
import json
import os
import time
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from . import test_workshop_audit as fixture
from .models import (LedgerEntry, OilOrder, OilPackage, PartnerBooking, PartnerPackageSettlement as Entry,
                     PartnerPayment, PartnerDailyClose, PartnerStaff, PartnerWorkOrder)
from .oil_checkout import reconcile
from .booking_schedule import is_slot_available


@patch.dict(os.environ, UM_OIL_CHECKOUT="live", PORTONE_STORE_ID="test-store",
    PORTONE_CHANNEL_KEY="test-channel", PORTONE_API_SECRET="fake", PORTONE_WEBHOOK_SECRET="dGVzdA==")
class PackageTests(TestCase):
    def setUp(self):
        fixture.WorkshopAuditTests.setUp(self)
        self.partner.booking_enabled = True
        self.partner.save(update_fields=["booking_enabled"])
        self.url = reverse("partner_admin:package-settlements")
        self.checkout = reverse("oil-checkout",args=[self.partner.pk])
        self.api = APIClient()
        self.api.force_authenticate(user=self.owner)
        self.rate = OilPackage.objects.create(partner=self.partner,name="오일 교환",terms="테스트",
            price=165000,labor=44000,filters=22000,active=True)
        self.data = dict(package=self.rate.pk,expected_price=165000,vehicle=self.vehicle.pk,
                         scheduled_at=self.start.isoformat(),labor=1,filters=5)

    def prepare(self):
        r = self.api.post(self.checkout,self.data,format="json")
        self.assertEqual(r.status_code,201,r.content)
        self.assertContains(self.client.get(r.json()["url"]),"165,000")
        self.order = OilOrder.objects.get()
        self.ref = self.order.reference
        self.payment = dict(id=self.ref,storeId="test-store",channel=dict(key="test-channel",type="LIVE"),
            amount={"total":165000,"cancelled":0},currency="KRW",status="PAID")

    @override_settings(CACHES={"default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "booking-switch-package_settlements",
    }})
    def test_paused_intake_blocks_new_payments_but_not_provider_reconciliation(self):
        self.prepare()
        checkout_url = self.api.post(self.checkout, self.data, format="json").json()["url"]
        self.partner.booking_enabled = False
        self.partner.save(update_fields=["booking_enabled"])
        self.assertEqual(self.api.get(self.checkout).json()["packages"], [])
        blocked = self.api.post(self.checkout, self.data, format="json")
        self.assertEqual(blocked.status_code, 409)
        self.assertFalse(blocked.json()["booking_enabled"])
        self.assertEqual(self.client.get(checkout_url).status_code, 409)
        self.assertEqual(OilOrder.objects.count(), 1)
        self.assertFalse(PartnerBooking.objects.exists())
        self.assertNotContains(self.client.get(checkout_url + "?return=1"), "카드로 선결제")
        # Do not lose an already captured payment if its provider callback is late.
        self.assertEqual(reconcile(self.ref, self.payment), "paid")
        self.assertEqual(PartnerBooking.objects.count(), 1)
        self.assertContains(self.client.get(checkout_url), "결제 및 예약 확정")

    def test_flow(self):
        self.assertNotIn("labor",self.api.get(self.checkout).json()["packages"][0])
        self.prepare()
        self.prepare()
        self.assertFalse(is_slot_available(self.partner,self.start,60)[0])
        self.assertFalse(PartnerBooking.objects.exists())
        self.rate.labor=55000
        self.rate.save()
        self.assertEqual(reconcile(self.ref,self.payment),"paid")
        self.assertEqual(reconcile(self.ref,self.payment),"paid")
        booking = PartnerBooking.objects.get()
        self.assertEqual(booking.status,"confirmed")
        row = Entry.objects.get()
        self.assertEqual(row.total,66000)
        self.assertEqual(row.booking,booking)
        self.assertEqual(row.partner,self.partner)
        live = self.client.get(reverse("partner_admin:package-upcoming")).json()
        self.assertEqual(live["recent"][0]["booking"],booking.pk)
        self.assertEqual(live["expected"],66000)
        self.assertContains(self.client.get(reverse("partner_admin:index")),"66,000")
        self.assertContains(self.client.get(reverse("partner_admin:core_partnerbooking_change",args=[booking.pk])),"66,000")
        self.assertContains(self.client.get(self.url),"66,000")
        self.assertEqual(self.client.post(self.url,dict(action="add",labor=1)).status_code,400)
        self.assertEqual(self.client.post(self.url,dict(action="void",id=row.pk)).status_code,409)
        self.assertNotIn('settlement_krw',self.api.get('/api/bookings/%s/' % booking.pk).json()['prepaid'])
        self.assertEqual(self.api.post('/api/bookings/%s/cancel/' % booking.pk).status_code,409)
        self.assertEqual(self.client.post(self.url,dict(action="due",id=row.pk)).status_code,302)
        self.assertEqual(self.client.get(self.url).context["due"],66000)
        booking.refresh_from_db()
        self.assertEqual(booking.status,"completed")
        self.assertEqual(self.client.post(self.url,dict(action="received",id=row.pk)).status_code,400)
        for amount in ("", "65000", "66000"):
            self.assertEqual(self.client.post(self.url,dict(action="received",id=row.pk,
                verified="on", received_amount=amount)).status_code,409)
        self.assertEqual(self.client.get(self.url).context["due"],66000)
        self.assertNotContains(self.client.get(self.url), 'value="received"')
        self.assertContains(self.client.get(self.url), "차계부 발급 완료")
        self.assertEqual(self.client.post(self.url, dict(action="due", id=row.pk)).status_code, 409)
        work = PartnerWorkOrder.objects.get(booking=booking)
        self.assertEqual((work.final_total_krw, work.paid_amount_krw), (0, 0))
        record = LedgerEntry.objects.get()
        self.assertEqual((record.amount_krw, record.verified_by), (165000, self.worker))
        self.assertEqual(record.line_items, [{"name": "오일 교환 · 앱 선결제", "amount_krw": 165000}])
        self.assertEqual(work.verified_entry, record)
        customer_entry = self.api.get("/api/ledger/").json()[0]
        self.assertTrue(customer_entry["integrity_valid"])
        self.assertEqual(customer_entry["amount_krw"], 165000)
        self.assertFalse(PartnerPayment.objects.exists())
        self.assertFalse(PartnerDailyClose.objects.exists())
        other = Entry.objects.create(partner=self.other,reference="HIDDEN",labor=1)
        self.assertNotContains(self.client.get(self.url),"HIDDEN")
        self.assertEqual(self.client.post(self.url,dict(action="due",id=other.pk)).status_code,404)
        PartnerStaff.objects.filter(user=self.worker).update(can_manage_bookings=False)
        self.assertIn(self.client.get(self.url).status_code,[403,302])

    def test_app_completion_returns_due_and_creates_one_record(self):
        self.prepare()
        reconcile(self.ref, self.payment)
        booking = PartnerBooking.objects.get()
        self.api.force_authenticate(self.worker)
        url = f"/api/bookings/{booking.pk}/respond/"
        result = self.api.post(url, {"status": "completed"})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["prepaid"]["state_code"], "due")
        self.assertEqual(self.api.post(url, {"status": "completed"}).status_code, 409)
        self.assertEqual(LedgerEntry.objects.get().amount_krw, 165000)
        self.assertEqual(PartnerWorkOrder.objects.count(), 1)

    def test_booking_employee_queues_then_verifier_issues_once(self):
        self.prepare()
        reconcile(self.ref, self.payment)
        PartnerStaff.objects.filter(user=self.worker).update(can_verify_records=False)
        self.assertEqual(self.client.post(self.url, dict(action="due", id=Entry.objects.get().pk)).status_code, 302)
        self.assertFalse(LedgerEntry.objects.exists())
        self.assertContains(self.client.get(self.url), "정비기록 인증 대기")
        url = reverse("partner_admin:workorder-verifications")
        payload = {"order": PartnerWorkOrder.objects.get().pk, "confirm": "yes"}
        self.assertEqual(self.client.post(url, payload).status_code, 403)
        PartnerStaff.objects.filter(user=self.worker).update(can_manage_bookings=False, can_verify_records=True)
        self.assertContains(self.client.get(url), "오일 교환 · 앱 선결제")
        self.assertContains(self.client.get(url), "165,000원")
        for _ in range(2):
            self.assertEqual(self.client.post(url, payload).status_code, 302)
        self.assertEqual(LedgerEntry.objects.get().amount_krw, 165000)

    def test_wrong_customer_or_lost_order_cannot_create_a_prepaid_record(self):
        self.prepare()
        reconcile(self.ref, self.payment)
        row = Entry.objects.get()
        for change in (dict(customer=self.worker), dict(booking=None)):
            OilOrder.objects.update(**change)
            self.assertEqual(self.client.post(self.url, dict(action="due", id=row.pk)).status_code, 409)
            self.assertEqual(PartnerBooking.objects.get().status, "confirmed")
            self.assertEqual(Entry.objects.get().state, "open")
            self.assertFalse(LedgerEntry.objects.exists())

    def test_webhook(self):
        self.prepare()
        url=reverse("oil-webhook")
        body=json.dumps(dict(type="Transaction.Paid",timestamp=timezone.now().isoformat(),
            data=dict(paymentId=self.ref,transactionId="tx",storeId="test-store")))
        ts=str(int(time.time()))
        sig=base64.b64encode(hmac.digest(b"test",f"event.{ts}.{body}".encode(),"sha256")).decode()
        self.assertEqual(self.client.post(url,body,content_type="application/json").status_code,400)
        with patch("core.oil_checkout.requests.get") as fetch:
            fetch.return_value.json.return_value=self.payment
            for _ in range(2):
                self.assertEqual(self.client.post(url,body,content_type="application/json",
                    HTTP_WEBHOOK_ID="event",HTTP_WEBHOOK_TIMESTAMP=ts,HTTP_WEBHOOK_SIGNATURE="v1,"+sig).status_code,200)
            self.assertEqual(Entry.objects.count(),1)
        reconcile(self.ref,self.payment|{"status":"CANCELLED"})
        self.assertEqual(PartnerBooking.objects.get().status,"cancelled")
        self.assertEqual(Entry.objects.get().state,"void")
        self.assertEqual(reconcile(self.ref,self.payment),"cancelled")

    def test_wrong_amount(self):
        self.prepare()
        self.assertEqual(reconcile(self.ref,self.payment|{"amount":{"total":1}}),"review")
        self.assertFalse(Entry.objects.exists())
        self.assertFalse(PartnerBooking.objects.exists())

    def test_disabled(self):
        with patch.dict(os.environ,UM_OIL_CHECKOUT="off"):
            self.assertEqual(self.api.get(self.checkout).json(),{"packages":[]})
            self.assertEqual(self.api.post(self.checkout,self.data,format="json").status_code,503)

    def test_booking_completed(self):
        self.prepare()
        reconcile(self.ref,self.payment)
        booking=PartnerBooking.objects.get()
        booking.status="completed"
        booking.save()
        self.assertEqual(Entry.objects.get().state,"due")
        reconcile(self.ref,self.payment|{"status":"PARTIAL_CANCELLED"})
        self.assertEqual(Entry.objects.get().state,"review")

    def test_partial_then_full_before_completion(self):
        self.prepare()
        reconcile(self.ref,self.payment)
        self.assertEqual(reconcile(self.ref,self.payment|{"status":"PARTIAL_CANCELLED"}),"review")
        booking=PartnerBooking.objects.get()
        self.api.force_authenticate(self.worker)
        path=f"/api/bookings/{booking.pk}/"
        self.assertFalse(self.api.get(path).json()["prepaid"]["can_complete"])
        self.assertEqual(self.api.post(path+"respond/",{"status":"completed"}).status_code,409)
        self.assertEqual(self.client.post(self.url,{"action":"due","id":Entry.objects.get().pk}).status_code,409)
        self.assertEqual(reconcile(self.ref,self.payment|{"status":"CANCELLED"}),"cancelled")
        self.assertEqual(Entry.objects.get().state,"void")
        self.assertEqual(self.api.get(path).json()["status"],"cancelled")
        self.assertTrue(is_slot_available(self.partner,self.start,60)[0])

    def test_completed_refund_stays_held(self):
        self.prepare()
        reconcile(self.ref,self.payment)
        self.client.post(self.url,{"action":"due","id":Entry.objects.get().pk})
        for state in ["PARTIAL_CANCELLED","CANCELLED"]:
            self.assertEqual(reconcile(self.ref,self.payment|{"status":state}),"review")
        self.assertEqual(PartnerBooking.objects.get().status,"completed")
        self.assertEqual(Entry.objects.get().state,"review")

    def test_expired_failed_and_filters(self):
        from datetime import timedelta
        from django.contrib.auth import get_user_model
        self.prepare()
        self.client.force_login(get_user_model().objects.create_superuser(username="qa-operator"))
        orders="/admin/core/oilorder/"
        OilOrder.objects.update(expires=timezone.now()-timedelta(minutes=2))
        self.assertContains(self.client.get(orders+"?status__exact=expired"),self.ref)
        self.assertNotContains(self.client.get(orders+"?status__exact=waiting"),self.ref)
        self.assertEqual(reconcile(self.ref,self.payment|{"status":"FAILED"}),"failed")
        self.assertContains(self.client.get(orders+"?status__exact=failed"),self.ref)
        self.assertFalse(Entry.objects.exists())
        self.assertFalse(PartnerBooking.objects.exists())

    def test_admin_rates_and_overdue_filter(self):
        from datetime import timedelta
        from django.contrib.auth import get_user_model
        self.client.force_login(get_user_model().objects.create_superuser(username="qa-operator"))
        form=dict(name="테스트",terms="테스트",partner=self.partner.pk,price=50000,labor=44000,filters=22000)
        r=self.client.post("/admin/core/oilpackage/add/",form)
        self.assertContains(r,"정산 예정액 66,000원")
        self.assertNotContains(r,"oil_package_positive_margin")
        self.assertEqual(OilPackage.objects.count(),1)
        url="/admin/core/partnerbooking/?attention="
        for status in ("requested","confirmed"):
            for days in (-2,2):
                t=timezone.now()+timedelta(days=days)
                PartnerBooking.objects.create(partner=self.partner,customer=self.owner,scheduled_at=t,
                    requested_at=t,service_type="QA",status=status)
        for key in ("past","overdue"):
            self.assertEqual(self.client.get(url+key).context["cl"].result_count,1)

    def test_operations_links_match_orders(self):
        from django.contrib.auth import get_user_model
        self.prepare()
        reconcile(self.ref,self.payment)
        self.client.force_login(get_user_model().objects.create_superuser(username="operations"))
        self.assertContains(self.client.get("/admin/"),"66,000원")
        for key,shop in [('quiet',self.other),('busy',self.partner),('no_rate',self.other)]:
            page = self.client.get("/admin/core/partner/?segment="+key)
            self.assertEqual(list(page.context["cl"].queryset),[shop])
        url = "/admin/core/oilorder/?booking__prepaid_settlement__state__exact="
        self.assertContains(self.client.get(url+"open"),self.ref)
        self.assertNotContains(self.client.get(url+"due"),self.ref)
        reconcile(self.ref,self.payment|{"status":"PARTIAL_CANCELLED"})
        self.assertContains(self.client.get(url+"review"),self.ref)
        self.assertNotContains(self.client.get("/admin/"),"66,000원")

    def test_partner_queue_scope_and_order(self):
        from datetime import timedelta
        for n in [1,2,3,4,5,6,-60,7]:
            shop = self.other if n==7 else self.partner
            b = PartnerBooking.objects.create(partner=shop,customer=self.owner,
                scheduled_at=self.start+timedelta(days=n),service_type=str(n),status="confirmed")
            Entry.objects.create(partner=shop,booking=b,reference=str(n),labor=100)
        for shop in (self.partner,self.other):
            for state in ("review","due"):
                Entry.objects.create(partner=shop,reference=state,labor=300,filters=30,state=state)
        live = self.client.get(reverse("partner_admin:package-upcoming")).json()
        self.assertEqual([x["name"] for x in live["recent"]],list("12345"))
        self.assertEqual((live["pending_count"],live["expected"],live["due"],live["held"]),(7,700,330,1))
        self.assertContains(self.client.get(reverse("partner_admin:index")),"예약 시간이 지난 확정 건 1건")
        page = self.client.get(reverse("partner_admin:core_partnerbooking_changelist")+"?attention=past")
        self.assertContains(page,"예약 달력으로 돌아가기")
        self.assertEqual(page.context["cl"].result_count,1)
        self.assertContains(self.client.get(self.url),"정산 보류 1건")

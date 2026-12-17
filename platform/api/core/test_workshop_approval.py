"""Reservation, mobile approval and public-link regressions using the real admin POST."""
from django.test import Client, TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from . import test_work_order_verification as helper
from .models import LedgerEntry, PartnerWorkOrder, PartnerWorkResource, PartnerStockMovement, ServiceEstimate


class ApprovalTests(TestCase):
    setUp = helper.WorkshopVerificationTests.setUp
    save_order = helper.WorkshopVerificationTests.save_order
    send_estimate = helper.WorkshopVerificationTests.send_estimate
    convert = helper.WorkshopVerificationTests.convert

    def start(self, approved=True):
        helper.WorkshopVerificationTests.allow_records(self)
        self.api = APIClient()
        self.api.force_authenticate(self.owner)
        self.items = [
            dict(kind="part", part_id=self.part.pk, quantity=2, title="패드", unit_price_krw=150000),
            dict(kind="labor", title="교환", quantity=1, unit_price_krw=80000),
        ]
        self.estimate = self.send_estimate()
        self.convert(self.estimate)
        self.order = PartnerWorkOrder.objects.get()
        self.assertEqual(self.order.app_estimate, self.estimate)
        if approved:
            self.decide(self.estimate, "accepted")

    def decide(self, row, decision):
        response = self.api.post(f"/api/service-estimates/{row.pk}/respond/", {"decision": decision}, format="json")
        self.assertEqual(response.status_code, 200)

    def submit(self, **fields):
        data = {k: getattr(self.order, k) for k in ("customer_name", "vehicle_model", "plate_number",
                "quoted_total_krw", "contact_phone", "customer_concern", "odometer_km")}
        response = self.save_order(self.order, **{**{k: v or "" for k, v in data.items()}, **fields})
        self.assertEqual(response.status_code, 302)
        self.order.refresh_from_db()
        self.booking.refresh_from_db()
        self.part.refresh_from_db()

    def blocked(self, **fields):
        before = self.order.updated_at
        self.submit(**fields)
        self.assertEqual(self.order.updated_at, before)
        self.assertNotEqual(self.order.status, "completed")
        self.assertEqual((self.booking.status, self.part.stock_quantity), ("confirmed", 8))
        self.assertFalse(LedgerEntry.objects.exists())
        self.assertFalse(PartnerStockMovement.objects.exists())

    def extra(self):
        return {"lines-TOTAL_FORMS": 3, "lines-2-kind": "labor", "lines-2-description": "추가 공임",
                "lines-2-quantity": 1, "lines-2-unit_price_krw": 20000, "lines-2-sort_order": 2}

    def test_pending_and_declined_after_conversion(self):
        self.start(False)
        self.blocked()
        self.decide(self.estimate, "declined")
        self.blocked()

    def test_standalone_app_completion_must_not_skip_estimate(self):
        self.send_estimate()
        worker = APIClient()
        worker.force_authenticate(self.worker)
        url = f"/api/bookings/{self.booking.pk}/"
        self.assertTrue(worker.get(url).json()["complete_in_erp"])
        self.assertEqual(worker.post(url + "respond/", {"status": "completed"}, format="json").status_code, 409)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, "confirmed")

    def test_approved_total_is_not_a_permission_to_swap_items(self):
        self.start()
        self.blocked(final_total_krw=400000)
        self.blocked(**self.extra())
        self.assertEqual(self.order.lines.count(), 2)
        self.order.lines.filter(kind="labor").update(description="동일 금액 다른 작업")
        self.blocked()

    def test_latest_revision_only_and_approved_extras_recorded_once(self):
        self.start()
        page = self.client.get(reverse("partner_admin:core_partnerworkorder_change", args=[self.order.pk]))
        self.assertContains(page, "380,000원")
        self.assertContains(page, 'name="_send_app_estimate"')
        self.submit(status="quote", _send_app_estimate="1", **self.extra())
        revised = ServiceEstimate.objects.get(revision=2)
        self.assertEqual((revised.total_krw, revised.status), (400000, "sent"))
        self.assertEqual(self.order.app_estimate_id, revised.pk)
        self.blocked()
        self.decide(revised, "accepted")
        self.submit()
        self.assertEqual((self.booking.status, self.part.stock_quantity), ("completed", 6))
        entry = self.api.get("/api/ledger/").json()[0]
        self.assertEqual(entry["amount_krw"], 400000)
        self.assertEqual(sum(row["amount_krw"] for row in entry["line_items"]), 400000)
        self.assertEqual((LedgerEntry.objects.count(), PartnerStockMovement.objects.count()), (1, 1))

    def test_link_requires_approval_and_decline_cannot_be_erased_by_edit(self):
        self.start()
        self.submit(status="quote")
        share = self.client.post(reverse("partner_admin:partner-workorder-quote-share", args=[self.order.pk]))
        self.order.refresh_from_db()
        self.blocked()
        self.assertEqual(Client().post(share.json()["url"], {"decision": "declined"}).status_code, 200)
        self.order.refresh_from_db()
        self.blocked()
        self.submit(status="quote", customer_concern="다른 요청")
        self.assertEqual(self.order.quote_status, "draft")
        self.blocked()
        self.submit(status="quote", _send_app_estimate="1")
        self.decide(self.order.app_estimate, "accepted")
        self.submit()
        self.assertEqual(LedgerEntry.objects.get().amount_krw, 380000)

    def test_approved_share_compared_against_exact_lines_and_total(self):
        self.start()
        self.submit(status="quote")
        share = self.client.post(reverse("partner_admin:partner-workorder-quote-share", args=[self.order.pk]))
        self.assertEqual(Client().post(share.json()["url"], {"decision": "approved"}).status_code, 200)
        self.order.refresh_from_db()
        self.blocked(final_total_krw=400000)
        self.blocked(**self.extra())
        self.blocked(customer_concern="승인 후 내용 변경")
        self.submit()
        self.assertEqual(LedgerEntry.objects.get().amount_krw, 380000)

    def test_only_shops_with_resources_require_assignment(self):
        self.start()
        bay = PartnerWorkResource.objects.create(partner=self.shop, kind="bay", name="리프트 1")
        self.blocked()
        self.submit(assigned_resource=bay.pk)
        self.assertEqual((self.order.status, self.order.assigned_resource), ("completed", bay))

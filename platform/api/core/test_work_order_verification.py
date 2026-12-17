import json
from importlib import import_module

from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from .integrity import ledger_record_hash
from .models import (
    LedgerEntry, Partner, PartnerBooking, PartnerPart, PartnerStaff, PartnerStockMovement,
    PartnerWorkOrder, ServiceEstimate, Vehicle, VehicleOwnership,
)


class WorkshopVerificationTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.owner = User.objects.create_user("wo-test-owner")
        self.worker = User.objects.create_user("wo-test-manager")
        self.verifier = User.objects.create_user("wo-test-verifier")
        self.shop = Partner.objects.create(name="정비소", is_active=True)
        self.other = Partner.objects.create(name="타지점", is_active=True)
        self.grant = PartnerStaff.objects.create(
            partner=self.shop, user=self.worker, can_manage_bookings=True)
        PartnerStaff.objects.create(partner=self.shop, user=self.verifier, can_verify_records=True)
        self.vehicle = Vehicle.objects.create(plate_number="123가4567", model_name="MINI")
        self.ownership = VehicleOwnership.objects.create(user=self.owner, vehicle=self.vehicle)
        self.code = f"ilovemini://vehicle/{self.vehicle.public_id}"
        self.booking = PartnerBooking.objects.create(
            partner=self.shop, customer=self.owner, vehicle=self.vehicle,
            status="confirmed", scheduled_at=timezone.now(), service_type="점검")
        self.part = PartnerPart.objects.create(
            partner=self.shop, name="필터", sale_price_krw=6000, purchase_price_krw=1000,
            stock_quantity=8, sku="T01")
        self.items = [
            {"kind": "part", "part_id": self.part.pk, "quantity": 3, "title": "필터 세트",
             "unit_price_krw": 5000, "amount_krw": 15000},
            {"kind": "labor", "title": "교환", "quantity": 2, "unit_price_krw": 9000},
        ]
        self.issue_url = reverse("partner_admin:workorder-verifications")
        self.client.force_login(self.worker)

    def allow_records(self):
        self.grant.can_verify_records = True
        self.grant.save()

    def send_estimate(self):
        url = reverse("partner_admin:core_serviceestimate_add")
        response = self.client.post(url, {
            "booking": self.booking.pk, "items": json.dumps(self.items), "_save": "저장"})
        self.assertEqual(response.status_code, 302)
        return ServiceEstimate.objects.get()

    def convert(self, estimate):
        response = self.client.post(reverse("partner_admin:core_serviceestimate_changelist"),
                                    {"convert_estimate": estimate.pk})
        self.assertEqual(response.status_code, 302)

    def save_order(self, order=None, **values):
        if order is None:
            url = reverse("partner_admin:core_partnerworkorder_add")
        else:
            url = reverse("partner_admin:core_partnerworkorder_change", args=[order.pk])
            values["_work_order_version"] = order.updated_at.isoformat()
            for i, line in enumerate(order.lines.all()):
                values[f"lines-{i}-id"] = line.pk
        count = order.lines.count() if order else 0
        return self.client.post(url, {
            "partner": self.shop.pk, "status": "completed", "plate_number": self.vehicle.plate_number,
            "final_total_krw": 0, "paid_amount_krw": 0, "quoted_total_krw": 0, "_save": "저장",
            "lines-TOTAL_FORMS": count, "lines-INITIAL_FORMS": count,
            "payments-TOTAL_FORMS": 0, "payments-INITIAL_FORMS": 0, **values,
        })

    def test_estimate_search_is_booking_scoped_and_does_not_expose_purchase_prices(self):
        foreign = PartnerPart.objects.create(partner=self.other, name="타점 필터")
        url = reverse("partner_admin:core_serviceestimate_parts")
        page = self.client.get(reverse("partner_admin:core_serviceestimate_add"))
        self.assertContains(page, f'data-parts-url="{url}"')
        self.assertContains(page, "재고 부품")
        data = self.client.get(url, {"booking": self.booking.pk, "q": "필터"}).json()
        self.assertEqual([row["id"] for row in data["parts"]], [self.part.pk])
        self.assertNotIn("purchase_price_krw", data["parts"][0])
        self.items[0]["part_id"] = foreign.pk
        response = self.client.post(reverse("partner_admin:core_serviceestimate_add"), {
            "booking": self.booking.pk, "items": json.dumps(self.items), "_save": "저장"})
        self.assertContains(response, "사용 중인 재고 부품")
        self.assertFalse(ServiceEstimate.objects.exists())
        self.booking.partner = self.other
        self.booking.save(update_fields=["partner"])
        self.assertEqual(self.client.get(url, {"booking": self.booking.pk}).status_code, 404)

    def test_conversion_respects_agreed_prices_and_deducts_stock_only_at_completion(self):
        estimate = self.send_estimate()
        self.assertEqual(estimate.total_krw, 33000)
        api = APIClient()
        api.force_authenticate(self.owner)
        self.assertEqual(api.post(f"/api/service-estimates/{estimate.pk}/respond/",
                                  {"decision": "accepted"}, format="json").status_code, 200)
        printed = self.client.get(reverse("partner_admin:partner-estimate-print", args=[estimate.pk]))
        self.assertContains(printed, "단가 5,000원")
        self.assertContains(printed, "3개")
        self.part.sale_price_krw = 12000
        self.part.save()
        for _ in range(2):
            self.convert(estimate)
        order = PartnerWorkOrder.objects.get()
        self.assertEqual(
            list(order.lines.values_list("kind", "part_id", "quantity", "unit_price_krw")),
            [("part", self.part.pk, 3, 5000), ("labor", None, 2, 9000)])
        self.assertFalse(PartnerStockMovement.objects.exists())
        self.assertEqual(self.save_order(order).status_code, 302)
        self.part.refresh_from_db()
        self.assertEqual(self.part.stock_quantity, 5)
        self.assertEqual(PartnerStockMovement.objects.get().quantity, 3)
        self.assertFalse(LedgerEntry.objects.exists())
        order.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual((order.status, self.booking.status), ("completed", "completed"))
        self.assertEqual(self.client.get(self.issue_url).status_code, 403)
        self.assertEqual(self.client.post(self.issue_url, {"order": order.pk, "confirm": "yes"}).status_code, 403)
        self.client.force_login(self.verifier)
        self.assertContains(self.client.get(reverse("partner_admin:core_ledgerentry_changelist")), self.issue_url)
        self.assertContains(self.client.get(self.issue_url), "필터 세트")
        self.assertEqual(self.client.get(reverse("partner_admin:core_partnerworkorder_add")).status_code, 403)
        self.client.post(self.issue_url, {"order": order.pk})
        self.assertFalse(LedgerEntry.objects.exists())
        for _ in range(2):
            self.client.post(self.issue_url, {"order": order.pk, "confirm": "yes"})
        entry = LedgerEntry.objects.get()
        self.assertEqual((entry.verified_by, entry.amount_krw), (self.verifier, 33000))
        self.assertEqual(ledger_record_hash(entry), entry.record_hash)
        order.refresh_from_db()
        self.assertEqual(order.verified_entry, entry)
        self.assertEqual(PartnerStockMovement.objects.count(), 1)
        self.assertNotContains(self.client.get(self.issue_url), "필터 세트")

    def test_api_rejects_invalid_part_quantity_or_cost_and_omits_stock_id_from_receipt(self):
        api = APIClient()
        api.force_authenticate(self.worker)
        def post(item):
            return api.post("/api/service-estimates/", {
                "booking": self.booking.pk, "items": [item]}, format="json")
        for changes in ({"quantity": 0}, {"quantity": 1.5}, {"quantity": True}, {"part_id": -1},
                        {"kind": "labor"}, {"amount_krw": 7}, {"part_id": None}, {"part": self.part.pk+1}):
            with self.subTest(changes=changes):
                self.assertEqual(post({**self.items[0], **changes}).status_code, 400)
        self.assertFalse(ServiceEstimate.objects.exists())
        response = post({"kind": "part", "part_id": self.part.pk, "quantity": 2})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["total_krw"], 12000)
        self.assertNotIn("part_id", response.data["items"][0])
        self.assertEqual(ServiceEstimate.objects.get().items[0]["part_id"], self.part.pk)

    def test_inactive_parts_prevent_conversion_and_stock_shortage_prevents_completion(self):
        estimate = self.send_estimate()
        estimate.status = "accepted"
        estimate.save(update_fields=["status"])
        self.part.is_active = False
        self.part.save()
        self.convert(estimate)
        self.assertFalse(PartnerWorkOrder.objects.exists())
        self.part.is_active = True
        self.part.stock_quantity = 2
        self.part.save()
        self.convert(estimate)
        order = PartnerWorkOrder.objects.get()
        self.save_order(order)
        order.refresh_from_db()
        self.assertEqual(order.status, "received")
        self.assertFalse(PartnerStockMovement.objects.exists())
        self.assertFalse(LedgerEntry.objects.exists())

    def test_walk_in_qr_requires_record_grant_active_vehicle_and_actual_plate(self):
        self.assertEqual(self.save_order(vehicle_qr=self.code).status_code, 200)
        self.assertFalse(PartnerWorkOrder.objects.exists())
        self.allow_records()
        page = self.client.get(reverse("partner_admin:core_partnerworkorder_add"))
        self.assertContains(page, 'name="vehicle_qr"')
        for data in [{"vehicle_qr": "https://example.invalid"}, {"vehicle_qr": self.code, "plate_number": "11가1111"},
                     {"vehicle_qr": self.code, "booking": self.booking.pk}]:
            response = self.save_order(**data)
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, self.code)
        self.assertFalse(PartnerWorkOrder.objects.exists())
        self.assertEqual(self.save_order(vehicle_qr=self.code, plate_number="123가 4567").status_code, 302)
        order = PartnerWorkOrder.objects.get()
        self.assertEqual((order.intake_ownership, order.vehicle), (self.ownership, self.vehicle))
        self.assertEqual(order.verified_entry, LedgerEntry.objects.get())
        self.assertEqual(order.verified_entry.verified_by, self.worker)

    def test_vehicle_handover_between_walk_in_and_completion_blocks_certification(self):
        self.allow_records()
        self.save_order(vehicle_qr=self.code, status="received")
        order = PartnerWorkOrder.objects.get()
        self.ownership.ended_at = timezone.now()
        self.ownership.save()
        VehicleOwnership.objects.create(vehicle=self.vehicle, user=self.verifier)
        self.assertEqual(self.save_order(order).status_code, 302)
        self.assertFalse(LedgerEntry.objects.exists())
        self.client.post(self.issue_url, {"order": order.pk, "confirm": "yes"})
        self.assertFalse(LedgerEntry.objects.exists())

    def test_walk_in_without_app_booking_can_be_verified_later_only_by_own_shop(self):
        self.save_order(final_total_krw=7500)
        order = PartnerWorkOrder.objects.get()
        self.assertIsNone(order.vehicle_id)
        self.client.force_login(self.verifier)
        foreign = PartnerWorkOrder.objects.create(
            partner=self.other, plate_number="비공개", status="completed", completed_at=timezone.now())
        self.assertNotContains(self.client.get(self.issue_url), foreign.plate_number)
        data = {"order": foreign.pk, "vehicle_qr": self.code, "confirm": "yes"}
        self.assertEqual(self.client.post(self.issue_url, data).status_code, 404)
        self.client.post(self.issue_url, {**data, "order": order.pk, "vehicle_qr": ""})
        self.assertFalse(LedgerEntry.objects.exists())
        self.client.post(self.issue_url, {**data, "order": order.pk})
        self.assertEqual(LedgerEntry.objects.get().vehicle, self.vehicle)

    def test_existing_system_issued_entries_are_linked_without_issuing_twice(self):
        order = PartnerWorkOrder.objects.create(
            partner=self.shop, vehicle=self.vehicle, booking=self.booking,
            status="completed", completed_at=timezone.now())
        entry = LedgerEntry.objects.create(
            vehicle=self.vehicle, partner=self.shop, kind="service", source="partner",
            description=f"작업지시 #{order.pk} 정비 완료", verified_at=order.completed_at)
        migration = import_module("core.migrations.0079_work_order_verification")
        migration.link_issued_entries(apps, connection.schema_editor())
        order.refresh_from_db()
        self.assertEqual(order.verified_entry_id, entry.pk)
        self.assertEqual(LedgerEntry.objects.count(), 1)

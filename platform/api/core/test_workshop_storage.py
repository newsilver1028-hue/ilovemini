from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .models import (
    Partner, PartnerPart, PartnerStaff, PartnerStockMovement, PartnerSupplier,
    PartnerWarehouse, PartnerWorkOrder, WarehouseEvent, WarehouseStock,
)


class WorkshopStorageTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("storage-fixture")
        self.shop = Partner.objects.create(name="테스트 정비점", is_active=True)
        self.staff = PartnerStaff.objects.create(user=self.user, partner=self.shop, can_manage_bookings=True)
        self.part = PartnerPart.objects.create(partner=self.shop, name="에어 필터", stock_quantity=10)
        self.client.force_login(self.user)
        self.url = reverse("partner_admin:workshop-storage")
        self.params = {"partner": self.shop.pk, "part": self.part.pk}
        self.a = PartnerWarehouse.objects.create(partner=self.shop, name="지하 창고")
        self.b = PartnerWarehouse.objects.create(partner=self.shop, name="별관")

    def screen(self):
        return self.client.get(self.url, self.params).context

    def quantities(self):
        state = self.screen()
        return [state["part"].stock_quantity, *(state["places"][pk]["quantity"]
                 for pk in (0, self.a.pk, self.b.pk))]

    def preview(self, **changes):
        return self.client.post(self.url, {
            **self.params, "action": "preview", "version": self.screen()["version"],
            "kind": "move", "source": 0, "destination": self.a.pk, "quantity": 6, **changes,
        })

    def confirm(self, token, **changes):
        return self.client.post(self.url, {**self.params, "action": "confirm", "token": token, **changes})

    def apply_stock(self, **changes):
        preview = self.preview(**changes)
        self.assertIn("token", preview.context, preview.context.get("problem"))
        response = self.confirm(preview.context["token"])
        self.assertEqual(response.status_code, 302)

    def ordinary(self, quantity, direction="out"):
        return self.client.post(reverse("partner_admin:core_partnerstockmovement_add"), {
            **self.params, "direction": direction, "reason": "adjustment", "quantity": quantity, "_save": "저장",
        })

    def test_existing_total_and_transfers_between_all_locations(self):
        self.assertEqual(self.quantities(), [10, 10, 0, 0])
        preview = self.preview()
        self.assertContains(preview, "이동 확정")
        self.assertEqual(self.quantities(), [10, 10, 0, 0])
        token = preview.context["token"]
        self.assertEqual(self.confirm(token, quantity=10).status_code, 302)
        self.assertEqual(self.confirm(token).status_code, 302)
        self.assertEqual(self.quantities(), [10, 4, 6, 0])
        self.apply_stock(source=self.a.pk, destination=self.b.pk, quantity=3)
        self.apply_stock(source=self.b.pk, destination=0, quantity=1)
        self.assertEqual(self.quantities(), [10, 5, 3, 2])
        self.assertEqual(WarehouseEvent.objects.count(), 3)
        self.assertFalse(PartnerStockMovement.objects.exists())

    def test_count_reconciles_only_the_delta_and_zero_counts_are_valid(self):
        self.apply_stock()
        preview = self.preview(kind="count", source=self.a.pk, quantity=2, destination="", note="시즌 실사")
        self.assertContains(preview, "차이 -4")
        self.assertEqual(self.quantities(), [10, 4, 6, 0])
        self.assertEqual(self.confirm(preview.context["token"]).status_code, 302)
        self.assertEqual(self.quantities(), [6, 4, 2, 0])
        adjustment = PartnerStockMovement.objects.get()
        self.assertEqual((adjustment.direction, adjustment.quantity, adjustment.balance_after), ("out", 4, 6))
        self.assertEqual(adjustment.warehouseevent.created_by, self.user)
        self.assertEqual(adjustment.warehouseevent.note, "시즌 실사")
        self.apply_stock(kind="count", source=0, quantity=8)
        self.assertEqual(self.quantities(), [10, 8, 2, 0])
        self.apply_stock(kind="count", source=self.a.pk, quantity=0)
        self.assertEqual(self.quantities(), [8, 8, 0, 0])
        self.apply_stock(kind="count", source=0, quantity=8)
        self.assertEqual(PartnerStockMovement.objects.count(), 3)
        self.assertEqual(WarehouseEvent.objects.filter(kind="count").count(), 4)
        self.assertIsNone(WarehouseEvent.objects.first().adjustment_id)

    def test_reject_stale_quantity_and_duplicate_preview_after_different_move(self):
        stale = self.preview().context["token"]
        old = self.screen()["version"]
        self.apply_stock()
        self.assertContains(self.confirm(stale), "재고가 변경")
        self.assertContains(self.preview(version=old), "재고가 변경")
        retry = self.preview(kind="count", quantity=0).context["token"]
        self.assertEqual(self.ordinary(2).status_code, 302)
        self.assertEqual(self.ordinary(2, "in").status_code, 302)
        self.assertContains(self.confirm(retry), "재고가 변경")
        self.assertEqual(self.quantities(), [10, 4, 6, 0])

    def test_invalid_and_cross_store_requests_have_no_effect(self):
        other = Partner.objects.create(name="별개 매장", is_active=True)
        other_site = PartnerWarehouse.objects.create(partner=other, name="타점 재고 창고")
        other_part = PartnerPart.objects.create(partner=other, name="타점 필터")
        self.assertNotContains(self.client.get(self.url), other_site.name)
        for params in ({"partner": other.pk}, {"part": other_part.pk}, {"partner": "nan"}):
            self.assertEqual(self.client.get(self.url, params).status_code, 404)
        for changes in ({"source": 0, "destination": 0}, {"quantity": 11}, {"quantity": 0},
                        {"quantity": "0.5"}, {"source": self.a.pk, "destination": 0},
                        {"destination": other_site.pk}, {"source": other_site.pk},
                        {"kind": "count", "quantity": -1}):
            with self.subTest(changes=changes):
                response = self.preview(**changes)
                self.assertTrue(response.context["problem"])
                self.assertNotIn("token", response.context)
        self.assertContains(self.confirm("invalid"), "유효하지 않은")
        token = self.preview().context["token"]
        another = PartnerPart.objects.create(partner=self.shop, name="별도 부품")
        self.assertContains(self.confirm(token, part=another.pk), "유효하지 않은")
        self.staff.can_manage_bookings = False
        self.staff.can_verify_records = True
        self.staff.save()
        self.assertIn(self.confirm(token).status_code, (403, 404))
        self.assertFalse(WarehouseEvent.objects.exists())
        self.assertFalse(WarehouseStock.objects.exists())

    def test_primary_stock_limits_manual_outbound_and_automatic_workshop_use(self):
        self.apply_stock()
        self.assertContains(self.ordinary(5), "기본창고 현재고는 4개")
        response = self.client.post(reverse("partner_admin:core_partnerworkorder_add"), {
            "partner": self.shop.pk, "status": "completed", "quoted_total_krw": 0,
            "final_total_krw": 0, "paid_amount_krw": 0, "_save": "저장",
            "lines-TOTAL_FORMS": 1, "lines-INITIAL_FORMS": 0,
            "payments-TOTAL_FORMS": 0, "payments-INITIAL_FORMS": 0,
            "lines-0-kind": "part", "lines-0-part": self.part.pk, "lines-0-description": "필터",
            "lines-0-quantity": 5, "lines-0-unit_price_krw": 1000, "lines-0-sort_order": 0,
        })
        self.assertEqual(response.status_code, 302)
        self.assertNotEqual(PartnerWorkOrder.objects.get().status, "completed")
        self.assertFalse(PartnerStockMovement.objects.exists())
        self.assertEqual(self.ordinary(4).status_code, 302)
        self.assertEqual(self.quantities(), [6, 0, 6, 0])
        supplier = PartnerSupplier.objects.create(partner=self.shop, name="테스트 매입처")
        response = self.client.post(reverse("partner_admin:core_partnerpurchaseline_add"), {
            **self.params, "supplier": supplier.pk, "purchased_at": "2026-12-16", "quantity": 3,
            "paid_krw": 0, "unit_price_krw": 5000, "_save": "저장",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.quantities(), [9, 3, 6, 0])

    def test_duplicate_names_and_rollback(self):
        data = {**self.params, "action": "create", "name": "  Garage   A "}
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        self.assertContains(self.client.post(self.url, {**data, "name": "garage a"}), "이미 있습니다")
        self.assertContains(self.client.post(self.url, {**data, "name": "기본 창고"}), "기본창고 외에")
        token = self.preview(kind="count", source=self.a.pk, quantity=5).context["token"]
        with patch.object(WarehouseEvent.objects, "create", side_effect=RuntimeError("fixture")):
            with self.assertRaises(RuntimeError):
                self.confirm(token)
        self.assertEqual(self.quantities(), [10, 10, 0, 0])
        self.assertFalse(PartnerStockMovement.objects.exists())
        self.assertFalse(WarehouseStock.objects.exists())

    def test_multi_shop_manager_cannot_transfer_a_catalogue_row_or_restore_old_stock(self):
        from django.core.exceptions import PermissionDenied
        from django.test import RequestFactory
        from .partner_admin import partner_admin_site

        other = Partner.objects.create(name="겸임점", is_active=True)
        PartnerStaff.objects.create(user=self.user, partner=other, can_manage_bookings=True)
        self.apply_stock()
        url = reverse("partner_admin:core_partnerpart_change", args=[self.part.pk])
        self.assertTrue(self.client.get(url).context["adminform"].form.fields["partner"].disabled)
        admin = partner_admin_site.get_model_admin(PartnerPart)
        request = RequestFactory().post(url)
        request.user = self.user
        self.part.partner = other
        with self.assertRaises(PermissionDenied):
            admin.save_model(request, self.part, None, True)
        self.part.partner = self.shop
        self.assertEqual(self.ordinary(2).status_code, 302)
        self.part.name = "이름만 수정"
        admin.save_model(request, self.part, None, True)
        self.assertEqual(self.quantities(), [8, 2, 6, 0])

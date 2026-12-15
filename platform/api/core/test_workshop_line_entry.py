from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .models import (
    Partner, PartnerPart, PartnerServicePreset, PartnerStaff, PartnerStockMovement,
    PartnerWorkOrder,
)


class WorkshopLineEntryTests(TestCase):
    def setUp(self):
        self.shop = Partner.objects.create(name="정비점", is_active=True)
        user = get_user_model().objects.create_user("line-entry-test")
        PartnerStaff.objects.create(user=user, partner=self.shop, can_manage_bookings=True)
        self.client.force_login(user)
        self.add_url = reverse("partner_admin:core_partnerworkorder_add")
        self.part = PartnerPart.objects.create(
            partner=self.shop, name="필터", stock_quantity=6, sale_price_krw=9000,
        )
        self.preset = PartnerServicePreset.objects.create(
            partner=self.shop, name="필터 교체", kind="part", part=self.part,
            default_quantity=2, default_price_krw=7000,
        )

    def post_line(self, **values):
        line = {
            "kind": "labor", "preset": self.preset.pk, "description": "",
            "quantity": "", "unit_price_krw": "", "sort_order": 0, **values,
        }
        return self.client.post(self.add_url, {
            "partner": self.shop.pk, "status": "completed", "quoted_total_krw": 0,
            "final_total_krw": 0, "paid_amount_krw": 0, "_save": "저장",
            "lines-TOTAL_FORMS": 1, "lines-INITIAL_FORMS": 0,
            "payments-TOTAL_FORMS": 0, "payments-INITIAL_FORMS": 0,
            **{f"lines-0-{field}": value for field, value in line.items()},
        })

    def test_empty_new_cells_use_preset_and_unused_row_stays_empty(self):
        inline = self.client.get(self.add_url).context["inline_admin_formsets"][0]
        for form in [inline.formset.forms[0], inline.formset.empty_form]:
            self.assertIsNone(form["quantity"].value())
            self.assertIsNone(form["unit_price_krw"].value())
        self.assertEqual(self.post_line(preset="").status_code, 302)
        self.assertFalse(PartnerWorkOrder.objects.get().lines.exists())
        self.assertEqual(self.post_line().status_code, 302)
        line = PartnerStockMovement.objects.get().work_order.lines.get()
        self.assertEqual((line.quantity, line.unit_price_krw), (2, 7000))

    def test_overrides_affect_both_invoice_and_inventory(self):
        response = self.post_line(quantity=3, unit_price_krw=5000, description="교체용 필터")
        self.assertEqual(response.status_code, 302)
        order = PartnerWorkOrder.objects.get()
        self.assertEqual(order.lines.get().description, "교체용 필터")
        self.assertEqual((order.quoted_total_krw, order.final_total_krw), (15000, 15000))
        self.assertEqual(PartnerStockMovement.objects.get().quantity, 3)
        self.part.refresh_from_db()
        self.assertEqual(self.part.stock_quantity, 3)

    def test_one_free_part_is_not_replaced_by_catalogue_values_on_add_or_edit(self):
        from .work_order_admin import PartnerWorkOrderLineForm

        self.assertEqual(self.post_line(quantity=1, unit_price_krw=0).status_code, 302)
        order = PartnerWorkOrder.objects.get()
        line = order.lines.get()
        self.assertEqual((line.quantity, line.unit_price_krw, order.final_total_krw), (1, 0, 0))
        form = PartnerWorkOrderLineForm(instance=line, parent=order, data={
            "preset": self.preset.pk, "part": self.part.pk, "kind": "part",
            "unit_price_krw": 0, "quantity": 1, "description": "무상 필터", "sort_order": 0,
        })
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual((form.instance.quantity, form.instance.unit_price_krw), (1, 0))

    def test_part_without_preset_uses_sale_price_only_when_blank(self):
        for price, expected in (("", 9000), (0, 0)):
            with self.subTest(price=price):
                response = self.post_line(
                    preset="", part=self.part.pk, description="필터", unit_price_krw=price,
                )
                self.assertEqual(response.status_code, 302)
                line = PartnerWorkOrder.objects.latest("pk").lines.get()
                self.assertEqual((line.quantity, line.unit_price_krw), (1, expected))

    def test_invalid_quantities_cannot_turn_into_preset_quantity(self):
        for quantity in (0, "1.5", "미정"):
            with self.subTest(quantity=quantity):
                self.assertEqual(self.post_line(quantity=quantity).status_code, 200)
                self.assertFalse(PartnerWorkOrder.objects.exists())
                self.assertFalse(PartnerStockMovement.objects.exists())

    def test_stock_history_opens_read_only_and_repair_use_stays_automatic(self):
        self.assertEqual(self.post_line().status_code, 302)
        move = PartnerStockMovement.objects.get()
        url = reverse("partner_admin:core_partnerstockmovement_change", args=[move.pk])
        response = self.client.get(url)
        self.assertContains(response, move.get_reason_display())
        self.assertNotContains(response, 'name="_save"')
        self.assertEqual(self.client.post(url, {"quantity": 9}).status_code, 403)
        add = self.client.get(reverse("partner_admin:core_partnerstockmovement_add"))
        self.assertNotContains(add, 'value="repair_use"')
        self.assertNotContains(add, 'value="purchase"')

"""Django partner-admin form permissions for ordinary, non-staff accounts."""
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse

from .models import (
    Partner, PartnerPart, PartnerServicePreset, PartnerStaff, PartnerWorkOrder,
    PartnerWorkOrderLine,
)


class PartnerOrderLinePermissionsTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("fixture-booking-only")
        self.shop = Partner.objects.create(name="테스트 담당점", is_active=True)
        self.other = Partner.objects.create(name="테스트 타점", is_active=True)
        PartnerStaff.objects.create(user=self.user, partner=self.shop, can_manage_bookings=True)
        self.client.force_login(self.user)
        self.add_url = reverse("partner_admin:core_partnerworkorder_add")

    def grant(self, *actions):
        permissions = Permission.objects.filter(
            content_type__app_label="core",
            codename__in=[f"{action}_partnerworkorderline" for action in actions],
        )
        self.assertEqual(permissions.count(), len(actions))
        self.user.user_permissions.set(permissions)

    @staticmethod
    def change_url(order):
        return reverse("partner_admin:core_partnerworkorder_change", args=[order.pk])

    def data(self, description, order=None, line=None):
        values = {
            "partner": self.shop.pk, "status": "received", "quoted_total_krw": 0,
            "final_total_krw": 0, "paid_amount_krw": 0, "_save": "저장",
            "payments-TOTAL_FORMS": 0, "payments-INITIAL_FORMS": 0,
            "lines-TOTAL_FORMS": 1, "lines-INITIAL_FORMS": int(line is not None),
            "lines-0-kind": "other", "lines-0-description": description,
            "lines-0-quantity": 1, "lines-0-unit_price_krw": 0, "lines-0-sort_order": 0,
        }
        if order:
            values["_work_order_version"] = order.updated_at.isoformat()
        if line:
            values["lines-0-id"] = line.pk
        return values

    def test_booking_role_alone_can_save_view_and_append_without_changing_existing_lines(self):
        self.assertFalse(self.user.is_staff or self.user.is_superuser or self.user.user_permissions.exists())
        form = self.client.get(self.add_url)
        self.assertContains(form, 'name="lines-0-description"')
        self.assertContains(form, 'name="lines-__prefix__-description"')
        data = self.data("기존 항목")
        data["lines-0-unit_price_krw"] = 12000
        self.assertEqual(self.client.post(self.add_url, data).status_code, 302)
        order = PartnerWorkOrder.objects.get(partner=self.shop)
        line = order.lines.get()
        self.assertEqual((line.description, line.amount_krw), ("기존 항목", 12000))
        form = self.client.get(self.change_url(order))
        self.assertContains(form, line.description)
        self.assertNotContains(form, 'name="lines-0-description"')
        self.assertNotContains(form, 'name="lines-0-DELETE"')
        self.assertContains(form, 'name="lines-1-description"')
        # The browser submits just the hidden identifiers for read-only rows.
        data = {key.replace("lines-0-", "lines-1-"): value
                for key, value in self.data("추가 항목", order).items()}
        data.update({"lines-0-id": line.pk, "lines-0-work_order": order.pk,
                     "lines-INITIAL_FORMS": 1, "lines-TOTAL_FORMS": 2,
                     "lines-1-unit_price_krw": 34000, "lines-1-sort_order": 1})
        response = self.client.post(self.change_url(order), data)
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.quoted_total_krw, 46000)
        self.assertEqual([(item.description, item.amount_krw) for item in order.lines.all()],
                         [("기존 항목", 12000), ("추가 항목", 34000)])
        self.assertEqual(order.lines.first().pk, line.pk)
        self.assertContains(self.client.get(self.change_url(order)), "추가 항목")
        quote = reverse("partner_admin:partner-workorder-quote", args=[order.pk])
        self.assertContains(self.client.get(quote), line.description)
        self.assertFalse(self.user.user_permissions.exists())

    def test_legacy_add_only_permission_also_sees_saved_lines(self):
        self.grant("add")
        response = self.client.post(self.add_url, self.data("등록 확인용"))
        self.assertEqual(response.status_code, 302)
        order = PartnerWorkOrder.objects.get(partner=self.shop)
        self.assertEqual(order.lines.get().description, "등록 확인용")
        self.assertContains(self.client.get(self.change_url(order)), "등록 확인용")

    def test_add_and_view_can_append_to_a_received_order_without_editing_existing_lines(self):
        self.grant("add", "view")
        order = PartnerWorkOrder.objects.create(partner=self.shop, status="received")
        url = self.change_url(order)
        self.assertEqual(self.client.post(url, self.data("테스트 0원", order)).status_code, 302)
        line = order.lines.get()
        self.assertEqual(line.description, "테스트 0원")
        form = self.client.get(url)
        self.assertContains(form, line.description)
        self.assertNotContains(form, 'name="lines-0-description"')
        self.assertContains(form, 'name="lines-1-description"')
        self.assertNotContains(form, 'name="lines-0-DELETE"')

    def test_unauthorized_edits_and_deletes_are_visible_errors_not_successful_saves(self):
        order = PartnerWorkOrder.objects.create(partner=self.shop)
        line = PartnerWorkOrderLine.objects.create(work_order=order, description="조회 확인용")
        form = self.client.get(self.change_url(order))
        self.assertContains(form, line.description)
        self.assertNotContains(form, 'name="lines-0-description"')
        for action, expected in (("edit", "기존 정비 항목을 수정할 권한이 없습니다."),
                                 ("delete", "정비 항목을 삭제할 권한이 없습니다.")):
            with self.subTest(action=action):
                data = self.data("조회 계정으로 변경", order, line)
                data["internal_note"] = "저장되면 안 됨"
                if action == "delete":
                    data["lines-0-DELETE"] = "on"
                self.assertContains(self.client.post(self.change_url(order), data), expected)
                order.refresh_from_db()
                self.assertEqual(order.internal_note, "")
                self.assertEqual(order.lines.get().description, line.description)

    def assert_line_round_trip(self):
        self.assertContains(self.client.get(self.add_url), 'name="lines-__prefix__-description"')
        response = self.client.post(self.add_url, self.data("저장 확인용"))
        self.assertEqual(response.status_code, 302)
        order = PartnerWorkOrder.objects.get(partner=self.shop)
        line = order.lines.get()
        self.assertEqual(line.description, "저장 확인용")
        url = self.change_url(order)
        form = self.client.get(url)
        self.assertContains(form, 'name="lines-0-description"')
        self.assertContains(form, 'value="저장 확인용"')
        self.assertNotContains(form, 'name="lines-0-DELETE"')
        response = self.client.post(url, self.data("수정 확인용", order, line))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(order.lines.get().description, "수정 확인용")
        self.assertContains(self.client.get(url), 'value="수정 확인용"')

    def test_change_implies_view_in_the_django_inline(self):
        self.grant("add", "change")
        self.assert_line_round_trip()

    def test_line_permissions_keep_other_partners_out_of_scope(self):
        self.grant("add", "change", "view")
        self.assert_line_round_trip()
        other = PartnerWorkOrder.objects.create(partner=self.other)
        line = PartnerWorkOrderLine.objects.create(work_order=other, description="담당점 외 항목")
        url = self.change_url(other)
        self.assertNotContains(self.client.get(self.add_url), self.other.name)
        self.assertEqual(self.client.get(url).status_code, 302)
        self.assertEqual(self.client.post(url, self.data("타점 수정", other, line)).status_code, 302)
        self.assertEqual(other.lines.get().description, line.description)
        quote = reverse("partner_admin:partner-workorder-quote", args=[other.pk])
        self.assertEqual(self.client.get(quote).status_code, 404)

    def test_closed_orders_retain_read_only_lines(self):
        self.grant("add", "change", "view")
        for status in ("completed", "cancelled"):
            with self.subTest(status=status):
                order = PartnerWorkOrder.objects.create(partner=self.shop, status=status)
                line = PartnerWorkOrderLine.objects.create(work_order=order, description="종료된 항목")
                url = self.change_url(order)
                form = self.client.get(url)
                self.assertContains(form, line.description)
                self.assertNotContains(form, 'name="lines-0-description"')
                self.assertNotContains(form, 'name="lines-1-description"')
                self.assertNotContains(form, 'name="_save"')
                self.assertEqual(self.client.post(url, self.data("종료 후 수정", order, line)).status_code, 403)
                self.assertEqual(order.lines.get().description, line.description)

    def test_global_permissions_do_not_replace_an_active_booking_membership(self):
        self.grant("add", "change", "view")
        PartnerStaff.objects.filter(user=self.user).update(can_manage_bookings=False, can_verify_records=True)
        self.assertEqual(self.client.get(self.add_url).status_code, 403)
        self.assertEqual(self.client.post(self.add_url, self.data("무단 항목")).status_code, 403)
        self.assertFalse(PartnerWorkOrder.objects.exists())

    def test_foreign_catalogue_is_not_selectable_or_disclosed_on_invalid_submission(self):
        local = PartnerPart.objects.create(partner=self.shop, name="담당점 부품")
        foreign = PartnerPart.objects.create(partner=self.other, name="타점 전용 부품")
        preset = PartnerServicePreset.objects.create(partner=self.other, name="타점 전용 작업")
        self.assertContains(self.client.get(self.add_url), local.name)
        for partner in (self.shop, self.other):
            with self.subTest(partner=partner.pk):
                data = self.data("선택 오류")
                data.update({"partner": partner.pk, "lines-0-part": foreign.pk, "lines-0-preset": preset.pk})
                response = self.client.post(self.add_url, data)
                self.assertNotContains(response, foreign.name)
                self.assertNotContains(response, preset.name)
                self.assertFalse(PartnerWorkOrder.objects.exists())

    def test_unrelated_line_id_cannot_be_submitted_as_a_local_line(self):
        self.grant("change")
        order = PartnerWorkOrder.objects.create(partner=self.shop)
        other = PartnerWorkOrder.objects.create(partner=self.other)
        foreign = PartnerWorkOrderLine.objects.create(work_order=other, description="타점 항목")
        response = self.client.post(self.change_url(order), self.data("수정 시도", order, foreign))
        self.assertContains(response, "이 작업지시의 정비 항목을 다시 확인해 주세요.")
        self.assertFalse(order.lines.exists())
        self.assertEqual(other.lines.get().description, foreign.description)

from datetime import datetime, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import Partner, PartnerPart, PartnerStaff, PartnerWorkOrder, PartnerWorkOrderLine


class PartHistoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("parts-manager")
        cls.shop = Partner.objects.create(name="담당점", is_active=True)
        cls.other = Partner.objects.create(name="다른 지점", is_active=True)
        cls.member = PartnerStaff.objects.create(
            user=cls.user, partner=cls.shop, can_manage_bookings=True,
        )
        cls.part = PartnerPart.objects.create(
            partner=cls.shop, name="오일 필터", sku="ITEM-530", part_number="11-42 012",
            is_active=False, sale_price_krw=83000,
        )
        cls.date = timezone.make_aware(datetime(2026, 11, 23, 0, 10))
        cls.order = PartnerWorkOrder.objects.create(
            partner=cls.shop, status="completed", completed_at=cls.date,
            plate_number="31 가 4022", vehicle_model="미니 클럽맨",
        )
        cls.line = cls.order.lines.create(
            kind="part", part=cls.part, description="여과기 교체", quantity=2, unit_price_krw=25500,
        )
        cls.url = reverse("partner_admin:part-history")

    def setUp(self):
        self.client.force_login(self.user)

    def test_stock_history_uses_order_snapshot_and_searches_the_inactive_catalogue(self):
        for keyword in ("오일필터", "item530", "11 42-012", "여과기"):
            with self.subTest(keyword=keyword):
                response = self.client.get(self.url, {"q": keyword, "plate": "31가4022"})
                for value in ("31 가 4022", "미니 클럽맨", "11-42 012", "오일 필터", "2 개", "25,500원",
                              reverse("partner_admin:core_partnerworkorder_change", args=[self.order.pk])):
                    self.assertContains(response, value)
                self.assertNotContains(response, "83,000원")
        self.assertNotContains(self.client.get(self.url, {"plate": "4023"}), "여과기 교체")

    def test_manual_items_and_cancelled_orders_are_distinct(self):
        self.order.lines.create(kind="other", description="수기 필터", quantity="1.50", unit="L")
        self.order.lines.create(kind="labor", description="필터 공임")
        cancelled = PartnerWorkOrder.objects.create(partner=self.shop, status="cancelled")
        cancelled.lines.create(kind="part", part=self.part, description="취소된 필터")
        response = self.client.get(self.url, {"source": "manual", "status": "all", "q": "필터"})
        self.assertContains(response, "수기 필터")
        self.assertContains(response, "직접 입력 · 기타")
        self.assertContains(response, "1.50 L")
        for text in ("필터 공임", "취소된 필터", "여과기 교체"):
            self.assertNotContains(response, text)
        self.assertNotContains(self.client.get(self.url, {"source": "stock"}), "수기 필터")

    def test_completed_date_is_local_and_inclusive_and_active_rows_are_labelled(self):
        active = PartnerWorkOrder.objects.create(partner=self.shop, status="waiting_parts")
        active.lines.create(kind="part", part=self.part, description="조달 예정")
        PartnerWorkOrder.objects.filter(pk=active.pk).update(created_at=self.date - timedelta(days=1))
        self.assertNotContains(self.client.get(self.url), "조달 예정")
        response = self.client.get(self.url, {"status": "all", "start": "2026-11-23", "end": "2026-11-23"})
        self.assertContains(response, "여과기 교체")
        self.assertNotContains(response, "조달 예정")
        response = self.client.get(self.url, {"status": "active", "end": "2026-11-22"})
        self.assertContains(response, "미완료 · 부품 대기")
        self.assertContains(response, "접수일 2026-11-22")
        self.assertNotContains(response, "여과기 교체")
        invalid = self.client.get(self.url, {"start": "2026-11-23", "end": "2026-11-22"})
        self.assertContains(invalid, "시작일과 같거나 이후")
        self.assertNotContains(invalid, "여과기 교체")

    def test_booking_permissions_and_cross_shop_links(self):
        other_part = PartnerPart.objects.create(partner=self.other, name="타점 전용 재고")
        other_order = PartnerWorkOrder.objects.create(partner=self.other, status="completed")
        other_order.lines.create(kind="part", part=other_part, description="타점 정비")
        self.order.lines.create(kind="part", part=other_part, description="잘못 연결된 품목")
        response = self.client.get(self.url)
        for value in ("타점 전용 재고", "타점 정비", "다른 지점", "잘못 연결된 품목"):
            self.assertNotContains(response, value)
        self.assertNotContains(self.client.get(self.url, {"partner": self.other.pk}), "타점 정비")
        PartnerStaff.objects.create(user=self.user, partner=self.other, can_manage_bookings=True)
        selected = self.client.get(self.url, {"partner": self.other.pk})
        self.assertContains(selected, "타점 정비")
        self.assertNotContains(selected, "여과기 교체")
        self.assertNotContains(self.client.get(self.url), "잘못 연결된 품목")
        PartnerStaff.objects.filter(user=self.user).update(can_manage_bookings=False, can_verify_records=True)
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_pagination_keeps_search_filters(self):
        PartnerWorkOrderLine.objects.bulk_create([
            PartnerWorkOrderLine(kind="part", part=self.part, work_order=self.order, description=f"항목{i}")
            for i in range(30)
        ])
        params = {"q": "item530", "plate": "4022", "source": "stock"}
        response = self.client.get(self.url, params)
        self.assertContains(response, "q=item530&amp;plate=4022&amp;source=stock&amp;page=2")
        self.assertEqual(len(response.context["page"]), 30)
        last = self.client.get(self.url, {**params, "page": 2})
        self.assertContains(last, "항목29")
        self.assertEqual(len(last.context["page"]), 1)

    def test_single_catalogue_part_from_admin_excludes_same_name(self):
        twin = PartnerPart.objects.create(partner=self.shop, name=self.part.name, sku="other-code")
        self.order.lines.create(part=twin, description="타 규격", kind="part", quantity=1, unit_price_krw=900)
        detail = self.client.get(reverse("partner_admin:core_partnerpart_change",args=[twin.pk]))
        self.assertContains(detail, f"{self.url}?partner={self.shop.pk}&amp;part={twin.pk}")
        response = self.client.get(self.url, {"part":self.part.pk,"partner":self.shop.pk})
        self.assertContains(response, "여과기 교체")
        self.assertNotContains(response, "타 규격")

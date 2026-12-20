"""Real admin URLs, synthetic companies. No notifications or external credentials."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import (
    Partner, PartnerBooking, PartnerStaff, PartnerWorkOrder, PartnerWorkOrderLine,
    ServiceEstimate, Vehicle,
)


class PartnerDeskUITests(TestCase):
    def setUp(self):
        self.a = Partner.objects.create(name="정비 매장 A", is_active=True)
        self.b = Partner.objects.create(name="비공개 매장 B", is_active=True)
        self.user = get_user_model().objects.create_user("qa-desk-ui")
        self.staff = PartnerStaff.objects.create(
            user=self.user, partner=self.a, is_active=True,
            can_manage_bookings=True, can_verify_records=True,
        )
        self.client.force_login(self.user)
        self.home = reverse("partner_admin:index")
        self.orders = reverse("partner_admin:core_partnerworkorder_changelist")
        self.ledger = reverse("partner_admin:core_ledgerentry_changelist")
        self.estimates = reverse("partner_admin:core_serviceestimate_changelist")
        self.estimate_add = reverse("partner_admin:core_serviceestimate_add")
        self.schedule = reverse("partner_admin:core_partnerbooking_changelist")
        self.intake = reverse("partner_admin:intake")
        self.now = timezone.localtime().replace(hour=11, minute=30, second=0, microsecond=0)
        self.vehicle = Vehicle.objects.create(plate_number="가상1234", model_name="Cooper S")
        self.booking = PartnerBooking.objects.create(
            partner=self.a, vehicle=self.vehicle, scheduled_at=self.now,
            service_type="엔진 점검", status="requested",
        )
        self.order = PartnerWorkOrder.objects.create(
            partner=self.a, plate_number="테스트5600", vehicle_model="Cooper S",
            status="in_progress", technician_name="담당A", quoted_total_krw=115000,
        )
        PartnerWorkOrderLine.objects.create(work_order=self.order, description="필터 교환", unit_price_krw=15000)
        PartnerWorkOrderLine.objects.create(work_order=self.order, description="필터 점검", unit_price_krw=100000)
        self.private = PartnerWorkOrder.objects.create(
            partner=self.b, plate_number="비공개9999", technician_name="다른담당", status="ready",
        )
        PartnerWorkOrderLine.objects.create(work_order=self.private, description="타사 필터", unit_price_krw=257000)
        PartnerBooking.objects.create(partner=self.b, scheduled_at=self.now, service_type="타사예약", status="requested")

    def test_queue_and_totals_only_show_assigned_company(self):
        page = self.client.get(self.home)
        desk = page.context["partner_dashboard"]
        self.assertEqual((desk["today_bookings"], desk["booking_requests"], desk["in_progress"],
                          desk["ready"], desk["total_tasks"]), (1, 1, 1, 0, 1))
        self.assertEqual(desk["action_queue"][0]["booking"], self.booking)
        for text in ["오늘의 업무", "먼저 처리할 일", "엔진 점검", "테스트5600", "담당A",
                     "필터 교환", "115,000원", self.estimate_add, self.ledger, self.intake]:
            self.assertContains(page, text)
        for private in ["비공개", "타사예약", "다른담당", "타사 필터", "257,000원", "권한 신청"]:
            self.assertNotContains(page, private)
        self.assertContains(page, 'id="pd-help"', count=1)
        self.assertContains(page, 'href="#pd-symbol-help"')
        self.assertEqual(PartnerWorkOrder.objects.count(), 2)

    def test_filters_use_full_scoped_queryset_and_actual_print_totals(self):
        earlier = PartnerWorkOrder.objects.create(
            partner=self.a, status="ready", plate_number="가상출고",
            items=[{"title": "정비항목", "amount_krw": 13000}],
        )
        for _ in range(10):
            PartnerWorkOrder.objects.create(partner=self.a, status="completed")
        page = self.client.get(self.home, {"work": "ready"})
        self.assertEqual(page.context["partner_dashboard"]["recent_orders"], [earlier])
        self.assertContains(page, "13,000원")
        self.assertNotContains(page, "비공개9999")
        self.assertContains(page, reverse("partner_admin:partner-workorder-quote", args=[earlier.pk]))
        page = self.client.get(self.home, {"work": "unrecognised"})
        self.assertEqual(page.context["partner_dashboard"]["work_filter"], "")
        self.assertEqual(len(page.context["partner_dashboard"]["recent_orders"]), 8)
        self.assertEqual(list(self.client.get(self.orders, {"q": "필터"}).context["cl"].queryset), [self.order])
        self.assertFalse(self.client.get(self.orders, {"q": "타사"}).context["cl"].queryset.exists())

    def test_record_only_and_mixed_roles_do_not_inherit_other_shop_work(self):
        self.staff.can_verify_records = False
        self.staff.save()
        page = self.client.get(self.home)
        self.assertNotContains(page, self.ledger)
        self.assertNotContains(page, "정비기록 인증 대기")
        self.assertEqual(self.client.get(self.ledger).status_code, 403)
        PartnerStaff.objects.create(user=self.user, partner=self.b, is_active=True, can_verify_records=True)
        both = self.client.get(self.home)
        self.assertContains(both, self.ledger)
        self.assertContains(both, "테스트5600")
        self.assertNotContains(both, "비공개9999")
        self.assertNotContains(both, "타사예약")
        self.staff.is_active = False
        self.staff.save()
        page = self.client.get(self.home)
        self.assertContains(page, "정비기록 인증 대기")
        self.assertContains(page, self.ledger)
        for item in [self.estimates, self.schedule, self.intake, "정비 접수", "테스트5600", "타사예약",
                     "data-counts-url", "작업 현황판", "미수 · 수납"]:
            self.assertNotContains(page, item)
        for url in [self.orders, self.schedule, self.intake, self.estimate_add]:
            self.assertEqual(self.client.get(url).status_code, 403)
        PartnerStaff.objects.filter(user=self.user).update(is_active=False)
        self.assertEqual(self.client.get(self.home).status_code, 302)

    def test_busy_calendar_can_expand_extra_bookings_inside_shop(self):
        for index in range(4):
            last = PartnerBooking.objects.create(
                partner=self.a, scheduled_at=self.now + timedelta(hours=index + 1),
                service_type=f"추가 예약 {index}", status="confirmed",
            )
        page = self.client.get(self.schedule)
        self.assertContains(page, "2건 더 보기")
        self.assertContains(page, 'class="pd-day-more"', count=1)
        self.assertContains(page, reverse("partner_admin:core_partnerbooking_change", args=[last.pk]))
        self.assertNotContains(page, "타사예약")

    def test_menu_permission_is_not_reused_for_actions_or_other_shops(self):
        from .partner_admin import partner_admin_site

        request = RequestFactory().get(self.home)
        request.user = self.user
        model = partner_admin_site._registry[PartnerBooking]

        def menu():
            return {item["object_name"] for app in partner_admin_site.get_app_list(request) for item in app["models"]}

        self.assertIn("PartnerBooking", menu())
        self.assertIn("PartnerPart", menu())
        self.assertTrue(model.has_change_permission(request, self.booking))
        self.staff.can_manage_bookings = False
        self.staff.save(update_fields=["can_manage_bookings"])
        self.assertFalse(model.has_change_permission(request, self.booking))
        self.assertNotIn("PartnerPart", menu())
        self.assertIn("LedgerEntry", menu())
        PartnerStaff.objects.create(user=self.user, partner=self.b, is_active=True, can_manage_bookings=True)
        self.assertIn("PartnerBooking", menu())
        self.assertFalse(model.has_change_permission(request, self.booking))
        self.assertNotIn(self.booking, model.get_queryset(request))

    def test_menu_preserves_entire_permitted_catalog_and_excludes_popups(self):
        page = self.client.get(self.home)
        for app in page.context["available_apps"]:
            for model in app["models"]:
                for key in ("admin_url", "add_url"):
                    if model.get(key):
                        self.assertContains(page, 'href="' + model[key] + '"')
        for group in page.context["partner_menu"]["groups"]:
            for link in group["links"]:
                if not link["url"].endswith(".xlsx"):
                    self.assertEqual(self.client.get(link["url"]).status_code, 200, link["url"])
        self.assertNotContains(self.client.get(self.estimate_add, {"_popup": "1"}), "partner_desk.js")
        self.client.logout()
        page = self.client.get(self.home, follow=True)
        self.assertNotContains(page, "partner_desk.js")
        self.assertNotContains(page, self.order.plate_number)

    @override_settings(WEB_PUSH_VAPID_PUBLIC_KEY="synthetic-public-key")
    def test_superuser_navigation_and_existing_push_control_are_available(self):
        owner = get_user_model().objects.create_superuser("qa-desk-owner")
        self.client.force_login(owner)
        for path in (self.home, self.orders, self.intake, reverse("partner_admin:app_list", args=["core"])):
            page = self.client.get(path)
            self.assertContains(page, reverse("admin:core_partneraccessrequest_changelist"))
            self.assertContains(page, 'id="partner-push-toggle"', count=1)
            self.assertContains(page, reverse("partner_admin:logout"))
        self.assertContains(self.client.get(self.home), "비공개9999")
        self.assertNotContains(self.client.get(reverse("admin:index")), "partner_desk.js")

    def test_queue_is_bounded_and_preserves_fresh_and_overdue_booking_information(self):
        for i in range(16):
            PartnerBooking.objects.create(
                partner=self.a, scheduled_at=self.now + timedelta(days=i+1),
                requested_at=self.now - timedelta(days=3), service_type="미응답", status="requested",
            )
        PartnerWorkOrder.objects.create(partner=self.a, status="ready", plate_number="출고확인")
        PartnerWorkOrder.objects.create(partner=self.a, status="waiting_approval", plate_number="승인확인")
        page = self.client.get(self.home)
        desk = page.context["partner_dashboard"]
        self.assertEqual(len(desk["action_queue"]), 12)
        self.assertEqual(desk["total_tasks"], 19)
        self.assertEqual({item["status"] for item in desk["action_queue"][:3]},
                         {"booking", "ready", "waiting_approval"})
        self.assertContains(page, "예약 요청 24시간 초과")

    def test_partner_estimate_keeps_conversion_button_and_detail_links(self):
        estimate = ServiceEstimate.objects.create(
            booking=self.booking, items=[{"title": "필터 교환", "amount_krw": 15000}],
            total_krw=15000, status="accepted",
        )
        page = self.client.get(self.estimates)
        self.assertContains(page, "가상1234")
        self.assertContains(page, "15,000원")
        self.assertContains(page, 'name="convert_estimate"')
        self.assertNotContains(page, 'name="_selected_action"')
        self.assertNotContains(page, 'name="action"')
        response = self.client.post(self.estimates, {"convert_estimate": str(estimate.pk)})
        order = PartnerWorkOrder.objects.get(booking=self.booking)
        url = reverse("partner_admin:core_partnerworkorder_change", args=[order.pk])
        self.assertRedirects(response, url)
        self.assertEqual((order.vehicle_id, order.quoted_total_krw), (self.vehicle.pk, 15000))
        self.assertEqual(list(order.lines.values_list("description", "unit_price_krw")), [("필터 교환", 15000)])
        self.assertContains(self.client.get(self.estimates), "작업지시 열기")

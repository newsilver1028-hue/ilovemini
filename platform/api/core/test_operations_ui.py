from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import Partner, PartnerAccessRequest, PartnerBooking, PartnerWorkOrder, ServiceEstimate


class OperationsInterfaceTests(TestCase):
    """Navigation must not grant access or reveal restricted aggregate data."""

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_superuser("operator")
        cls.editor = users.create_user("editor", is_staff=True)
        cls.editor.user_permissions.add(*Permission.objects.filter(
            codename__in=("view_notice", "add_notice"),
        ))
        cls.customer = users.create_user("customer")
        cls.partner = Partner.objects.create(name="확인용 정비소", is_active=True)
        PartnerAccessRequest.objects.create(user=cls.customer, partner=cls.partner)
        cls.booking = PartnerBooking.objects.create(
            partner=cls.partner, service_type="확인용 점검", contact_phone="01012340000",
            scheduled_at=timezone.now(), status="requested",
        )
        PartnerBooking.objects.create(
            partner=cls.partner, service_type="내일의 점검",
            scheduled_at=timezone.now() + timedelta(days=1), status="confirmed",
        )
        cls.home = reverse("admin:index")

    def test_sign_in_has_original_redirect_form_and_separate_partner_link(self):
        response = self.client.get(self.home, follow=True)
        self.assertContains(response, "앱 운영 관리자")
        self.assertContains(response, 'name="csrfmiddlewaretoken"')
        self.assertContains(response, 'name="next" value="' + self.home + '"')
        self.assertContains(response, reverse("partner_admin:login"))
        self.assertNotContains(response, "operations.js")
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(self.home).status_code, 302)

    def test_screen_modes_are_available_at_login_and_in_the_toolbar(self):
        login = self.client.get(reverse("admin:login"))
        self.client.force_login(self.owner)
        home = self.client.get(self.home)
        users = self.client.get(reverse("admin:auth_user_changelist"))
        for page in (login, home, users):
            self.assertContains(page, 'aria-label="화면 모드"', count=1)
            self.assertContains(page, 'operations_theme.js', count=1)
            self.assertContains(page, 'operations_theme.css', count=1)
            self.assertNotContains(page, 'admin/js/theme.js')
            for mode in ("light", "dark", "auto"):
                self.assertContains(page, f'data-mode="{mode}"', count=1)
        self.assertNotContains(self.client.get(reverse("partner_admin:index")), "operations_theme.js")
        self.assertNotContains(self.client.get(reverse("admin:auth_user_changelist"), {"_popup":"1"}), "operations_theme.js")

    def test_menu_contains_only_allowed_models_and_no_summary_for_staff(self):
        self.client.force_login(self.editor)
        page = self.client.get(self.home)
        self.assertContains(page, "operations.js")
        self.assertContains(page, reverse("admin:core_notice_changelist"))
        self.assertContains(page, reverse("admin:core_notice_add"))
        self.assertNotContains(page, reverse("admin:core_partneraccessrequest_changelist"))
        self.assertNotContains(page, reverse("admin:auth_user_changelist"))
        self.assertNotContains(page, "확인용 정비소")
        self.assertNotContains(page, "data-inbox")
        self.assertNotContains(page, "오늘 결제·포인트")

    def test_schedule_and_member_actions_link_to_existing_views(self):
        self.client.force_login(self.owner)
        page = self.client.get(self.home)
        self.assertContains(page, "운영 현황")
        self.assertContains(page, "확인용 점검")
        self.assertNotContains(page, "내일의 점검")
        self.assertNotContains(page, self.booking.contact_phone)
        self.assertContains(page, reverse("admin:core_partnerbooking_change", args=[self.booking.pk]))
        self.assertContains(page, reverse("admin:auth_user_changelist"))
        self.assertContains(page, reverse("admin:core_partneraccessrequest_changelist") + "?status__exact=pending")
        self.assertContains(page, 'id="logout-form" method="post"')
        self.assertContains(page, "desk_shell.js", count=1)
        self.assertNotContains(page, "partner_desk.js")
        for app in page.context["available_apps"]:
            for item in app["models"]:
                for field in ("admin_url", "add_url"):
                    if item.get(field):
                        self.assertContains(page, f'href="{item[field]}"')

    def test_list_calendar_and_actions_are_available_without_scripting(self):
        self.client.force_login(self.owner)
        url = reverse("admin:auth_user_changelist")
        self.assertContains(self.client.get(url), 'class="ops-calendar">')
        page = self.client.get(url, {"date_joined__year": 2025, "date_joined__month": 5})
        self.assertContains(page, 'class="ops-calendar" open')
        self.assertContains(page, 'role="row"')
        self.assertContains(self.client.get(url), 'id="action-toggle"')
        self.assertContains(self.client.get(url), 'name="action"')
        self.assertNotContains(self.client.get(url, {"_popup": "1"}), "operations.js")
        self.assertNotContains(self.client.get(reverse("partner_admin:index")), "operations.js")

    def test_central_estimate_conversion_and_reopening_share_the_workshop_route(self):
        self.client.force_login(self.owner)
        estimates = reverse("admin:core_serviceestimate_changelist")
        estimate = ServiceEstimate.objects.create(
            booking=self.booking, status="sent", total_krw=30000,
            items=[{"title": "오일 필터", "amount_krw": 30000}],
        )
        self.assertContains(self.client.get(estimates), "작업지시로 전환")
        result = self.client.post(estimates, {"convert_estimate": estimate.pk})
        order = PartnerWorkOrder.objects.get(booking=self.booking)
        destination = reverse("partner_admin:core_partnerworkorder_change", args=[order.pk])
        self.assertRedirects(result, destination)
        self.assertContains(self.client.get(estimates), f'href="{destination}"')
        self.assertRedirects(self.client.post(estimates, {"convert_estimate": estimate.pk}), destination)
        self.assertEqual(PartnerWorkOrder.objects.filter(booking=self.booking).count(), 1)

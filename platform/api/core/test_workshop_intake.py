import csv
import io
import re
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from .models import (AppRuntimeSettings, NaverIdentity, Partner, PartnerAccessRequest, PartnerBooking,
                     PartnerCustomer, PartnerPart, PartnerStaff, PartnerStockMovement, PartnerVehicle,
                     Vehicle, VehicleOwnership)
from .workshop_import import COLUMNS


@override_settings(NAVER_CLIENT_ID="dummy", NAVER_CLIENT_SECRET="dummy",
                   NAVER_REDIRECT_URI="https://example.test/callback/",
                   CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
class IntakeTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.root = get_user_model().objects.create_superuser("ops")
        self.worker = get_user_model().objects.create_user("local-worker")
        self.owner = get_user_model().objects.create_user("local-owner")
        NaverIdentity.objects.create(user=self.worker, subject="local-subject", nickname="테스트 직원")
        self.shop = Partner.objects.create(name="시범매장", is_active=True, booking_enabled=True)
        self.other = Partner.objects.create(name="타업체", is_active=True)
        self.client.force_login(self.root)
        self.app = APIClient()
        self.app.force_authenticate(self.owner)
        self.vehicle = Vehicle.objects.create(model_name="MINI", plate_number="검수0394")
        VehicleOwnership.objects.create(vehicle=self.vehicle, user=self.owner)
        self.visit = (timezone.localtime() + timedelta(days=7)).replace(hour=10, minute=0, second=0, microsecond=0)
        self.inbox = reverse("partner_admin:intake")
        self.setup_url = reverse("partner_admin:setup")
        self.counts = reverse("partner_admin:intake-counts")
        AppRuntimeSettings.objects.get_or_create(pk=1)
        self.enterContext(patch("core.push.send_booking_notification"))
        self.status_push = self.enterContext(patch("core.push.send_booking_status_notification"))

    def request_visit(self):
        response = self.app.post("/api/bookings/", {"partner": self.shop.pk, "vehicle": self.vehicle.pk,
            "scheduled_at": self.visit.isoformat(), "service_type": "타이어 교체"}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return PartnerBooking.objects.get(pk=response.data["id"])

    def login_attempt(self):
        browser = Client()
        result = browser.get(reverse("partner_naver_start"), {"partner_id": self.shop.pk})
        state = parse_qs(urlparse(result["Location"]).query)["state"][0]
        with patch("core.auth_views.exchange_code", return_value="fake"), patch(
            "core.auth_views.get_profile", return_value={"id": "local-subject", "nickname": "테스트 직원"}
        ):
            return browser.get(reverse("naver_callback"), {"state": state, "code": "fake"})

    def grant(self, manage=True):
        self.client.force_login(self.worker)
        return PartnerStaff.objects.create(user=self.worker, partner=self.shop, can_manage_bookings=manage,
                                           can_verify_records=not manage)

    def test_oauth_approval_handover_and_app_refresh(self):
        visit = self.request_visit()
        self.assertEqual(self.client.get(self.counts).json()["unattended"], 1)
        self.assertContains(self.client.get(self.inbox+"?unassigned=1"), "타이어 교체")
        self.assertContains(self.client.get(self.setup_url), f"login/?partner_id={self.shop.pk}")
        self.assertContains(self.client.get("/admin/"), "본사 확인")
        self.assertIn("approval_pending", self.login_attempt().url)
        pending = PartnerAccessRequest.objects.get()
        self.assertFalse(PartnerStaff.objects.exists())
        before = self.app.get("/api/app/sync/").json()["member_revision"]
        with self.captureOnCommitCallbacks(execute=True):
            result = self.client.post(reverse("admin:core_partneraccessrequest_change", args=[pending.pk]),
                                      {"status": "approved", "can_manage_bookings": "on"})
        self.assertEqual(result.status_code, 302)
        self.assertNotEqual(before, self.app.get("/api/app/sync/").json()["member_revision"])
        self.assertEqual(self.client.get(self.counts).json()["unattended"], 0)
        ticket = re.search(rb"name='ticket' value='([^']+)'", self.login_attempt().content)[1].decode()
        staff = Client()
        self.assertEqual(staff.post(reverse("partner_naver_complete"), {"ticket": ticket}).status_code, 302)
        self.assertContains(staff.get(self.inbox), "타이어 교체")
        self.assertNotContains(staff.get(self.setup_url), self.other.name)
        self.app.force_authenticate(self.worker)
        self.assertTrue(self.app.get("/api/bookings/").json()[0]["can_manage"])
        self.assertFalse(self.app.get("/api/bookings/").json()[0]["can_verify_records"])
        self.app.force_authenticate(self.owner)
        data = {"decision": "confirmed", "booking": visit.pk, "version": visit.updated_at.isoformat(), "note": "입고 확인"}
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(staff.post(self.inbox, data).status_code, 302)
            self.assertEqual(self.client.post(self.inbox, dict(data, decision="rejected")).status_code, 302)
        self.status_push.assert_called_once()
        saved = self.app.get("/api/bookings/").json()[0]
        self.assertEqual((saved["status"], saved["partner_note"]), ("confirmed", "입고 확인"))

    def test_decisions_preserved_and_ticket_is_shop_bound(self):
        row = PartnerAccessRequest.objects.create(user=self.worker, partner=self.shop, status="rejected")
        self.assertIn("approval_rejected", self.login_attempt().url)
        row.refresh_from_db()
        self.assertEqual(row.status, "rejected")
        self.client.post(reverse("admin:core_partneraccessrequest_changelist"),
                         {"_selected_action": row.pk, "action": "reopen_rejected", "index": "0"})
        row.refresh_from_db()
        self.assertEqual(row.status, "pending")
        self.assertFalse(row.can_manage_bookings)
        membership = self.grant()
        ticket = re.search(rb"name='ticket' value='([^']+)'", self.login_attempt().content)[1].decode()
        membership.partner = self.other
        membership.save()
        browser = Client()
        self.assertIn("not_partner", browser.post(reverse("partner_naver_complete"), {"ticket": ticket}).url)
        self.assertNotIn("_auth_user_id", browser.session)
        self.assertIn("other_shop", self.login_attempt().url)
        self.assertEqual(browser.get(reverse("partner_naver_start"), {"partner_id": "abc"}).status_code, 302)

    def test_staff_isolation_and_rejection(self):
        self.grant()
        visit = self.request_visit()
        other = PartnerBooking.objects.create(partner=self.other, scheduled_at=self.visit, service_type="타업체전용")
        self.assertNotContains(self.client.get(self.inbox), "타업체전용")
        self.assertEqual(self.client.post(self.inbox, {"booking": other.pk}).status_code, 404)
        data = {"decision": "rejected", "booking": visit.pk, "version": visit.updated_at.isoformat()}
        self.assertContains(self.client.post(self.inbox, data, follow=True), "사유가 필요합니다")
        self.client.post(self.inbox, dict(data, note="마감"))
        self.assertEqual(self.app.get("/api/bookings/").json()[0]["status"], "rejected")

    def test_new_closure_blocks_both_approvals_but_allows_rejection(self):
        self.grant()
        visit = self.request_visit()
        self.shop.weekly_booking_schedule.update(is_closed=True)
        data = {"decision": "confirmed", "booking": visit.pk, "version": visit.updated_at.isoformat()}
        self.client.post(self.inbox, data)
        self.app.force_authenticate(self.worker)
        url = f"/api/bookings/{visit.pk}/respond/"
        self.assertEqual(self.app.post(url, {"status": "confirmed"}, format="json").status_code, 409)
        visit.refresh_from_db()
        self.assertEqual(visit.status, "requested")
        for reason in ("", "   ", None, [], 0):
            self.assertEqual(self.app.post(url, {"status": "rejected", "partner_note": reason}, format="json").status_code, 400)
        visit.refresh_from_db()
        self.assertEqual(visit.status, "requested")
        self.assertEqual(self.app.post(url, {"status": "rejected", "partner_note": "휴무"}, format="json").status_code, 200)

    def test_verify_only_cannot_manage_or_import(self):
        self.grant(manage=False)
        for url in [self.inbox, self.setup_url, self.counts, reverse("partner_admin:import-data")]:
            self.assertEqual(self.client.get(url).status_code, 403)

    def upload(self, kind, rows, token="", shop=None):
        file = io.StringIO()
        csv.writer(file).writerows([COLUMNS[kind], *rows])
        url = reverse("partner_admin:import-data") + f"?shop={(shop or self.shop).pk}&kind={kind}"
        return self.client.post(url, {"file": SimpleUploadedFile("old.csv", file.getvalue().encode("cp949")), "token":token})

    def test_import_preview_tamper_cross_shop_repeat_and_atomicity(self):
        self.grant()
        parts = [["A100", "", "필터", "", "개", "A", "1000", "2000", "8", "3"]]
        self.assertEqual(self.upload("parts", parts, shop=self.other).status_code, 404)
        token = self.upload("parts", parts).context["token"]
        changed = [parts[0][:8] + ["9", "3"]]
        self.assertContains(self.upload("parts", changed, token), "다시 검토")
        self.assertContains(self.upload("parts", parts*2), "3행")
        self.assertEqual(PartnerPart.objects.count(), 0)
        self.assertEqual(self.upload("parts", parts, token).status_code, 302)
        self.assertContains(self.upload("parts", parts, token), "중복")
        self.assertEqual(PartnerPart.objects.get().stock_quantity, 8)
        self.assertEqual(PartnerStockMovement.objects.get().quantity, 8)

    def test_only_local_customer_link_and_no_app_ownership_change(self):
        self.grant()
        rows = [["홍길동", "010-0000-0000", "검수 0001", "", "MINI", "2020", "20000"],
                ["홍길동", "01000000000", "검수 0002", "", "MINI", "", ""]]
        token = self.upload("customers", rows).context["token"]
        self.assertEqual(self.upload("customers", rows, token).status_code, 302)
        self.assertEqual(PartnerCustomer.objects.count(), 1)
        self.assertEqual(PartnerVehicle.objects.filter(customer=PartnerCustomer.objects.get()).count(), 2)
        self.assertEqual(VehicleOwnership.objects.count(), 1)
        self.assertContains(self.upload("customers", rows, token), "중복")

    def test_admin_and_calendar_cannot_skip_active_order(self):
        from .models import PartnerWorkOrder
        visit = self.request_visit()
        visit.status = "confirmed"
        visit.save()
        PartnerWorkOrder.objects.create(partner=self.shop, booking=visit, status="in_progress")
        for namespace in ("admin", "partner_admin"):
            data = {"booking_version": visit.updated_at.isoformat(), "_booking_version": visit.updated_at.isoformat(),
                    "status": "completed", "scheduled_at_0": str(self.visit.date()), "scheduled_at_1": "10:00:00",
                    "duration_minutes": 60, "assigned_resource": "", "partner_note": "", "_save": "저장"}
            result = self.client.post(reverse(f"{namespace}:core_partnerbooking_change", args=[visit.pk]), data)
            self.assertContains(result, "작업지시에서 완료")
            visit.refresh_from_db()
            self.assertEqual(visit.status, "confirmed")

    def test_all_startup_links_and_central_dashboard(self):
        from html import unescape
        for name in ["index", "setup", "intake"]:
            path = reverse("partner_admin:" + name)
            result = self.client.get(path)
            self.assertContains(result, "예약 접수함")
            if name == "setup":
                links = re.findall(r'href="(/(?:partner-admin|admin)/[^"]*)"', result.content.decode().split('<main class="shopdesk">')[1])
                self.assertGreater(len(links), 12)
                for link in set(links):
                    response = self.client.get(unescape(link))
                    self.assertEqual(response.status_code, 200, link)
        self.assertContains(self.client.get("/admin/"), '/partner-admin/intake/')

    def test_manual_link_cannot_grant_review_account_or_change_shops_silently(self):
        from .models import AppReviewAccount
        url = reverse("admin:core_partnerstaff_add")
        data = {"partner": self.shop.pk, "user": self.worker.pk, "can_manage_bookings": "on", "is_active": "on"}
        PartnerStaff.objects.create(partner=self.other, user=self.worker, can_manage_bookings=True)
        self.assertContains(self.client.post(url, data), "기존 권한을 먼저 확인")
        AppReviewAccount.objects.create(user=self.owner, username="test-review")
        self.assertContains(self.client.post(url, dict(data, user=self.owner.pk)), "활성 일반 회원")
        self.assertFalse(PartnerStaff.objects.filter(partner=self.shop).exists())

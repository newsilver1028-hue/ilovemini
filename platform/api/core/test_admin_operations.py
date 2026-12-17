from datetime import datetime, timedelta, timezone as utc
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import (
    AppReviewAccount, LedgerEntry, OilOrder, OilPackage, Partner, PartnerAccessRequest,
    PartnerBooking, PartnerPackageSettlement, PartnerStaff, PushDevice, Vehicle,
)
from .push import send_booking_status_notification


class AdminOperationsTests(TestCase):
    def setUp(self):
        self.root = get_user_model().objects.create_superuser("ops-root")
        self.client.force_login(self.root)
        self.member = get_user_model().objects.create_user("applicant")
        self.shop = Partner.objects.create(name="첫번째 업체", is_active=True)
        self.other = Partner.objects.create(name="두번째 업체", is_active=True, phone="070",
                                            address="서울", hours="평일")
        self.other.weekly_booking_schedule.filter(weekday=6).update(is_closed=True)
        self.application = PartnerAccessRequest.objects.create(partner=self.shop, user=self.member)
        self.url = reverse("admin:core_partneraccessrequest_changelist")
        self.detail = reverse("admin:core_partneraccessrequest_change", args=[self.application.pk])

    def action(self, name):
        return self.client.post(self.url, {"action": name, "_selected_action": self.application.pk,
                                          "index": "0"}, follow=True)

    def test_queue_and_filter_reset(self):
        PartnerAccessRequest.objects.create(partner=self.other, user=self.member, status="rejected")
        self.assertContains(self.client.get(reverse("admin:index")), "업체 권한 승인 대기 1건")
        self.assertEqual(self.client.get(self.url).context["cl"].result_count, 2)
        self.assertEqual(self.client.get(self.url, {"status__exact":"pending"}).context["cl"].result_count, 1)

    def test_no_permissions_cannot_approve_and_pending_does_not_revoke(self):
        staff = PartnerStaff.objects.create(partner=self.shop, user=self.member, can_manage_bookings=True)
        for response in [self.action("approve_selected"), self.client.post(self.detail, {"status":"approved"})]:
            self.assertContains(response, "하나 이상 선택하세요")
        self.assertEqual(self.client.post(self.detail, {"status":"pending"}).status_code, 302)
        self.application.refresh_from_db()
        self.assertIsNone(self.application.reviewed_at)
        self.assertIsNone(self.application.reviewed_by)
        staff.refresh_from_db()
        self.assertTrue(staff.is_active and staff.can_manage_bookings)

    def test_rejection_does_not_remove_an_independent_grant(self):
        staff = PartnerStaff.objects.create(partner=self.shop, user=self.member, can_manage_bookings=True)
        self.action("reject_selected")
        staff.refresh_from_db()
        self.assertTrue(staff.is_active)
        self.application.refresh_from_db()
        self.assertEqual(self.application.status, "rejected")

    def test_approved_only_once_with_explicit_selection(self):
        self.assertEqual(self.client.post(self.detail, {"status":"approved","can_manage_bookings":"on"}).status_code,302)
        self.assertEqual(self.client.get(self.detail).status_code,200)
        self.action("reject_selected")
        self.application.refresh_from_db()
        self.assertEqual(self.application.status,"approved")
        self.assertEqual(self.application.reviewed_by,self.root)
        staff = PartnerStaff.objects.get(user=self.member)
        self.assertTrue(staff.is_active and staff.can_manage_bookings)
        self.assertFalse(staff.can_verify_records)

    def test_approval_respects_existing_membership_and_review_accounts(self):
        data = {"status":"approved","can_manage_bookings":"on"}
        existing = PartnerStaff.objects.create(partner=self.other,user=self.member,can_manage_bookings=True)
        self.assertContains(self.client.post(self.detail,data),"소속을 먼저 확인")
        existing.refresh_from_db()
        self.assertTrue(existing.is_active)
        existing.delete()
        self.shop.is_active=False
        self.shop.save()
        self.assertContains(self.client.post(self.detail,data),"비활성 업체")
        self.shop.is_active=True
        self.shop.save()
        AppReviewAccount.objects.create(user=self.member,username="review")
        self.assertContains(self.client.post(self.detail,data),"권한을 부여할 수 없습니다")
        self.assertFalse(PartnerStaff.objects.exists())

    def test_pending_choices_bulk_approval(self):
        self.assertEqual(self.client.post(self.detail, {"status":"pending","can_verify_records":"on"}).status_code,302)
        self.assertContains(self.action("approve_selected"),"1건을 승인 처리")
        self.assertTrue(PartnerStaff.objects.get().can_verify_records)

    def test_profile_default_hours_and_inactive_bookings(self):
        inactive=Partner.objects.create(name="미노출")
        PartnerBooking.objects.create(customer=self.member,partner=inactive,scheduled_at=timezone.now(),status="confirmed")
        for key in ("profile","default_hours"):
            result = self.client.get(reverse("admin:core_partner_changelist"), {"segment":key})
            self.assertEqual(list(result.context["cl"].queryset),[self.shop])
        hours = reverse("partner_admin:core_partnerweeklyschedule_changelist") + f"?partner_id__exact={self.shop.pk}"
        self.assertContains(result, hours)
        weekly = self.client.get(hours)
        self.assertEqual(weekly.context["cl"].result_count, 7)
        self.assertEqual({r.partner_id for r in weekly.context["cl"].queryset}, {self.shop.pk})
        dash=self.client.get(reverse("admin:index"))
        self.assertContains(dash,"주 7일 기본 예약 시간 1곳")
        self.assertContains(dash,"비활성 업체의 대기·확정 예약 1건")
        page=self.client.get(reverse("admin:core_partnerbooking_changelist"), {"attention":"inactive"})
        self.assertContains(page,"(비활성 업체)")

    def test_booking_day_uses_store_and_list_filters_and_local_time(self):
        start=datetime(2026,12,13,18,30,tzinfo=utc.utc)
        vehicle=Vehicle.objects.create(model_name="MINI")
        for shop in [self.shop,self.other]:
            for status in ("confirmed","requested"):
                booking=PartnerBooking.objects.create(customer=self.member, partner=shop,
                    scheduled_at=start, service_type=status, status=status)
            LedgerEntry.objects.create(vehicle=vehicle, partner=shop, entry_date="2026-12-14",
                kind="service", source="partner", amount_krw=42000)
        url=reverse("admin:core_partnerbooking_changelist")
        query=dict(scheduled_at__year=2026,scheduled_at__month=12,scheduled_at__day=14,
                   partner__id__exact=self.shop.pk,status="confirmed")
        page=self.client.get(url,query)
        report=page.context["booking_day_report"]
        self.assertEqual(report["booking_count"],1)
        self.assertEqual([r["partner"] for r in report["partners"]],[self.shop])
        self.assertContains(page, "2026-12-14 03:30")
        PushDevice.objects.create(user=self.member,installation_id="test",platform="android")
        with patch("core.push._ensure_firebase",return_value=True), patch("core.push.messaging.send_each_for_multicast") as notify:
            send_booking_status_notification(booking)
            self.assertIn("12월 14일 03:30",notify.call_args.args[0].notification.body)
        self.member.is_staff=True
        self.member.save()
        self.member.user_permissions.add(Permission.objects.get(codename="view_partnerbooking"))
        self.client.force_login(self.member)
        page=self.client.get(url,query)
        self.assertNotContains(page,"42,000원")
        self.assertNotContains(page,"업체별 인증 정비·포인트 실적")

    def test_missing_booking_is_flagged_without_payment_changes(self):
        rate=OilPackage.objects.create(partner=self.shop,name="엔진오일",labor=12000,price=45000)
        order=OilOrder.objects.create(partner=self.shop,package=rate,reference="um-lost",price=45000,
            scheduled_at=timezone.now(),duration_minutes=60,expires=timezone.now(),labor=12000,filters=0,status="paid")
        PartnerPackageSettlement.objects.create(partner=self.shop,reference=order.reference,labor=12000)
        self.assertContains(self.client.get(reverse("admin:index")),"예약·정산 연결 확인 필요 1건")
        page=self.client.get(reverse("admin:core_oilorder_changelist"),{"status__exact":"broken"})
        self.assertContains(page,order.reference)
        self.assertEqual(self.client.get(reverse("partner_admin:package-upcoming")).json()["expected"],0)

    def test_admin_index_list_links(self):
        index=self.client.get(reverse("admin:index"))
        for group in index.context["app_list"]:
            for model in group["models"]:
                for link in ("admin_url","add_url"):
                    if model.get(link):
                        with self.subTest(model=model["object_name"],link=link):
                            response=self.client.get(model[link], follow=True)
                            self.assertEqual(response.status_code, 200)

    def test_central_booking_version_and_status_choices(self):
        visit = (timezone.localtime() + timedelta(days=2)).replace(hour=10, minute=0, second=0, microsecond=0)
        booking = PartnerBooking.objects.create(customer=self.member,partner=self.shop,scheduled_at=visit)
        url = reverse("admin:core_partnerbooking_change", args=[booking.pk])
        page = self.client.get(url)
        self.assertContains(page,'name="booking_version"')
        self.assertNotContains(page,'value="completed"')
        data = dict(status="confirmed",booking_version=booking.updated_at.isoformat(),partner_note="메모")
        self.assertEqual(self.client.post(url,data).status_code,302)
        booking.refresh_from_db()
        self.assertEqual(booking.status,"confirmed")
        self.assertContains(self.client.post(url,{**data,"status":"completed"}),"예약이 변경되었습니다")
        booking.refresh_from_db()
        self.assertEqual(booking.status,"confirmed")

    def test_read_only_partner_form(self):
        self.member.is_staff=True
        self.member.save()
        self.member.user_permissions.add(Permission.objects.get(codename="view_partner"))
        self.client.force_login(self.member)
        page = self.client.get(reverse("admin:core_partner_change",args=[self.shop.pk]))
        self.assertContains(page,self.shop.name)
        self.assertNotContains(page,'name="_save"')

    def test_active_staff_needs_a_role(self):
        url = reverse("admin:core_partnerstaff_add")
        data = dict(user=self.member.pk,partner=self.shop.pk,is_active="on")
        self.assertContains(self.client.post(url,data), "하나 이상 선택하세요")
        self.assertFalse(PartnerStaff.objects.exists())
        self.assertEqual(self.client.post(url, {**data, "can_manage_bookings":"on"}).status_code,302)
        self.assertTrue(PartnerStaff.objects.get().can_manage_bookings)

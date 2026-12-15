import re

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import Partner, PartnerBooking, PartnerStaff, PartnerWorkOrder as Order, PartnerWorkResource as Resource


class WorkshopBoardTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("board-advisor")
        self.shop = Partner.objects.create(name="정비 테스트점", is_active=True)
        self.other = Partner.objects.create(name="외부 매장", is_active=True)
        self.staff = PartnerStaff.objects.create(partner=self.shop, user=self.user, is_active=True,
                                                  can_manage_bookings=True, can_verify_records=True)
        self.tech = Resource.objects.create(partner=self.shop, kind="technician", name="시범 정비사")
        self.bay = Resource.objects.create(partner=self.shop, kind="bay", name="리프트 3")
        self.foreign = Resource.objects.create(partner=self.other, kind="bay", name="외부 작업대")
        self.booking = PartnerBooking.objects.create(partner=self.shop, scheduled_at=timezone.now(),
            assigned_resource=self.tech, status="confirmed", service_type="시범")
        self.order = Order.objects.create(partner=self.shop, plate_number="검수1234", vehicle_model="MINI",
            booking=self.booking, status="inspecting", assigned_resource=self.tech, quote_status="approved")
        self.external = Order.objects.create(partner=self.other, plate_number="외부9876")
        self.client.force_login(self.user)
        self.url = reverse("partner_admin:workshop-board")

    def assignment(self, **kwargs):
        return {"work_order_id":self.order.pk, "version":self.order.updated_at.isoformat(),
                "technician_name":self.tech.name, "bay":self.bay.pk, **kwargs}

    def test_grouping_search_and_scope(self):
        free = Order.objects.create(partner=self.shop, plate_number="미배정차")
        for status in ["completed", "cancelled"]:
            Order.objects.create(partner=self.shop, status=status, plate_number="종료차")
        page = self.client.get(self.url)
        self.assertContains(page, "진행 작업 2건")
        self.assertContains(page, "시범 정비사")
        self.assertContains(page, 'name="version"')
        self.assertNotContains(page, "종료차")
        self.assertNotContains(page, "외부")
        self.assertContains(page, reverse("partner_admin:core_partnerworkorder_change", args=[self.order.pk]))
        for params in ({"q":"검수"}, {"q":self.tech.name}, {"q":f"#{self.order.pk}"}, {"status":"inspecting"}):
            with self.subTest(params=params):
                self.assertEqual(list(self.client.get(self.url, params).context["page"]), [self.order])
        self.assertEqual(list(self.client.get(self.url, {"unassigned":"1"}).context["page"]), [free])
        self.assertEqual(len(self.client.get(self.url, {"group":"bay","unassigned":"1"}).context["page"]), 2)
        self.assertEqual(self.client.get(self.url, {"partner":self.other.pk}).status_code, 404)

    def test_assign_preserves_booking_and_quote_and_logs_action_once(self):
        rendered = self.client.get(self.url).content.decode()
        version = re.search(r'name="version" value="([^"]+)"', rendered)[1]
        data = self.assignment(version=version)
        self.assertRedirects(self.client.post(self.url+"?group=bay", data), self.url+"?group=bay")
        self.order.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.assigned_resource, self.tech)
        self.assertEqual(self.order.assigned_resource, self.bay)
        self.assertEqual((self.order.technician_name, self.order.status, self.order.quote_status),
                         (self.tech.name, "inspecting", "approved"))
        self.assertEqual(self.client.post(self.url, data).status_code, 409)
        log = LogEntry.objects.get(action_flag=CHANGE, user=self.user)
        self.assertEqual(log.object_id, str(self.order.pk))
        self.assertIn(self.bay.name, log.change_message)
        page = self.client.get(self.url, {"group":"bay", "q":"리프트"})
        self.assertEqual(page.context["page"][0].lane, (self.shop,self.bay.name))

    def test_resource_precedence_and_unassignment_survive_work_order_save(self):
        self.assertEqual(self.client.post(self.url, self.assignment()).status_code, 302)
        self.order.refresh_from_db()
        def edit(**kwargs):
            response = self.client.post(reverse("partner_admin:core_partnerworkorder_change", args=[self.order.pk]), {
                "_work_order_version":self.order.updated_at.isoformat(), "status":"inspecting",
                "quoted_total_krw":0, "final_total_krw":0, "paid_amount_krw":0, "_save":"저장",
                "lines-TOTAL_FORMS":0, "lines-INITIAL_FORMS":0, "payments-TOTAL_FORMS":0, "payments-INITIAL_FORMS":0,
                **kwargs,
            })
            self.assertEqual(response.status_code, 302)
            self.order.refresh_from_db()
        edit()
        self.assertEqual((self.order.assigned_resource,self.order.technician_name), (self.bay,self.tech.name))
        self.assertEqual(self.client.post(self.url, self.assignment(bay="")).status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual(self.order.assigned_resource, self.tech)
        self.assertEqual(self.client.post(self.url, self.assignment(bay="",technician_name="")).status_code,302)
        self.order.refresh_from_db()
        edit()
        self.assertIsNone(self.order.assigned_resource)
        self.assertEqual(self.order.technician_name,"")

    def test_invalid_cross_shop_and_closed_assignments(self):
        inactive = Resource.objects.create(name="미사용", partner=self.shop, kind="bay", is_active=False)
        for key in (self.foreign.pk, self.tech.pk, inactive.pk):
            self.assertEqual(self.client.post(self.url, self.assignment(bay=key)).status_code,400)
        self.assertEqual(self.client.post(self.url,self.assignment(work_order_id=self.external.pk)).status_code,404)
        self.assertEqual(self.client.post(self.url,self.assignment(version="invalid")).status_code,400)
        self.assertEqual(self.client.post(self.url,{"work_order_id":self.order.pk,"version":self.order.updated_at.isoformat()}).status_code,400)
        Order.objects.filter(pk=self.order.pk).update(status="completed")
        self.assertEqual(self.client.post(self.url, self.assignment()).status_code,409)
        self.assertFalse(LogEntry.objects.exists())

    def test_record_only_staff_denied(self):
        self.staff.can_manage_bookings=False
        self.staff.save()
        self.assertEqual(self.client.get(self.url).status_code,403)
        self.assertEqual(self.client.post(self.url,self.assignment()).status_code,403)

    def test_page_keeps_group_count_and_filters(self):
        Order.objects.bulk_create([Order(partner=self.shop,vehicle_model="작업샘플") for _ in range(51)])
        response=self.client.get(self.url, {"q":"작업샘플","page":"2"})
        self.assertContains(response,"총 51건")
        self.assertEqual(len(response.context["page"]),3)

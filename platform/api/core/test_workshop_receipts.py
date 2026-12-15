from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import (
    Partner, PartnerBooking, PartnerCustomer, PartnerFinancialEntry as Entry, PartnerPackageSettlement,
    PartnerPayment, PartnerStaff, PartnerWorkOrder as Order, WorkshopReceipt,
)


class ReceiptTests(TestCase):
    def setUp(self):
        self.shop = Partner.objects.create(name="검수점", is_active=True)
        self.other = Partner.objects.create(name="다른 업체", is_active=True)
        self.worker = get_user_model().objects.create_user("receipt_test")
        self.staff = PartnerStaff.objects.create(partner=self.shop, user=self.worker,
                                                 is_active=True, can_manage_bookings=True)
        self.client.force_login(self.worker)
        self.url = reverse("partner_admin:workshop-receivables")
        self.customer = PartnerCustomer.objects.create(partner=self.shop, name="고객", phone="010-0000-2222")
        self.job = self.job_for(customer=self.customer, paid_amount_krw=10000)
        self.detail = f"{self.url}?order={self.job.pk}"

    def job_for(self, **data):
        return Order.objects.create(partner=data.pop("partner", self.shop),
            status=data.pop("status", "completed"), completed_at=timezone.now()-timedelta(days=45),
            plate_number="검수2234", customer_name="고객", contact_phone="010-0000-2222",
            final_total_krw=50000, **data)

    def body(self, **kwargs):
        return {"token":self.client.get(self.detail).context["token"], "action":"record",
                "amount":15000, "method":"cash", "verified":"on", **kwargs}

    def test_groups_customers_but_does_not_merge_names_or_stores(self):
        self.job_for(customer=self.customer)
        self.job_for()
        self.job_for()
        self.job_for(status="ready")
        self.job_for(status="cancelled")
        self.job_for(partner=self.other)
        resp = self.client.get(self.url, {"q":"01000002222","age":"30"})
        self.assertEqual(resp.context["total"],190000)
        self.assertEqual(len(resp.context["page"]),3)
        self.assertContains(resp, "90,000원")
        self.assertContains(resp, "최장 45일 경과")
        self.assertNotContains(resp, "다른 업체")
        self.assertEqual(self.client.get(self.url, {"age":"60"}).context["total"], 0)
        self.assertEqual(self.client.get(self.url, {"account":self.job.pk}).context["total"],90000)

    def test_drilldown_keeps_filtered_amount(self):
        recent = self.job_for(customer=self.customer)
        Order.objects.filter(pk=recent.pk).update(completed_at=timezone.now())
        filters = {"q": "2234", "age": "30"}
        page = self.client.get(self.url, filters)
        self.assertContains(page, f'?q=2234&amp;age=30&amp;account={self.job.pk}')
        detail = self.client.get(self.url, dict(filters, account=self.job.pk))
        self.assertEqual(detail.context["total"], 40000)
        self.assertContains(detail, "이 고객 전체 미수 보기")
        self.assertEqual(self.client.get(self.url, {"q": f"WO-261216-{recent.pk}"}).context["total"], 50000)

    def test_partial_then_full_collection_and_void_only_one_receipt(self):
        post = self.body()
        for _ in range(2):
            self.assertRedirects(self.client.post(self.url, post), self.detail)
        self.job.refresh_from_db()
        self.assertEqual(self.job.paid_amount_krw,25000)
        self.assertEqual(Entry.objects.posted().get().amount_krw,15000)
        self.client.post(self.url, self.body(amount=25000, method="transfer"))
        self.assertEqual(self.client.get(self.url).context["total"],0)
        self.assertFalse(PartnerPayment.objects.exists())
        self.assertContains(self.client.get(self.url,{"mode":"history"}),"25,000원")
        self.assertEqual(self.client.get(reverse("partner_admin:partner-operations-report")).context["income"],40000)
        page=self.client.get(self.detail).context["page"]
        cancel={"token":page[0].token,"action":"void","reason":"입력 실수","verified":"on"}
        self.client.post(self.url,{**cancel,"reason":""})
        self.assertEqual(Entry.objects.posted().count(),2)
        for _ in range(2):
            self.client.post(self.url,cancel)
        self.job.refresh_from_db()
        self.assertEqual((self.job.status, self.job.paid_amount_krw), ("completed",25000))
        self.assertEqual(Entry.objects.count(),2)
        self.assertEqual(Entry.objects.posted().get().amount_krw,15000)
        self.assertEqual(WorkshopReceipt.objects.get(voided_by=self.worker).void_reason,"입력 실수")
        self.assertEqual(self.client.get(reverse("partner_admin:partner-operations-report")).context["income"],15000)
        self.assertEqual(self.client.get(reverse("partner_admin:index")).context["partner_dashboard"]["month_income"],15000)
        self.assertEqual(self.client.get(reverse("partner_admin:core_partnerfinancialentry_changelist")).context["cl"].result_count,1)
        self.assertContains(self.client.get(self.detail),"입력 실수")

    def test_scope_and_status(self):
        other = self.job_for(partner=self.other)
        for job in (self.job_for(status="ready"),other):
            for param in ("order","account"):
                self.assertEqual(self.client.get(self.url,{param:job.pk}).status_code,404)
        payload=self.body()
        self.staff.can_manage_bookings=False
        self.staff.save()
        self.assertEqual(self.client.post(self.url,payload).status_code,403)
        self.assertEqual(self.client.get(self.url).status_code,403)

    def test_overpayment_invalid_and_stale_version(self):
        post=self.body()
        for change in ({"amount":40001},{"amount":0},{"verified":""},{"method":"invalid"},{"action":"void"}):
            self.client.post(self.url,{**post,**change})
        self.assertEqual(self.client.post(self.url,{**post,"token":"bad"}).status_code,403)
        self.job.paid_amount_krw=15000
        self.job.save()
        self.client.post(self.url,post)
        self.assertFalse(WorkshopReceipt.objects.exists())
        self.assertFalse(Entry.objects.exists())

    def test_prepaid_extra_charge_confirmation_and_rollback(self):
        booking=PartnerBooking.objects.create(partner=self.shop, customer=self.worker, service_type="오일",
                                               status="completed",scheduled_at=timezone.now())
        PartnerPackageSettlement.objects.create(partner=self.shop,booking=booking,reference="um-receipt",
                                                 labor=10000,filters=30000,state="due")
        self.job.booking=booking
        self.job.save()
        body=self.body()
        self.client.post(self.url,body)
        self.assertFalse(Entry.objects.exists())
        body["extra_only"]="on"
        with patch.object(Order,"save",side_effect=RuntimeError()), self.assertRaises(RuntimeError):
            self.client.post(self.url,body)
        self.assertFalse(Entry.objects.exists())
        self.assertFalse(WorkshopReceipt.objects.exists())
        self.client.post(self.url,body)
        self.assertEqual(Entry.objects.get().amount_krw,15000)
        self.assertEqual(PartnerPackageSettlement.objects.get().state,"due")

    def test_menu_and_closed_work_link(self):
        dashboard=self.client.get(reverse("partner_admin:index"))
        for name in ("workshop-receivables","workshop-storage","workshop-board","part-history"):
            self.assertContains(dashboard, reverse("partner_admin:"+name))
            page = self.client.get(reverse("partner_admin:"+name))
            self.assertEqual(page.status_code,200)
            self.assertContains(page,'aria-label="정비 업무 바로가기"')
        closed=self.client.get(reverse("partner_admin:core_partnerworkorder_change",args=[self.job.pk]))
        self.assertContains(closed,self.detail)

    def test_workshop_export_separates_audit_from_booked_income_and_other_shops(self):
        from io import BytesIO
        from uuid import uuid4
        from openpyxl import load_workbook
        from .models import PartnerWarehouse, PartnerPart, WarehouseEvent, WarehouseStock
        self.client.post(self.url,self.body())
        first=self.client.get(self.detail).context["page"][0]
        self.client.post(self.url,{"token":first.token,"action":"void","reason":"재입력","verified":"on"})
        self.client.post(self.url,self.body(amount=11000))
        for shop in [self.shop,self.other]:
            wh=PartnerWarehouse.objects.create(partner=shop,name="창고2")
            part=PartnerPart.objects.create(partner=shop,stock_quantity=10,name="필터")
            WarehouseStock.objects.create(part=part,warehouse=wh,quantity=3)
            WarehouseEvent.objects.create(operation_id=uuid4(),part=part,kind="move",destination=wh,
                before=10,after=7,destination_after=3,total_after=10)
        export=self.client.get(reverse("partner_admin:partner-workshop-export"))
        book=load_workbook(BytesIO(export.content),read_only=True)
        self.assertEqual([r[4] for r in list(book['입금경비'].values)[1:]],[11000])
        self.assertEqual([r[7] for r in list(book['미수 회수 이력'].values)[1:]],["취소","등록"])
        self.assertEqual([r[0] for r in list(book['보조창고 재고'].values)[1:]],["검수점"])
        self.assertEqual([r[1] for r in list(book['창고 이동 및 실사'].values)[1:]],["검수점"])

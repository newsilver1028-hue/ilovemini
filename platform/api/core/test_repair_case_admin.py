from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import DoctorReview, PartnerWorkOrder, RepairCase
from .partner_admin import partner_admin_site
from .repair_fixtures import repair_case


class RepairCaseAdminTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser(username="case-reviewer")
        self.client.force_login(self.admin)
        self.case = repair_case(status="pending")
        self.list_url = reverse("admin:core_repaircase_changelist")
        self.edit_url = self.edit_path(self.case)

    @staticmethod
    def edit_path(case):
        return reverse("admin:core_repaircase_change", args=[case.pk])

    def approval(self, case):
        page = self.client.get(self.edit_path(case))
        self.assertContains(page, 'name="source_signature"')
        signature = page.context["adminform"].form["source_signature"].value()
        return {
            "source_signature": signature, "status": "approved", "resolved": "on",
            "manufacturer": "현대", "model_name": "그랜저", "vehicle_code": "", "model_year": "",
            "question": "루프랙 고정 소음", "outcome": "고정부 점검 후 소음이 사라졌습니다.",
            "rights_ref": "direct:ticket-001" if case.report_id else "partner:ticket-001",
            "allow_ai": "on", "_save": "저장",
        }

    def test_queue_is_superuser_only_even_with_explicit_model_permissions(self):
        self.assertFalse(partner_admin_site.is_registered(RepairCase))
        self.assertContains(self.client.get(reverse("admin:index")), self.list_url)
        data = self.approval(self.case)
        staff = get_user_model().objects.create_user(username="other-staff", is_staff=True)
        staff.user_permissions.add(*Permission.objects.filter(content_type__app_label="core",
                                                              content_type__model="repaircase"))
        self.client.force_login(staff)
        self.assertNotContains(self.client.get(reverse("admin:index")), self.list_url)
        for url in (self.list_url, self.edit_url, reverse("admin:core_repaircase_history", args=[self.case.pk])):
            self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(self.edit_url, data).status_code, 403)
        self.case.refresh_from_db()
        self.assertEqual(self.case.status, "pending")

    def test_no_manual_creation_or_deletion(self):
        self.assertEqual(self.client.post(reverse("admin:core_repaircase_add"), {}).status_code, 403)
        delete_url = reverse("admin:core_repaircase_delete", args=[self.case.pk])
        self.assertEqual(self.client.post(delete_url, {"post": "yes"}).status_code, 403)
        self.assertNotContains(self.client.get(self.list_url), "delete_selected")
        self.assertEqual(RepairCase.objects.count(), 1)

    def test_admin_can_check_retrieval_status_and_find_review(self):
        with override_settings(MINI_DOCTOR_CASES_ENABLED=True):
            self.assertContains(self.client.get(self.list_url, {"q": "그랜저"}), "승인 사례 AI 참고 켜짐")
        with override_settings(MINI_DOCTOR_CASES_ENABLED=False):
            self.assertContains(self.client.get(self.list_url), "AI 참고 꺼짐")
        draft = repair_case(member_report=True, status="pending")
        draft.report.done = False
        draft.report.save()
        self.assertContains(self.client.get(self.edit_path(draft)),
                            reverse("admin:core_doctorreview_change", args=[draft.report_id]))

    def test_readonly_work_order_excerpt_escapes_markup_and_masks_identifiers(self):
        PartnerWorkOrder.objects.filter(pk=self.case.work_order_id).update(
            contact_phone="010-0000-1111", plate_number="123가1234", technician_name="테스트기사",
            customer_message="비공개 고객 안내",
            customer_concern="고객테스트 원문 증상 <script>alert(11)</script> 010-0000-1111",
            work_notes="테스트기사 원문 작업 123가1234 ab@example.com 02-1234-5678",
        )
        response = self.client.get(self.edit_url)
        for text in ("원문 증상", "원문 점검", "원문 작업", "&lt;script&gt;alert(11)&lt;/script&gt;"):
            self.assertContains(response, text)
        for text in ("<script>alert(11)", "고객테스트", "테스트기사", "123가1234", "010-0000-1111",
                     "02-1234-5678", "ab@example.com", "비공개 메모", "비공개 고객 안내"):
            self.assertNotContains(response, text)
        form = response.context["adminform"].form
        for field in ("work_order", "report", "source_stamp", "reviewed_by", "reviewed_at"):
            self.assertNotIn(field, form.fields)
        self.assertNotContains(self.client.get(self.list_url), "원문 증상")

    def test_approve_then_withdraw_rejects_an_older_approval(self):
        data = self.approval(self.case)
        data.update(reviewed_by="9999", reviewed_at="2001-01-01", work_order="9999")
        source_id = self.case.work_order_id
        self.assertRedirects(self.client.post(self.edit_url, data), self.list_url)
        self.case.refresh_from_db()
        self.assertEqual(self.case.status, "approved")
        self.assertEqual(self.case.work_order_id, source_id)
        self.assertEqual(self.case.reviewed_by, self.admin)
        self.assertIsNotNone(self.case.reviewed_at)
        self.assertTrue(self.case.allow_ai)
        self.assertFalse(self.case.allow_training)
        self.assertTrue(self.case.terms.exists())
        previous = self.approval(self.case)
        self.assertRedirects(self.client.post(self.edit_url, dict(previous, status="withdrawn")), self.list_url)
        self.assertContains(self.client.post(self.edit_url, previous), "다시 검토")
        self.case.refresh_from_db()
        self.assertEqual(self.case.status, "withdrawn")
        self.assertFalse(self.case.allow_ai or self.case.allow_training)
        self.assertEqual((self.case.question, self.case.outcome, self.case.rights_ref), ("", "", ""))
        self.assertFalse(self.case.terms.exists())

    def test_shared_question_hides_member_and_memo_training_requires_separate_choice(self):
        case = repair_case(member_report=True, status="pending")
        DoctorReview.objects.filter(pk=case.report_id).update(memo="운영자만 보는 메모")
        url = self.edit_path(case)
        page = self.client.get(url)
        self.assertContains(page, "원문 루프랙 고정 소음에 대해 질문합니다")
        self.assertNotContains(page, case.report.member.username)
        self.assertNotContains(page, "운영자만 보는 메모")
        data = self.approval(case)
        data["allow_training"] = "on"
        self.assertRedirects(self.client.post(url, data), self.list_url)
        case.refresh_from_db()
        self.assertEqual(case.status, "approved")
        self.assertTrue(case.allow_training)

    def test_training_only_member_summary_does_not_enter_ai_search(self):
        case = repair_case(member_report=True, status="pending")
        url = self.edit_path(case)
        data = self.approval(case)
        data.pop("allow_ai")
        data.update(allow_training="on", manufacturer="MINI", model_name="쿠퍼", vehicle_code="F56")
        self.assertRedirects(self.client.post(url, data), self.list_url)
        case.refresh_from_db()
        self.assertTrue(case.allow_training)
        self.assertFalse(case.allow_ai)
        self.assertFalse(case.terms.exists())
        self.assertContains(self.client.get(url), '<option value="쿠퍼" selected>')

    def test_missing_tampered_and_stale_source_signatures_do_not_approve(self):
        data = self.approval(self.case)
        for signature in ("", "invalid"):
            response = self.client.post(self.edit_url, dict(data, source_signature=signature))
            self.assertContains(response, "다시 검토")
        # Update the source without signals so the case timestamp does not change.
        PartnerWorkOrder.objects.filter(pk=self.case.work_order_id).update(work_notes="작업 내용 수정")
        self.assertContains(self.client.post(self.edit_url, data), "다시 검토")
        self.case.refresh_from_db()
        self.assertEqual(self.case.status, "pending")
        self.assertIsNone(self.case.reviewed_at)
        self.assertFalse(self.case.terms.exists())

"""Integration tests use real API views, authorization, database and quota accounting."""
import json
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management import call_command, CommandError
from django.test import TestCase, override_settings, RequestFactory
from django.utils import timezone
from rest_framework.test import APIClient

from .auth_views import detach_partner_records
from .doctor_cases import matching_cases
from .models import (
    AssistantCall, DoctorReview, PartnerBooking, PartnerPart, PartnerStaff, PartnerWorkOrder,
    PartnerWorkOrderLine, RepairCase, RepairCaseTerm, Vehicle, VehicleOwnership,
)
from .partner_admin import partner_admin_site
from .repair_fixtures import repair_case
from .test_assistant import URL, ai_result
from .work_order_admin import PartnerWorkOrderAdmin


@override_settings(MINI_DOCTOR_CASES_ENABLED=True)
class KnowledgeLifecycleTests(TestCase):
    def test_backfill_is_explicit_limited_and_preserves_withdrawals(self):
        kept = repair_case()
        withdrawn = repair_case(status="withdrawn")
        for case in [repair_case(), repair_case(), repair_case(member_report=True)]:
            case.delete()
        output = StringIO()
        with self.assertRaises(CommandError):
            call_command("queue_repair_reviews", limit=0)
        call_command("queue_repair_reviews", stdout=output)
        self.assertEqual(RepairCase.objects.count(), 2)
        self.assertIn("정비 기록 2건 추가 가능", output.getvalue())
        self.assertIn("회원 공유 질문 1건 추가 가능", output.getvalue())
        call_command("queue_repair_reviews", stdout=output, apply=True, limit=1)
        self.assertEqual(RepairCase.objects.filter(status="pending").count(), 2)
        for _ in range(2):
            call_command("queue_repair_reviews", stdout=output, apply=True)
        drafts = RepairCase.objects.filter(status="pending")
        self.assertEqual(drafts.count(), 3)
        self.assertFalse(drafts.exclude(question="", outcome="", rights_ref="", allow_ai=False,
                                        allow_training=False, resolved=False).exists())
        self.assertEqual(RepairCase.objects.get(status="withdrawn"), withdrawn)
        self.assertEqual(RepairCase.objects.get(status="approved"), kept)
        for word in ("원문", "고객테스트", "ticket-001", "루프랙"):
            self.assertNotIn(word, output.getvalue())

    def test_completion_is_not_a_solution_and_corrections_require_approval_again(self):
        case = repair_case(status="pending")
        self.assertEqual((case.manufacturer, case.model_name), ("현대", "그랜저"))
        self.assertEqual((case.question, case.outcome, case.rights_ref), ("", "", ""))
        self.assertFalse(case.allow_ai or case.allow_training or case.resolved or case.terms.exists())
        case.work_order.save()
        self.assertEqual(RepairCase.objects.count(), 1)
        approved = repair_case(allow_training=True)
        self.assertTrue(approved.terms.exists())
        source = approved.work_order
        source.internal_note = "별도 메모"
        source.save(update_fields=["internal_note"])
        approved.refresh_from_db()
        self.assertEqual(approved.status, "approved")
        source.work_notes = "재점검 결과 정정"
        source.save()
        approved.refresh_from_db()
        self.assertEqual(approved.status, "pending")
        self.assertFalse(approved.allow_ai or approved.allow_training or approved.resolved)
        self.assertFalse(approved.question or approved.outcome or approved.rights_ref)
        self.assertFalse(RepairCaseTerm.objects.exists())
        source.status = "in_progress"
        source.save()
        self.assertFalse(RepairCase.objects.filter(work_order=source).exists())

    def test_stock_rollback_leaves_no_case(self):
        order = repair_case(status="pending").work_order
        order.status, order.completed_at = "in_progress", None
        order.save()
        part = PartnerPart.objects.create(partner=order.partner, name="테스트 부품", stock_quantity=0)
        PartnerWorkOrderLine.objects.create(work_order=order, kind="part", part=part, description="가상 부품",
                                            quantity=1, unit_price_krw=1000)
        request = RequestFactory().post("/partner-admin/")
        request.user = get_user_model().objects.create_user("operator")
        order.partner.is_active = True
        order.partner.save()
        PartnerStaff.objects.create(user=request.user, partner=order.partner, can_manage_bookings=True, is_active=True)
        request.session = {}
        request._messages = FallbackStorage(request)
        admin = PartnerWorkOrderAdmin(PartnerWorkOrder, partner_admin_site)
        form = SimpleNamespace(instance=order, cleaned_data={}, save_m2m=lambda: None)
        order.status = "completed"
        admin.save_model(request, order, form, True)
        admin.save_related(request, form, [], True)
        order.refresh_from_db()
        self.assertEqual(order.status, "in_progress")
        self.assertFalse(RepairCase.objects.exists())

    def test_deleting_account_removes_shared_question_and_linked_booking_case(self):
        report = repair_case(member_report=True)
        member = report.report.member
        order = repair_case().work_order
        order.booking = PartnerBooking.objects.create(partner=order.partner, customer=member,
                                                       scheduled_at=timezone.now(), service_type="점검")
        order.save()
        self.assertEqual(RepairCase.objects.count(), 2)
        detach_partner_records(member, [])
        self.assertFalse(RepairCase.objects.exists())
        self.assertFalse(RepairCaseTerm.objects.exists())

    def test_summary_privacy_permissions_and_vehicle_validation(self):
        case = repair_case()
        for attrs in (dict(status="pending", question="고객테스트 문의"),
                      dict(outcome="전화 010-1234-0000"), dict(outcome="123가1234 확인"),
                      dict(outcome="https://example.com"), dict(rights_ref="direct:abc"),
                      dict(resolved=False), dict(reviewed_by=None), dict(allow_ai=False),
                      dict(manufacturer="기아", model_name="K5"), dict(model_name="아반떼")):
            case.refresh_from_db()
            for name, value in attrs.items():
                setattr(case, name, value)
            with self.subTest(fields=list(attrs)), self.assertRaises(ValidationError):
                case.save()
        case.refresh_from_db()
        self.assertTrue(case.allow_ai)
        case.status = "withdrawn"
        case.save(update_fields=["status"])
        case.refresh_from_db()
        self.assertFalse(case.terms.exists() or case.allow_ai or case.rights_ref or case.outcome)

    def test_pasting_original_notes_into_summary_does_not_work(self):
        for case in (repair_case(), repair_case(member_report=True)):
            case.question = case.report.question if case.report_id else case.work_order.customer_concern
            with self.assertRaisesMessage(ValidationError, "별도 요약"):
                case.save()

    def test_shared_question_requires_resolved_review_and_does_not_survive_deletion(self):
        case = repair_case(member_report=True)
        report = case.report
        report.done = False
        report.save()
        case.refresh_from_db()
        self.assertEqual(case.status, "pending")
        self.assertFalse(case.terms.exists())
        report.delete()
        self.assertFalse(RepairCase.objects.exists())

    def test_bulk_permission_changes_cannot_grant_consent(self):
        case = repair_case(allow_training=True)
        RepairCase.objects.filter(pk=case.pk).update(allow_training=False, outcome="바뀐 결과")
        self.assertFalse(matching_cases("루프랙 고정 소음", "현대 그랜저"))


@override_settings(MINI_DOCTOR_CASES_ENABLED=True)
class KnowledgeChatTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.member = get_user_model().objects.create_user("owner")
        self.car = Vehicle.objects.create(model_name="현대 그랜저", manufacturer="현대", model_year=2022,
                                          plate_number="15테0001", nickname="차량별칭")
        VehicleOwnership.objects.create(vehicle=self.car, user=self.member)
        self.api = APIClient()
        self.api.force_authenticate(self.member)
        for name in ("core.assistant.enabled", "core.assistant_budget.enabled"):
            toggle = patch(name, return_value=True)
            toggle.start()
            self.addCleanup(toggle.stop)
        stub = patch("core.assistant.complete", return_value=ai_result("검토한 사례 기반 답변"))
        self.remote = stub.start()
        self.addCleanup(stub.stop)

    def ask(self, q="루프랙 고정 소음이 나요", **kwargs):
        data = dict(question=q, consent=True, vehicle_id=self.car.pk, request_id=str(uuid4()))
        data.update(kwargs)
        response = self.api.post(URL, data, format="json")
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_two_sources_one_api_call_no_workshop_details_and_no_history_leak(self):
        shop = repair_case(model_year=2022)
        member = repair_case(member_report=True, outcome="고정 장치 조정 후 소음이 사라졌습니다.")
        reply = self.ask()
        self.assertEqual(reply["kind"], "ai")
        self.assertIn("2건", reply["notice"])
        self.assertFalse(any(s["role"] == "case" for s in reply["sources"]))
        self.assertEqual(reply["remaining_today"], 9)
        self.remote.assert_called_once()
        payload = self.remote.call_args.args[0]
        data = json.loads(payload[-1]["content"])
        self.assertEqual({item["outcome"] for item in data["reviewed_cases"]}, {shop.outcome, member.outcome})
        self.assertEqual(data["vehicle"], "현대 그랜저 2022년형")
        for private in ("원문", "비공개", "정비소", "ticket-001", "차량별칭", "15테0001", "고객테스트"):
            self.assertNotIn(private, str(data))
        self.assertLessEqual(sum(len(m["content"].encode()) for m in payload), 2700)
        for record in (member, shop):
            record.status = "withdrawn"
            record.save()
        again = self.ask(context=reply["context"])
        self.assertNotIn("notice", again)
        again_data = json.loads(self.remote.call_args.args[0][-1]["content"])
        self.assertEqual(again_data["previous"][0][1], "")
        self.assertNotIn("reviewed_cases", again_data)
        self.assertEqual(AssistantCall.objects.count(), 2)

    def test_private_save_solved_and_report_share_only_the_last_question(self):
        first = self.ask()
        self.assertFalse(RepairCase.objects.exists())
        notes = URL.replace("turn", "notes")
        for action in ("save", "solved", "report", "report", "solved"):
            response = self.api.post(notes, dict(action=action, token=first["note_token"]), format="json")
            self.assertEqual(response.status_code, 200)
            if action == "report":
                case = RepairCase.objects.get()
                self.assertEqual(case.report.question, "루프랙 고정 소음이 나요")
                self.assertEqual(case.status, "pending")
                self.assertFalse(case.manufacturer or case.model_name or case.question or case.outcome)
                self.assertFalse(case.allow_ai or case.allow_training)
            else:
                self.assertFalse(RepairCase.objects.exists())
        self.assertFalse(DoctorReview.objects.get().question)

    def test_knowledge_path_skips_quotes_safety_private_lookup_and_refused_ai(self):
        repair_case()
        with patch("core.assistant.matching_cases") as lookup:
            self.assertEqual(self.ask("브레이크가 밀려요")["kind"], "safety")
            self.assertEqual(self.ask("마지막 정비기록")["kind"], "ledger")
            self.ask(guide_only=True)
            self.ask(consent=False)
            self.remote.assert_not_called()
            self.assertEqual(self.ask("타이어 교체 비용 얼마야?")["kind"], "quote")
            lookup.assert_not_called()
            self.remote.assert_called_once()

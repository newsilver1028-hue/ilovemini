import json
import stat
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from django.core.management import CommandError, call_command
from django.test import TestCase

from .models import DoctorCase, DoctorPost, DoctorReview, PartnerWorkOrder
from .repair_fixtures import repair_case


class ExportTrainingTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.target = Path(folder.name) / "training.jsonl"
        self.logs = StringIO()

    def case(self, pk, *, training=True, ai=False, rights="test-ref"):
        post = DoctorPost.objects.create(
            article_id=pk, title="원문 제목", body="원문 개인정보", rights_ref=rights,
        )
        return DoctorCase.objects.create(
            post=post, source_comment_id=pk, vehicle_code="F56",
            question=f"F56 히터 질문 {pk}", outcome=f"확인된 결과 {pk}",
            allow_ai=ai, allow_training=training,
        )

    def export(self):
        call_command("export_mini_doctor_training", str(self.target), stdout=self.logs, stderr=self.logs)

    def rows(self):
        return [json.loads(line) for line in self.target.read_text(encoding="utf-8").splitlines()]

    def test_export_curated_messages_only_with_independent_permission(self):
        self.case(1, training=False, ai=True)
        self.case(2, ai=False)
        self.case(3, rights="")
        self.case(4, ai=True)
        self.case(5, rights="  ")
        self.export()
        self.assertEqual(self.rows(), [
            {"messages": [
                {"role": "user", "content": f"F56 히터 질문 {pk}"},
                {"role": "assistant", "content": f"확인된 결과 {pk}"},
            ]} for pk in (2, 4)
        ])
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o600)
        for text in ("원문", "test-ref", "F56", "결과"):
            self.assertNotIn(text, self.logs.getvalue())

    def test_training_permission_is_independent_for_work_orders_and_member_reports(self):
        repair_case(question="루프랙 고정 소음이 납니다.")
        repair_case(member_report=True, question="고정 후 루프랙에서 소음이 납니다.")
        work = repair_case(allow_training=True, allow_ai=False)
        member = repair_case(
            member_report=True, question="루프랙 고정 시 소음", allow_training=True, allow_ai=False
        )
        self.export()
        self.assertEqual(self.rows(), [
            {"messages": [
                {"role": "user", "content": case.question},
                {"role": "assistant", "content": case.outcome},
            ]} for case in (work, member)
        ])
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o600)
        self.assertEqual(self.logs.getvalue(), "학습용 문답 2건을 로컬 파일에 저장했습니다.\n")

    def test_duplicates_across_sources_keep_distinct_outcomes(self):
        work = repair_case(allow_training=True)
        cafe = self.case(1)
        cafe.question = work.question
        cafe.outcome = work.outcome
        cafe.save()
        repair_case(member_report=True, outcome="루프랙 고정판 조정 후 소음이 멈췄습니다.", allow_training=True)
        self.export()
        messages = [row["messages"] for row in self.rows()]
        self.assertEqual(len(messages), 2)
        self.assertTrue(all(pair[0]["content"] == cafe.question for pair in messages))
        self.assertEqual(len({pair[1]["content"] for pair in messages}), 2)

    def test_withdrawn_and_changed_sources_are_excluded_before_deduplication(self):
        revoked = repair_case(allow_training=True)
        revoked.status = revoked.Status.WITHDRAWN
        revoked.save()
        work = repair_case(allow_training=True)
        work.work_order.work_notes = "원본 정비 결과가 바뀌었습니다."
        work.work_order.save()
        member = repair_case(member_report=True, allow_training=True)
        member.report.question = "회원이 원래 질문을 수정했습니다."
        member.report.save()
        with self.assertRaises(CommandError):
            self.export()
        self.assertEqual(list(self.target.parent.iterdir()), [])

    def test_training_rechecks_originals_even_when_bulk_updates_bypass_signals(self):
        work = repair_case(allow_training=True)
        member = repair_case(member_report=True, allow_training=True)
        PartnerWorkOrder.objects.filter(pk=work.work_order_id).update(work_notes="다른 작업")
        DoctorReview.objects.filter(pk=member.report_id).update(question="변경된 질문")
        with self.assertRaises(CommandError):
            self.export()
        self.assertEqual(list(self.target.parent.iterdir()), [])

    def test_private_data_in_modified_summary_never_reaches_file_or_error(self):
        self.case(1)
        case = self.case(2)
        case.question = "차량 12가3456 문의"
        case.save()
        with self.assertRaises(CommandError) as error:
            self.export()
        self.assertNotIn("12가3456", str(error.exception) + self.logs.getvalue())
        self.assertEqual(list(self.target.parent.iterdir()), [])

    def test_no_eligible_cases_after_withdrawal(self):
        case = self.case(1, ai=True)
        case.allow_training = False
        case.save()
        self.case(2, rights="")
        with self.assertRaises(CommandError):
            self.export()
        self.assertEqual(list(self.target.parent.iterdir()), [])

    def test_no_overwrite(self):
        self.case(1)
        self.target.write_text("existing", encoding="utf-8")
        with self.assertRaises(CommandError):
            self.export()
        self.assertEqual(self.target.read_text(encoding="utf-8"), "existing")

    def test_no_partial_export_on_invalid_case(self):
        self.case(1)
        case = self.case(2)
        case.outcome = " "
        case.save()
        with self.assertRaises(CommandError):
            self.export()
        self.assertEqual(list(self.target.parent.iterdir()), [])

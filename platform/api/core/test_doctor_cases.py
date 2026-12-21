import json
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command, CommandError
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from .assistant import prompt
from .doctor_cases import matching_cases
from .management.commands.import_mini_doctor import load
from .models import DoctorCase, DoctorComment, DoctorPost, DoctorTerm
from .test_assistant import URL, ai_result
from .test_mini_doctor import IMPORT_SETTINGS

QUESTION = "F56 루프랙 고정 소음이 나요"
CASE = dict(question=QUESTION, outcome="고정부 점검 후 조용해졌다는 사례입니다.",
            source_comment_id=2, allow_ai=True, allow_training=True)
ROW = dict(cafe_id=13071593, menu_id=81, article_id=9000000001,
           title="F56 루프랙 문의 원제목", body="본문비공개",
           comments=[dict(id=1, body="확인 전 추측", evidence="opinion"),
                     dict(id=2, body="점검하니 해결된 원댓글", evidence="resolved")],
           approved=True, rights_ref="direct:fixture", case=CASE)


@override_settings(**IMPORT_SETTINGS, MINI_DOCTOR_CASES_ENABLED=True)
class CaseFlowTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "cases.jsonl"
        self.logs = StringIO()
        cache.clear()
        self.addCleanup(cache.clear)
        self.api = APIClient()
        self.api.force_authenticate(get_user_model().objects.create_user(username="case-test"))
        for mock in (patch("core.assistant.enabled", return_value=True),
                     patch("core.assistant.reserve", return_value=(object(), None)),
                     patch("core.assistant.settle")):
            mock.start()
            self.addCleanup(mock.stop)
        complete = patch("core.assistant.complete", return_value=ai_result("검토한 사례 답변"))
        self.addCleanup(complete.stop)
        self.remote = complete.start()

    def ingest(self, *rows):
        self.path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf8")
        call_command("import_mini_doctor", str(self.path), apply=True, stdout=self.logs)

    def ask(self, q=QUESTION, **kw):
        data = dict(request_id=str(uuid4()), question=q, consent=True)
        data.update(kw)
        response = self.api.post(URL, data, format="json")
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_offline_html_to_case_to_chat_then_revocation(self):
        html = dict(ROW, format="html", body="<p>본문비공개 010-1234-5678</p>")
        self.path.write_text(json.dumps(html), encoding="utf8")
        review = self.path.with_name("review.jsonl")
        call_command("prepare_mini_doctor", str(self.path), str(review), stdout=self.logs)
        data = json.loads(review.read_text(encoding="utf8"))
        self.assertNotIn("case", data)
        self.assertNotIn("5678", data["body"])
        with self.assertRaisesRegex(CommandError, "^1행 형식 또는 승인 상태 오류"):
            self.ingest(data)
        data.update(approved=True, rights_ref="direct:fixture", case=CASE)
        data["comments"][1]["evidence"] = "resolved"
        self.ingest(data, data)
        self.assertEqual(DoctorComment.objects.count(), 2)
        reply = self.ask()
        self.remote.assert_called_once()
        messages = self.remote.call_args.args[0]
        content = json.loads(messages[-1]["content"])
        self.assertEqual(content["reviewed_cases"], [
            {"symptom": QUESTION, "outcome": CASE["outcome"]},
        ])
        for secret in ("본문비공개", "원제목", "확인 전 추측", "원댓글", "direct:", "9000000001"):
            self.assertNotIn(secret, str(messages))
        self.assertEqual(reply["sources"][0]["url"], "https://m.cafe.naver.com/minilover/9000000001")
        self.assertEqual(reply["sources"][0]["role"], "case")
        self.ingest(dict(ROW, approved=False))
        for model in (DoctorPost, DoctorComment, DoctorTerm, DoctorCase):
            self.assertFalse(model.objects.exists())
        reply2 = self.ask(context=reply["context"])
        self.assertNotIn("reviewed_cases", str(self.remote.call_args))
        self.assertNotIn("검토한 사례 답변", str(self.remote.call_args))
        self.assertFalse(any(s["role"] == "case" for s in reply2["sources"]))
        with self.assertRaises(CommandError):
            call_command("export_mini_doctor_training", str(self.path.with_name("train.jsonl")))

    def test_symptom_article_allows_reviewed_evidence_and_respects_revocation(self):
        question = "F56 트렁크 누수"
        case = dict(CASE, question=question, outcome="검토한 누수 해결 요약")
        row = dict(ROW, title=question, case=case)
        self.ingest(row)
        actual = self.ask(question)
        self.assertEqual(actual["kind"], "ai")
        self.assertEqual(actual["sources"][0]["role"], "case")
        content = json.loads(self.remote.call_args.args[0][-1]["content"])
        self.assertEqual(content["reviewed_cases"], [
            {"symptom": question, "outcome": case["outcome"]},
        ])
        self.ingest(dict(row, approved=False))
        again = self.ask(question, context=actual["context"])
        self.assertEqual(again["kind"], "ai")
        self.assertFalse(any(s.get("role") == "case" for s in again["sources"]))
        self.assertNotIn("reviewed_cases", str(self.remote.call_args))
        self.assertNotIn("검토한 사례 답변", str(self.remote.call_args))
        self.assertEqual(self.remote.call_count, 2)

    def test_invalid_cases_roll_back_batch_and_do_not_log_raw_text(self):
        for changes in ({"allow_ai": "yes"}, {"source_comment_id": 1}, {"source_comment_id": 3},
                        {"source_comment_id": None}, {"question": "R56 루프랙 고정"},
                        {"outcome": "연락처 010-1234-5678"}, {"outcome": "브레이크가 밀려요"}):
            with self.subTest(field=next(iter(changes))):
                with self.assertRaisesRegex(CommandError, "^2행 형식 또는 승인 상태 오류") as err:
                    self.ingest(ROW, dict(ROW, case=dict(CASE, **changes)))
                self.assertNotIn("5678", str(err.exception))
                for model in (DoctorPost, DoctorComment, DoctorTerm, DoctorCase):
                    self.assertFalse(model.objects.exists())

    def test_server_requires_authorized_source_and_rejects_test_rows(self):
        for changes in ({"rights_ref": ""}, {"rights_ref": "search:123"}, {"synthetic": True}):
            with self.assertRaises(ValueError):
                load(dict(ROW, **changes), server=True)
        self.assertFalse(DoctorPost.objects.exists())

    def test_same_code_and_symptom_required_and_permissions_reset(self):
        self.ingest(ROW)
        self.assertEqual(len(matching_cases("루프랙 고정 소음", "F56")), 1)
        for q, car in (("루프랙 고정 소음", "R56"), (QUESTION, "R56"),
                       ("F56 사이드미러 고정 소음", ""), ("F56", ""), ("루프랙 고정 소음", "")):
            self.assertEqual(matching_cases(q, car), [])
        self.ingest(dict(ROW, case=dict(CASE, allow_ai=False)))
        self.assertTrue(DoctorCase.objects.get().allow_training)
        self.assertEqual(matching_cases(QUESTION, ""), [])
        self.ingest({k: v for k, v in ROW.items() if k != "case"})
        self.assertFalse(DoctorCase.objects.exists())
        self.assertTrue(DoctorPost.objects.exists())

    def test_no_retrieval_for_safety_refused_or_guide_only(self):
        self.ingest(ROW)
        with patch("core.assistant.matching_cases") as lookup:
            self.assertEqual(self.ask("브레이크가 밀려요")["kind"], "safety")
            self.ask(consent=False)
            self.ask(guide_only=True)
            lookup.assert_not_called()
            self.remote.assert_not_called()
        with override_settings(MINI_DOCTOR_CASES_ENABLED=False):
            self.ask()
            self.assertNotIn("reviewed_cases", str(self.remote.call_args))

    def test_context_budget_and_no_unseen_links(self):
        self.ingest(ROW)
        history = [["앞" * 180, "뒤" * 230]]
        base = prompt("", history, None)
        size = sum(len(m["content"].encode()) for m in base["messages"])
        question = "가" * ((2700 - size) // 3)
        payload = prompt(question, history, None, cases=matching_cases(QUESTION, ""))
        self.assertLessEqual(sum(len(m["content"].encode()) for m in payload["messages"]), 2700)
        fields = json.loads(payload["messages"][-1]["content"])
        self.assertEqual(fields["previous"], history)
        self.assertNotIn("reviewed_cases", fields)
        self.assertEqual(payload["case_links"], [])

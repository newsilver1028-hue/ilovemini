import json
import tempfile

from django.core.management import call_command, CommandError
from django.db import connection
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from .mini_doctor import answer
from .models import DoctorPost, DoctorComment, DoctorTerm

# Enable only the permission for the current Django test database.
IMPORT_SETTINGS = {
    "ALLOW_DOCTOR_TEST_IMPORT": connection.vendor == "sqlite",
    "MINI_DOCTOR_REVIEWED_IMPORT": connection.vendor == "postgresql",
}

ROW = dict(cafe_id=13071593, menu_id=81, article_id=123, approved=True, rights_ref="direct:fixture",
           title="F56 블루투스 페어링", body="기기 등록이 안 돼요. 010-1234-5678",
           comments=[dict(id=1, body="다른 휴대폰도 확인해 보세요.", evidence="opinion"),
                     dict(id=2, body="등록 목록을 비우고 다시 연결하니 해결됐어요.", evidence="resolved"),
                     dict(id=3, body="광고")])


@override_settings(**IMPORT_SETTINGS)
class DoctorTests(TestCase):
    def ingest(self, *rows, apply=True):
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row)+"\n")
            f.flush()
            call_command("import_mini_doctor", f.name, apply=apply)

    def ask(self, question="F56 블루투스가 안 돼요"):
        return answer(question)

    def test_complete(self):
        self.ingest(ROW, ROW)
        self.assertEqual(DoctorComment.objects.count(),3)
        post = DoctorPost.objects.get()
        self.assertEqual(post.rights_ref, ROW["rights_ref"])
        self.assertNotIn("5678", post.body)
        reply=self.ask()
        self.assertEqual(reply["kind"],"resolved")
        self.assertIn("등록 목록",reply["answer"])
        self.assertEqual(reply["sources"][0]["comment_id"],"2")
        self.assertNotIn("휴대폰", reply["answer"])
        self.assertEqual(self.ask("R56 블루투스")["kind"],"insufficient")
        self.assertEqual(self.ask("F56 히터")["kind"],"insufficient")

    def test_changes(self):
        self.ingest(ROW)
        self.ingest(dict(ROW,comments=ROW["comments"][:1]))
        self.assertEqual(self.ask()["kind"],"opinion")
        self.ingest(dict(ROW,comments=[],body="후기입니다. 재등록으로 해결", resolution="재등록으로 해결"))
        self.assertIn("재등록", self.ask()["answer"])
        self.ingest(dict(ROW,deleted=True))
        self.assertEqual(self.ask()["sources"],[])
        self.assertFalse(DoctorTerm.objects.exists())

    def test_reject(self):
        self.ingest(ROW, apply=False)
        self.assertFalse(DoctorPost.objects.exists())
        for changed in (dict(menu_id=2), dict(approved=None), dict(comments=ROW["comments"] * 2)):
            with self.subTest(field=next(iter(changed))):
                with self.assertRaisesRegex(CommandError, "^2행 형식 또는 승인 상태 오류"):
                    self.ingest(ROW, dict(ROW, **changed))
                for model in (DoctorPost, DoctorComment, DoctorTerm):
                    self.assertFalse(model.objects.exists())
        self.assertEqual(APIClient().post("/api/mini-doctor/answer/", {"question":"블루투스"}).status_code, 410)

    @override_settings(ALLOW_DOCTOR_TEST_IMPORT=False, MINI_DOCTOR_REVIEWED_IMPORT=False)
    def test_import_disabled(self):
        with self.assertRaisesRegex(CommandError, "반입이 비활성화"):
            self.ingest(ROW)
        self.assertFalse(DoctorPost.objects.exists())

    @override_settings(
        ALLOW_DOCTOR_TEST_IMPORT=connection.vendor == "postgresql",
        MINI_DOCTOR_REVIEWED_IMPORT=connection.vendor == "sqlite",
    )
    def test_other_backend_permission_cannot_enable_import(self):
        with self.assertRaisesRegex(CommandError, "반입이 비활성화"):
            self.ingest(ROW)
        self.assertFalse(DoctorPost.objects.exists())

    @override_settings(DEBUG=True)
    def test_local_examples_stay_local_even_in_debug(self):
        without_ref = {k: v for k, v in ROW.items() if k != "rights_ref"}
        for row in (without_ref, dict(ROW, article_id=124, synthetic=True)):
            post = DoctorPost.objects.filter(pk=row["article_id"])
            for apply in (False, True):
                with self.subTest(synthetic=row.get("synthetic", False), apply=apply):
                    if connection.vendor == "sqlite":
                        self.ingest(row, apply=apply)
                        self.assertEqual(post.exists(), apply)
                    else:
                        with self.assertRaisesRegex(CommandError, "^1행 형식 또는 승인 상태 오류"):
                            self.ingest(row, apply=apply)
                        self.assertFalse(post.exists())

    def test_dry_run_and_invalid_batch_preserve_existing_answer(self):
        self.ingest(ROW)
        before = self.ask()
        self.assertEqual(before["kind"], "resolved")
        revoked = dict(ROW, approved=False)
        self.ingest(revoked, apply=False)
        self.assertEqual(self.ask(), before)
        with self.assertRaisesRegex(CommandError, "^2행 형식 또는 승인 상태 오류"):
            self.ingest(revoked, dict(ROW, rights_ref="search:123"))
        self.assertEqual(self.ask(), before)

    def test_guest_ignores_index(self):
        self.ingest(ROW)
        reply = APIClient().post("/api/v2/mini-assistant/guide/", {"question":"F56 블루투스가 안 돼요"}, format="json")
        self.assertEqual(reply.status_code, 200)
        self.assertNotIn("등록 목록", str(reply.json()))

    def test_legacy_never_bills(self):
        from unittest.mock import patch
        self.ingest(ROW)
        with patch.dict("os.environ", MINI_DOCTOR_OPENAI_KEY="fake", MINI_DOCTOR_MODEL="test"), patch("urllib.request.urlopen") as api:
            self.assertEqual(self.ask()["kind"],"resolved")
            api.assert_not_called()

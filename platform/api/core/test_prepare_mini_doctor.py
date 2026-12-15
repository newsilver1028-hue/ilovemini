import json
import stat
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase


ROW = {
    "cafe_id": 13071593, "menu_id": 81, "article_id": 72,
    "title": "F56 히터", "body": "온풍 3 < 5분\r\n\x00 010-12\u200b34-5678",
    "comments": [{"id": 1, "body": "후기 123가4567", "evidence": "resolved", "author": "비공개"}],
    "approved": True, "resolution": "기존 판정", "author": "비공개", "synthetic": True,
}


class PrepareDoctorTests(SimpleTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.source = Path(folder.name) / "input.jsonl"
        self.target = Path(folder.name) / "review.jsonl"
        self.logs = StringIO()

    def run_command(self, *rows):
        data = "\n\n".join(json.dumps(row, ensure_ascii=False) for row in rows)
        self.source.write_text(data, encoding="utf-8-sig")
        call_command("prepare_mini_doctor", str(self.source), str(self.target),
                     stdout=self.logs, stderr=self.logs)

    def test_plain_and_html_review_only(self):
        self.run_command(ROW, {
            "cafe_id": 13071593, "menu_id": 81, "article_id": 73, "format": "html",
            "title": "<b>F57</b> &amp; 히터",
            "body": "<p>온풍&nbsp;불량<br>반복</p><!--비공개--><style>비공개</style>"
                    "<div><img src='https://secret.test/i'>점검<script>비공개</script></div>",
            "comments": [{"id": 2, "body": "<em>확인</em> a&#64;example.test", "evidence": "opinion"}],
        })
        plain, html = map(json.loads, self.target.read_text(encoding="utf-8").splitlines())
        self.assertEqual(plain, {
            "cafe_id": 13071593, "menu_id": 81, "article_id": 72,
            "title": "F56 히터", "body": "온풍 3 < 5분\n[삭제]", "synthetic": True,
            "comments": [{"id": 1, "body": "후기 [삭제]", "evidence": "ignore"}],
            "approved": None, "resolution": "",
        })
        self.assertEqual(html, {
            "cafe_id": 13071593, "menu_id": 81, "article_id": 73,
            "title": "F57 & 히터", "body": "온풍 불량\n반복\n점검",
            "comments": [{"id": 2, "body": "확인 [삭제]", "evidence": "ignore"}],
            "approved": None, "resolution": "",
        })
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o600)
        self.assertNotIn("히터", self.logs.getvalue())

    def test_bad_record_discards_entire_draft(self):
        for patch in (
            {"cafe_id": 1}, {"menu_id": 2}, {"menu_id": 81.0}, {"article_id": True},
            {"synthetic": "false"}, {"approved": False}, {"deleted": True}, {"format": "xml"},
            {"title": "가"*241}, {"body": []}, {"comments": {}}, {"comments": ROW["comments"] * 2},
            {"comments": [{"id": -1, "body": "확인"}]}, {"format": "html", "body": "<script>x</script>"},
        ):
            with self.subTest(keys=list(patch)), self.assertRaisesRegex(CommandError, "^3행") as error:
                self.run_command(ROW, dict(ROW, **patch))
            self.assertNotIn("히터", str(error.exception) + self.logs.getvalue())
            self.assertEqual(list(self.source.parent.iterdir()), [self.source])

    def test_invalid_input_never_published_or_logged(self):
        for raw in (b"  \n", b"secret\xff", b'{"body": "secret"'):
            self.source.write_bytes(raw)
            with self.assertRaises(CommandError) as error:
                call_command("prepare_mini_doctor", str(self.source), str(self.target),
                             stdout=self.logs, stderr=self.logs)
            self.assertNotIn("secret", str(error.exception) + self.logs.getvalue())
            self.assertFalse(self.target.exists())

    def test_no_overwrite_including_source(self):
        self.target.write_text("existing", encoding="utf-8")
        with self.assertRaises(CommandError):
            self.run_command(ROW)
        self.assertEqual(self.target.read_text(encoding="utf-8"), "existing")
        before = self.source.read_bytes()
        with self.assertRaises(CommandError):
            call_command("prepare_mini_doctor", str(self.source), str(self.source))
        self.assertEqual(self.source.read_bytes(), before)

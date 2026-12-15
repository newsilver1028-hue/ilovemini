import json
import re

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core.doctor_cases import reviewed_case
from core.mini_doctor import PRIVATE, index_post
from core.models import DoctorCase, DoctorPost, DoctorComment


def number(n):
    if type(n) is not int or not 0 < n < 2**63:
        raise ValueError
    return n


def clean(s, limit=750):
    if not isinstance(s, str) or not 0 < len(s.strip()) <= limit:
        raise ValueError
    return PRIVATE.sub("[삭제]", s.strip())


def load(row, *, server=False):
    if type(row.get("synthetic", False)) is not bool or type(row.get("deleted", False)) is not bool:
        raise ValueError
    if row.get("synthetic") and (server or not settings.DEBUG):
        raise ValueError
    if number(row["cafe_id"]) != 13071593 or number(row["menu_id"]) != 81:
        raise ValueError
    pk = number(row["article_id"])
    if row.get("deleted") is True or row.get("approved") is False:
        DoctorPost.objects.filter(pk=pk).delete()
        return
    if row.get("approved") is not True or not isinstance(row["comments"], list):
        raise ValueError
    # Opaque reference to the permission record kept outside the app.
    ref = row.get("rights_ref", "")
    if not isinstance(ref, str) or (
        (server or ref or "case" in row)
        and not re.fullmatch(r"(direct|partner):[A-Za-z0-9_-]{1,48}", ref)
    ):
        raise ValueError
    title = clean(row["title"], 240)
    body = clean(row["body"], 30000)
    resolution = clean(row["resolution"]) if row.get("resolution") else ""
    if resolution and resolution not in body:
        raise ValueError
    comments = {}
    for item in row["comments"]:
        cid = number(item["id"])
        label = item.get("evidence", "ignore")
        if cid in comments or label not in ("resolved", "opinion", "ignore") or item.get("deleted", False) is not False:
            raise ValueError
        comments[cid] = DoctorComment(post_id=pk, comment_id=cid, evidence=label,
                                      body=clean(item["body"], 5000 if label == "ignore" else 750))
    case = reviewed_case(row.get("case"), resolution, comments, title + " " + body)
    post, _ = DoctorPost.objects.update_or_create(article_id=pk, defaults={
        "title": title, "body": body, "resolution": resolution, "rights_ref": ref})
    post.comments.all().delete()
    DoctorComment.objects.bulk_create(list(comments.values()))
    # A replacement snapshot must not inherit the previous AI permissions.
    DoctorCase.objects.filter(post=post).delete()
    if case:
        DoctorCase.objects.create(post=post, **case)
    index_post(post, case["question"] if case else "")


class Command(BaseCommand):
    help = "Import reviewed Mini Doctor JSONL snapshots, dry run unless --apply."

    def add_arguments(self, parser):
        parser.add_argument("path")
        parser.add_argument("--apply", action="store_true")

    @transaction.atomic
    def handle(self, path, apply, **kwargs):
        engine = settings.DATABASES["default"]["ENGINE"]
        server = engine == "django.db.backends.postgresql"
        allowed = (server and settings.MINI_DOCTOR_REVIEWED_IMPORT) or (
            engine == "django.db.backends.sqlite3" and settings.ALLOW_DOCTOR_TEST_IMPORT
        )
        if apply and not allowed:
            raise CommandError("이 환경에서는 미니박사 자료 반입이 비활성화되어 있습니다.")
        count = 0
        with open(path, encoding="utf-8-sig") as source:
            for i, line in enumerate(source, 1):
                if not line.strip():
                    continue
                try:
                    load(json.loads(line), server=server)
                except (ValueError, KeyError, TypeError, AttributeError):
                    raise CommandError(f"{i}행 형식 또는 승인 상태 오류. 전체 반입을 취소했습니다.") from None
                count += 1
        if not apply:
            transaction.set_rollback(True)
        self.stdout.write(f"{count}건 " + ("반영" if apply else "검증만 완료"))

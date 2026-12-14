import json

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core.mini_doctor import PRIVATE, index_post
from core.models import DoctorPost, DoctorComment


def number(n):
    if type(n) is not int or not 0 < n < 2**63:
        raise ValueError
    return n


def clean(s, limit=750):
    if not isinstance(s, str) or not 0 < len(s.strip()) <= limit:
        raise ValueError
    return PRIVATE.sub("[삭제]", s.strip())


def load(row):
    if row.get("synthetic") and not (settings.DEBUG and settings.DATABASES["default"]["ENGINE"].endswith("sqlite3")):
        raise ValueError
    if row["cafe_id"] != 13071593 or row["menu_id"] != 81:
        raise ValueError
    pk = number(row["article_id"])
    if row.get("deleted") is True or row.get("approved") is False:
        DoctorPost.objects.filter(pk=pk).delete()
        return
    if row.get("approved") is not True or not isinstance(row["comments"], list):
        raise ValueError
    body = clean(row["body"], 30000)
    resolution = clean(row["resolution"]) if row.get("resolution") else ""
    if resolution and resolution not in body:
        raise ValueError
    post, _ = DoctorPost.objects.update_or_create(article_id=pk, defaults={
        "title": clean(row["title"], 240), "body": body, "resolution": resolution})
    post.comments.all().delete()
    seen = set()
    for item in row["comments"]:
        cid = number(item["id"])
        label = item.get("evidence", "ignore")
        if cid in seen or label not in ("resolved", "opinion", "ignore"):
            raise ValueError
        seen.add(cid)
        DoctorComment.objects.create(post=post, comment_id=cid, evidence=label,
                                     body=clean(item["body"], 5000 if label == "ignore" else 750))
    index_post(post)


class Command(BaseCommand):
    help = "Import reviewed Mini Doctor JSONL snapshots, dry run unless --apply."

    def add_arguments(self, parser):
        parser.add_argument("path")
        parser.add_argument("--apply", action="store_true")

    @transaction.atomic
    def handle(self, path, apply, **kwargs):
        if apply and (not getattr(settings, "ALLOW_DOCTOR_TEST_IMPORT", False)
                      or settings.DATABASES["default"]["ENGINE"] != "django.db.backends.sqlite3"):
            raise CommandError("테스트용 SQLite에서만 반입할 수 있습니다.")
        count = 0
        with open(path, encoding="utf-8-sig") as source:
            for i, line in enumerate(source, 1):
                if not line.strip():
                    continue
                try:
                    load(json.loads(line))
                except (ValueError, KeyError, TypeError, AttributeError):
                    raise CommandError(f"{i}행 형식 또는 승인 상태 오류. 전체 반입을 취소했습니다.") from None
                count += 1
        if not apply:
            transaction.set_rollback(True)
        self.stdout.write(f"{count}건 " + ("반영" if apply else "검증만 완료"))

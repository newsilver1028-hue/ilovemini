"""Prepare a private, unapproved review file from an authorized offline export."""
import json
import unicodedata
from html.parser import HTMLParser
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from core.mini_doctor import PRIVATE
from .._private_jsonl import private_output
from .import_mini_doctor import number


class ArticleText(HTMLParser):
    blocks = set("p div br li tr td th h1 h2 h3 h4 h5 h6 blockquote pre section article hr".split())

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = None

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden = tag
        elif tag in self.blocks:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == self.hidden:
            self.hidden = None
        elif tag in self.blocks:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def clean_text(value, limit, html):
    if not isinstance(value, str):
        raise ValueError
    if html:
        parser = ArticleText()
        parser.feed(value)
        parser.close()
        value = "".join(parser.parts)
    value = "".join(c for c in value if c in "\n\r\t" or unicodedata.category(c) not in ("Cc", "Cf"))
    lines = (" ".join(line.split()) for line in value.splitlines())
    result = PRIVATE.sub("[삭제]", "\n".join(filter(None, lines)))
    if not 0 < len(result) <= limit:
        raise ValueError
    return result


def prepare(row):
    if not isinstance(row, dict) or number(row["cafe_id"]) != 13071593 or number(row["menu_id"]) != 81:
        raise ValueError
    fmt = row.get("format", "text")
    if fmt not in ("text", "html") or not isinstance(row["comments"], list):
        raise ValueError
    # Revocations and tombstones belong to the separate deletion workflow.
    if row.get("deleted", False) is not False or row.get("approved") is False:
        raise ValueError
    if type(row.get("synthetic", False)) is not bool:
        raise ValueError
    html = fmt == "html"
    result = {
        "cafe_id": 13071593, "menu_id": 81, "article_id": number(row["article_id"]),
        "title": clean_text(row["title"], 240, html),
        "body": clean_text(row["body"], 30000, html),
        "approved": None, "resolution": "", "comments": [],
    }
    if row.get("synthetic"):
        result["synthetic"] = True
    seen = set()
    for item in row["comments"]:
        if not isinstance(item, dict):
            raise ValueError
        cid = number(item["id"])
        if cid in seen or item.get("deleted", False) is not False:
            raise ValueError
        seen.add(cid)
        result["comments"].append({
            "id": cid, "body": clean_text(item["body"], 5000, html), "evidence": "ignore",
        })
    return result


class Command(BaseCommand):
    help = "사용 권한이 있는 미니박사 JSONL을 검토용 파일로 변환합니다. DB에 저장하지 않습니다."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("source", metavar="INPUT", type=Path)
        parser.add_argument("target", metavar="OUTPUT", type=Path)

    def handle(self, source, target, **options):
        count = 0
        with private_output(target) as draft, source.open("rb") as rows:
            for i, raw in enumerate(rows, 1):
                try:
                    line = raw.decode("utf-8-sig" if i == 1 else "utf-8")
                    if not line.strip():
                        continue
                    result = prepare(json.loads(line))
                    draft.write(json.dumps(result, ensure_ascii=False) + "\n")
                except (ValueError, KeyError, TypeError, RecursionError, AssertionError):
                    raise CommandError(f"{i}행 자료 형식 또는 대상 게시판 오류입니다.") from None
                count += 1
            if not count:
                raise CommandError("검토할 게시글이 없습니다.")
        self.stdout.write(f"{count}건 검토용 파일 생성 완료. 개인정보와 이용 권한을 직접 확인해 주세요.")

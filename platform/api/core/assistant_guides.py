"""Public help topics. Match curated documents locally before requesting paid text."""

import json
import re
from pathlib import Path

CATALOG = json.loads(
    Path(__file__).with_name("assistant_guides.json").read_text(encoding="utf8")
)


def guide(question, merged, vehicle):
    query = re.sub(r"\s+", "", question.lower())
    previous = re.sub(r"\s+", "", merged.lower())
    codes = set(
        re.findall(r"[frju]\d\d", query) or re.findall(r"[frju]\d\d", vehicle.lower())
    )
    for text in dict.fromkeys([query, previous]):
        for topic in CATALOG:
            if not any(word in text for word in topic["terms"]):
                continue
            if text in topic["terms"] and topic.get("choices"):
                return dict(
                    kind="clarify",
                    answer=topic["ask"],
                    choices=topic["choices"],
                    sources=[],
                )
            for item in topic["items"]:
                if not any(term in text for term in item["terms"]):
                    continue
                if (
                    codes
                    and topic.get("codes")
                    and not codes.intersection(topic["codes"])
                ):
                    continue
                return dict(
                    kind="guide",
                    answer=item["body"],
                    sources=[dict(title=topic["source"], url=topic["url"])],
                )
    return None

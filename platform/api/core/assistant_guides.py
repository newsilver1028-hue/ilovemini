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


def roof_help(text):
    """Do not infer a specific generation from the convertible badge."""
    if not re.search(
        "컨버터블|컨버터벌|컨버터블탑|컨버터블톱|소프트[탑톱]|오픈[탑톱]|f57|r57|f67",
        text,
    ):
        return
    if re.search(
        "트렁크|창문|도어|문짝|주유구|보닛|글로브박스", text
    ) and not re.search("지붕|루프|소프트|탑이|톱이", text):
        return
    if not re.search(
        "열리다|열다|안열|안닫|멈|걸렸|열리지|작동중|닫히다|중간|반쯤|앞부분만|접히다",
        text,
    ):
        return
    body = "지붕이 접히다 중간에 걸렸다면 잠기지 않은 상태일 수 있어요. 운행하지 말고 손으로 밀거나 당기지 마세요. 주변을 비우고 긴급출동이나 MINI 서비스센터에 도움을 요청하세요."
    if "전체가접히다" in text or "반쯤" in text:
        body += "\n\n계기판 경고 문구와 멈춘 위치를 기록해 두세요. F57 설명서에는 전압 부족이나 구동부 과열도 작동 제한 조건으로 나옵니다. 실제 원인은 점검이 필요합니다."
        choices = []
    elif "앞부분만" in text:
        body += "\n\n2022년형 F57은 앞부분이 선루프처럼 먼저 열리고 전체 지붕은 별도 단계에서 열립니다. 트렁크가 닫혀 있고 적재함 칸막이가 아래쪽에 고정돼 있어야 합니다. 경고가 뜨거나 걸림이 있으면 조작을 중단하세요."
        choices = []
    else:
        body += "\n\n2022년형 F57은 앞부분만 먼저 열리는 단계가 있어요. 어느 위치에서 멈췄나요?"
        choices = ["앞부분만 열렸어요", "지붕 전체가 접히다 멈췄어요"]
    return dict(
        kind="guide",
        answer=body,
        choices=choices,
        sources=[
            dict(
                title="MINI 컨버터블 F57 설명서 79~81쪽",
                url="https://www.miniusa.com/content/dam/mini/PDF/archiveownermanuals/MY22/MINI_Owners_Manual_F57_SOP_3-2022.pdf#page=79",
            )
        ],
    )

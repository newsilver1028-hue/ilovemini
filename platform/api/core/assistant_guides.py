"""Free help topics and the subset that must take precedence over AI."""

import json
import re
from pathlib import Path

CATALOG = json.loads(
    Path(__file__).with_name("assistant_guides.json").read_text(encoding="utf8")
)


def guide(question, merged, vehicle, *, mini=True):
    # Public clients always use the same free text, never an external provider.
    direct, fallback = member_guidance(question, merged, vehicle, mini=mini)
    return direct or fallback


def member_guidance(question, merged, vehicle, *, mini=True):
    """Return (immediate reply, free fallback) for this turn."""
    query = re.sub(r"\s+", "", question.lower())
    previous = re.sub(r"\s+", "", merged.lower())
    codes, gens, years = identity(merged, vehicle)
    if re.fullmatch(
        r"(찬바람만나와요|한쪽만따뜻해요|바람이약해요|찬바람만나옴|찬바람만나와|한쪽만따뜻|바람이약함)[.!?]*",
        query,
    ):
        query = "히터" + query
    for text in dict.fromkeys([query, previous]):
        for topic in CATALOG:
            if not any(word in text for word in topic["terms"]):
                continue
            heat = "히터" in topic["terms"]
            if heat and re.search("열선시트|시트히터|히터시트|유리열선", text):
                continue
            if text in topic["terms"] and topic.get("choices"):
                return dict(
                    kind="clarify",
                    answer=topic["ask"],
                    choices=topic["choices"],
                    sources=[],
                ), None
            for item in topic["items"]:
                if not any(term in text for term in item["terms"]):
                    continue
                basic = dict(kind="guide", answer=item["body"], sources=[])
                if heat:
                    return None, basic
                if "타이어" in topic["terms"] and ("펑크" in item["terms"] or "경고" in item["terms"]):
                    return basic, None
                if not mini:
                    if "사이드미러" in topic["terms"]:
                        return clarify(
                            "사이드미러 기능은 연식과 옵션에 따라 달라요. 차량 설명서의 외부 미러 항목에서 지원 여부를 확인해 주세요."
                        ), None
                    if "엔진오일" in topic["terms"]:
                        if "첫차" in text or "중고차구매" in text:
                            body = "중고차는 연식과 주행거리, 정비 증빙을 함께 확인하세요. 마지막 정비 시점과 교환 항목도 물어보세요."
                        else:
                            body = "차량 설명서의 점검 주기와 마지막 교환 날짜·주행거리를 비교해 주세요. 차종과 엔진에 따라 교환 기준이 달라요."
                        return None, dict(kind="guide", answer=body, sources=[])
                    if topic.get("codes"):
                        continue
                if topic.get("codes") and (
                    (codes and (len(codes) != 1 or not codes.issubset(topic["codes"])))
                    or (gens and gens != {"3"})
                ):
                    mismatch = clarify(
                        "해당 차량에 맞는 자료를 확인하지 못했어요. 차량 코드와 연식을 확인해 주세요."
                    )
                    # A single known model outside a symptom article's scope can
                    # still receive general advice, without the other model's facts.
                    if "트렁크" in topic["terms"] and max(len(codes), len(gens), len(years)) <= 1:
                        return None, mismatch
                    return mismatch, None
                if "사이드미러" in topic["terms"]:
                    if (
                        not codes
                        or (years and years != {2022})
                        or re.search(
                            "컨버터블|컨트리맨|클럽맨|쿠퍼se|전기차|countryman|clubman|convertible|cooperse",
                            previous + compact(vehicle),
                        )
                    ):
                        return clarify(
                            "사이드미러 기능은 차량 사양에 따라 달라요. 조수석 미러의 후진 연동 등 정확한 사용법을 확인하려면 차량 코드와 연식을 알려 주세요. 해당 연식의 차량 설명서를 우선해 주세요."
                        ), None
                if "dpf" in topic["terms"] or not topic.get("url"):
                    return None, basic
                basic["sources"] = [dict(title=topic["source"], url=topic["url"])]
                if "사이드미러" in topic["terms"]:
                    return basic, None  # Verified model-specific controls.
                return None, basic
            if heat and re.fullmatch(
                r".*(히터|히타|난방|온풍)(이|가|은|는|문제|문의|고장|질문)?[.!?]*", text
            ):
                return clarify(topic["ask"], topic["choices"]), None
    return None, None


ROOFS = {
    "r52": (
        2006,
        "MY02-07/2006_Owners_Manual_All_Models.pdf#page=35",
        "정차 상태에서 적재 보조 장치가 잠겨 있고 트렁크 덮개가 아래 위치에 있어야 합니다.",
    ),
    "r57": (
        2012,
        "MY12/01402914786_r575859_basis_0712_ue__2012.pdf#page=35",
        "트렁크가 닫혀 있고 롤러 덮개가 맨 아래에 있어야 해요. 짐이 덮개를 밀어 올리면 열리지 않을 수 있습니다.",
    ),
    "f57": (
        2022,
        "MY22/MINI_Owners_Manual_F57_SOP_3-2022.pdf#page=79",
        "트렁크가 닫혀 있고 적재함 칸막이가 아래쪽에 고정돼 있어야 해요. 전압 부족이나 구동부 과열도 작동을 제한할 수 있습니다.",
    ),
    "f67": (
        2025,
        "2025/MY25_MINI_F67.pdf#page=89",
        "트렁크가 닫혀 있고 적재함 칸막이가 아래쪽에 고정돼 있어야 합니다. 칸막이 위에 물건이 없어야 하며 창문의 자동 개폐도 작동해야 해요.",
    ),
}
CODES = re.compile(r"(?<![a-z0-9])([frju])[- ]?(\d{2})(?!\d)", re.I)
ROOF_TERMS = r"컨버터블|컨버터벌|컨버|소프트[탑톱]|오픈[탑톱]|지붕|[rf]57|r52|f67"
HEAT_TERMS = r"히터|히타|난방|온풍"
HEAT_FOLLOW = r"찬바람|냉풍|한쪽|좌우|운전석만|조수석만|따뜻|바람|풍량|차갑"


def compact(text):
    return re.sub(r"\s+", "", text.lower())


def vehicle_info(text):
    codes = {a.lower() + b for a, b in CODES.findall(text)}
    rest = CODES.sub(" ", text)
    generations = set(re.findall(r"(?<!\d)([1-4])\s*세대", rest))
    years = set(re.findall(r"(?<!\d)((?:19|20)\d{2}|\d{2}(?=\s*[년식]))(?!\d)", rest))
    return codes, generations, {int(y) if len(y) == 4 else 2000 + int(y) for y in years}


def identity(question, vehicle):
    codes, gens, years = vehicle_info(question)
    other, more, dates = vehicle_info(vehicle)
    return codes | other, gens | more, years | dates


def followup(q, history):
    if not history or len(q) > 60:
        return q
    t = compact(q)
    prev = history[-1][0]
    old = compact(prev)
    if re.search("타이어|타이야|공기압|tpms", old) and re.fullmatch(
        r"(공기압|경고등|교체|교환|규격|사이즈|마모|펑크|수명|몇psi)(시기|주기|언제|는|요|인가요|가떠요|얼마|얼마야)*[?.!]*", t
    ):
        return "타이어 " + q
    if re.search(HEAT_TERMS, t) or re.search(
        "사이드미러|백미러|와이퍼|트렁크|dpf|엔진오일|에어컨|타이어", t
    ):
        return q
    if re.search("미러|밀러", old) and re.fullmatch(
        r"(?:[frju]\d\d|[0-9]{2,4}년식?|[1-4]세대|입니다|이에요|예요|[,./])+", t
    ):
        return prev + " " + q
    if re.search(HEAT_TERMS, old) and re.search(HEAT_FOLLOW, t):
        return "히터 " + q
    if (
        re.search(ROOF_TERMS, old)
        and not re.search("히터|미러|와이퍼", old)
        and re.search(
            "앞부분|전체가|반쯤|멈췄|접히다|^([rf]57|r52|f67|[1-4]세대|[0-9]{2,4}년)(입니다|이에요|예요|식)?$",
            t,
        )
    ):
        return prev + " " + q
    if re.search("후진|접이|접히|각도|열선|소음|닦임", t) and re.search(
        "미러|밀러|와이퍼", old
    ):
        return prev + " " + q
    return q


def roof_help(question, vehicle="", *, mini=True):
    text = compact(question)
    codes, gens, years = identity(question, vehicle)
    if re.search("히터|사이드미러|와이퍼|에어컨", text) and not re.search(
        "지붕|루프|소프트|탑이|톱이", text
    ):
        return
    if not re.search(ROOF_TERMS, text) and not (
        codes.intersection(ROOFS) and re.search("루프|탑|톱|앞부분|열리다", text)
    ):
        return
    if re.search(
        "트렁크|창문|도어|문짝|주유구|보닛|글로브박스", text
    ) and not re.search("지붕|루프|소프트|탑이|톱이", text):
        return
    if not re.search(
        "열리다|열다|안열|안닫|멈|걸렸|열리지|작동중|닫히다|중간|반쯤|앞부분만|접히다|개폐|오픈안",
        text,
    ):
        return
    body = "지붕이 접히다 중간에 걸렸다면 잠기지 않은 상태일 수 있어요. 운행하지 말고 손으로 밀거나 당기지 마세요. 주변을 비우고 긴급출동이나 해당 차량 서비스센터에 도움을 요청하세요."
    if not mini:
        return dict(kind="guide", answer=body, choices=[], sources=[])
    codes.update(dict(zip("1234", ROOFS))[g] for g in gens)
    code = next(iter(codes)) if len(codes) == 1 else None
    if code not in ROOFS:
        if codes:
            return clarify(
                body
                + "\n\n차량 정보가 일치하지 않거나 확인된 설명서가 없습니다. 선택한 차량과 차체 코드를 확인해 주세요."
            )
        return clarify(
            body
            + "\n\n차량에 맞는 설명서를 찾으려면 MINI 컨버터블의 차체 코드를 선택해 주세요. 코드가 불확실하면 차량 설명서를 먼저 확인해 주세요.",
            [c.upper() for c in ROOFS],
        )
    year, path, note = ROOFS[code]
    if years and years != {year}:
        return clarify(
            body
            + f"\n\n{code.upper()}의 해당 연식 설명서를 확인하지 못했습니다. 차량에 비치된 설명서의 소프트탑 항목과 계기판 메시지를 확인해 주세요."
        )
    if "앞부분만" in text:
        body += "\n\n앞부분이 선루프처럼 먼저 열리는 단계가 있습니다."
    elif re.search("전체가|반쯤", text):
        body += "\n\n반복 조작하지 말고 계기판 경고 문구와 멈춘 위치를 기록해 주세요."
    title = f"{year}년형 {code.upper()} MINI 컨버터블"
    return dict(
        kind="guide",
        answer=body + "\n\n" + title + " 설명서 기준입니다. " + note,
        choices=[],
        sources=[
            dict(
                title=title + " 설명서",
                url="https://www.miniusa.com/content/dam/mini/PDF/archiveownermanuals/"
                + path,
            )
        ],
    )


def clarify(body, choices=None):
    return dict(kind="clarify", answer=body, choices=choices or [], sources=[])

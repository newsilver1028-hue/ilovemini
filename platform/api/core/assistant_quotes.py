"""Reviewed price examples only. Never infer fitment or a shop's quote."""

import re
from datetime import date
from django.utils import timezone

# Checked on 2026-12-14. Danawa product id, tyre size, run-flat, product,
# single tyre price in KRW and installation terms.
PRICES = [
    (9227010, "195/55R16", False, "한국 H462", 101080, "장착비 별도"),
    (88145021, "205/45R17", False, "금호 TA21", 68790, "장착비 별도"),
    (15733133, "205/45R17", True, "한국 K127B", 251860, "지정점 장착 포함"),
    (77790056, "205/40R18", False, "한국 K137", 121440, "장착비 별도"),
    (16500989, "205/40R18", True, "피렐리 PZ4", 377000, "장착비 별도"),
]
COST = re.compile(r"견적|얼마(?!나|동안)|수리비|비용|공임|가격|교체비|교환비|금액|단가")
TIRE = re.compile(r"타이어|타이야|런플랫|런플렛|\d{3}/\d{2}r\d{2}")
DETAIL = re.compile(
    r"(?:그럼|그러면|앞|뒤|전부|모두|두짝|네짝|한짝|[1-4](?:개|짝|본)|일반(?:타이어)?|런플[랫렛]|rft|모르겠어요|잘모르겠어요|\d{2}인치|\d{3}/\d{2}r\d{2}|[,.·?~!]|입니다|인데요|에요|예요|로|이요|요|은|는|이면|얼마야|얼마|교체|비용)+"
)


def compact(s):
    return re.sub(r"\s+", "", s.lower())


def continue_quote(q, history):
    if not history:
        return q
    prev = history[-1][0]
    t = compact(q)
    p = compact(prev)
    if TIRE.search(p) and COST.search(p) and DETAIL.fullmatch(t):
        return (prev + " · " + q)[:500]
    if re.fullmatch(
        r"(그럼|그러면)?(교체|교환|점검|수리)?(비용|가격|얼마|공임|견적)(는|은|야|인가요|요|예요|알려줘)*[?.!]*",
        t,
    ):
        return (prev[:350] + " · " + q)[:500]
    return q


def estimate(question, label, *, mini=True):
    t = compact(question)
    if re.search("공기압|몇psi|주행거리|몇km|얼마나걸", t) and not re.search(
        "견적|가격|비용|공임|수리비|교체비", t
    ):
        return None
    if not COST.search(t):
        return None
    title = (label + " · ") if label else ""
    result = dict(kind="quote", choices=[], sources=[], booking_question=question[:500])
    if not TIRE.search(t):
        result["answer"] = (
            title
            + "부품 종류와 작업 범위에 따라 금액이 달라요. 교체할 부품과 증상을 적어 주시면 견적에 포함할 항목을 정리해 드릴게요. 업체에는 부품비·공임·부가세를 나눠 요청하세요."
        )
        return result
    if re.search(
        "펑크|위치교환|공기압센서|휠수리|밸런스만|얼라인먼트만|패치|지렁이", t
    ):
        result["answer"] = (
            title
            + "타이어 교체와 수리·점검 비용은 달라요. 작업 범위와 필요한 부품, 공임을 구분해 업체에 문의해 주세요."
        )
        return result
    sizes = re.findall(r"\d{3}/\d{2}r\d{2}|\d{2}인치", t)
    size = sizes[-1].upper() if sizes else ""
    if not mini and "/" not in size:
        result["answer"] = (
            title + "타이어 옆면에 적힌 전체 규격을 알려 주세요. 휠 지름이 같아도 폭과 편평비에 따라 "
            "가격이 달라요. 규격을 모르시면 업체에 장착비를 포함한 견적을 바로 요청할 수 있어요."
        )
        return result
    inch = size[:2] if size.endswith("인치") else size[-2:]
    types = re.findall(r"일반|런플랫아님|런플랫아니|런플[랫렛]|rft", t)
    runflat = types[-1] in ("런플랫", "런플렛", "rft") if types else None
    amounts = re.findall(r"([1-4한두세네])(?:짝|본|개)", t)
    n = int(amounts[-1].translate(str.maketrans("한두세네", "1234"))) if amounts else 4
    if len(set(re.findall(r"\d{3}/\d{2}r\d{2}", t))) > 1:
        return dict(
            result,
            answer="앞뒤 규격이 다르면 한 규격씩 수량과 함께 질문해 주세요. 각 규격의 가격을 따로 계산해야 합니다.",
        )
    rows = [
        r
        for r in PRICES
        if (not size or (r[1] == size if "/" in size else r[1].endswith(inch)))
        and (runflat is None or r[2] == runflat)
    ]
    if timezone.localdate() > date(2027, 3, 14):
        rows = []
    lines = []
    if rows:
        prices = [r[4] * n for r in rows]
        span = (
            f"{min(prices):,}원"
            if len(rows) == 1
            else f"{min(prices):,}~{max(prices):,}원"
        )
        lines.append(f"{title}타이어 {n}짝 참고가 {span}")
        if size:
            for code, spec, rf, product, price, terms in rows:
                lines.append(
                    f"{spec} {'런플랫' if rf else '일반'} {product} · 한 짝 {price:,}원 ({terms})"
                )
                result["sources"].append(
                    dict(
                        title=f"{product} 가격 확인",
                        url=f"https://prod.danawa.com/info/?pcode={code}",
                    )
                )
        else:
            lines.append("16~18인치 판매 예시이며 장착비 포함 여부는 상품마다 달라요.")
        lines.append(
            "2026년 12월 다나와 판매가 예시입니다. 차량에 맞는 규격과 장착 총액은 업체 확인이 필요해요."
        )
    else:
        lines.append(
            title
            + "해당 조건의 확인된 판매가가 없어요. 타이어 옆면의 전체 규격과 런플랫 여부를 업체에 알려 장착비 포함 견적을 요청하세요."
        )
    if "모르겠" in t.split("·")[-1]:
        lines.append(
            "타이어 옆면의 205/45 R17 같은 표기에서 R 다음 숫자가 인치입니다. 런플랫 여부는 제품명으로 확인해 주세요."
        )
    elif not size:
        lines.append("현재 타이어는 몇 인치인가요?")
        result["choices"] = ["16인치", "17인치", "18인치", "잘 모르겠어요"]
    elif runflat is None:
        lines.append("현재 장착한 타이어 종류를 알려주세요.")
        result["choices"] = ["일반 타이어", "런플랫", "잘 모르겠어요"]
    elif not amounts:
        lines.append("몇 짝을 교체하실 예정인가요?")
        result["choices"] = ["1짝", "2짝", "4짝"]
    result["answer"] = "\n".join(lines)
    return result

"""Catch dangerous driving symptoms before guides, quotas, or any model call.

Matching ignores spaces and punctuation and uses stems, so endings such as
'밀리는 느낌이야' and '밀려요' hit the same rule. Ordinary part lookups and
price questions stay on their existing paths.
"""

import re

_GAP = r"[\s\u200b\u00a0.,!?~…·\"'“”‘’()\[\]{}<>:;/\\|`^_+=＊*#&%@$]+"


def flatten(text):
    if not isinstance(text, str):
        return ""
    text = text.lower().replace("브레이끼", "브레이크").replace("브레끼", "브레이크")
    return re.sub(_GAP, "", text)


# Stems, not whole sentences. A bare part name ("브레이크", "경고등", "냉각수")
# must keep falling through to the clarify prompts.
_DANGER = re.compile(
    "|".join(
        [
            r"브레이크.{0,18}?(?:밀리(?!미터)|밀려|밀린|밀림|밀릴)",
            r"브레이크.{0,18}?(?:안듣|안들(?!어와)|안먹|뻑뻑|잠기|끌리|끌려|스펀지)",
            r"브레이크.{0,10}?페달.{0,10}?(?:바닥|푹)",
            r"(?:(?:브레이크|페달).{0,12}?밟.{0,7}?|(?:자동차|차량|차)(?:가|이|는|도)?(?:전혀|계속|잘|아예)?)"
            r"(?:안멈[춰추춤]|멈추지(?:를|도)?않|멈출수없|멈추질않)",
            r"(?:브레이크|페달).{0,12}?밟.{0,6}?(?:속도|차속).{0,4}?(?:안줄|줄지않|줄질않)",
            r"제동(?:이|도|은|을)?.{0,6}?(?:안되|안돼|안들|안먹|불량|밀리|밀려)",
            r"제동불|제동이안|브레이크가안",
            r"(?:엔진오일|냉각수|엔진|오일|배터리|에어백|브레이크|온도|수온|abs|esp|체크엔진|체크).{0,8}?경고등",
            r"경고등.{0,14}?(?:들어|켜졌|켜져|켜짐|점등|떴|빨간)",
            r"빨간경고|체크엔진",
            r"(?:타는|탄|기름|매캐|그을린).{0,8}?냄새",
            r"냄새.{0,12}?(?:타는|기름|연기|매캐|탄내|탄냄새|탄)",
            r"탄내|화재|불났|불이났",
            r"(?:흰|하얀|검은|회색)?연기(?:가|나)",
            r"에서연기",
            r"오일압력|누유",
            r"(?:엔진오일|엔진유|오일).{0,14}?(?:새(?!로)|누유|흘|떨어|부족|압력)",
            r"냉각수.{0,14}?(?:새(?!로)|부족|끓|줄|흘|바닥)",
            r"부동액.{0,10}?(?:새(?!로)|부족)",
            r"과열",
            r"시동.{0,6}?안(?:걸|켜)",
            r"시동(?:이)?꺼(?:져|졌|짐)",
            r"시동불량|시동꺼|시동이꺼|시동이안",
            r"(?:핸들|운전대|스티어링휠|조향).{0,8}?"
            r"(?:안돌|잠겼|잠겨|잠김|떨리|무겁|무거|꼼짝(?:도)?(?:안|못|하지않)|안움직|돌아가지않|돌아가질않|먹통|안먹)",
            r"핸들이안",
            r"주행해도|운전해도|운행해도",
        ]
    )
)

# The previous tyre rule, plus "타이어가 펑크 났어" without a price word.
_TIRE_DAMAGE = re.compile(r"터졌|찢어|부풀|공기압.{0,8}급격|바람이빠")
_TIRE_FLAT_PRICE = re.compile(r"펑크.{0,6}(?:비용|가격|얼마)")
_TIRE_WORD = re.compile(r"타이어|공기압|펑크")
_TIRE_WITH_FLAT = re.compile(r"타이어")
_FLAT_WORD = re.compile(r"펑크|터졌|찢어|부풀")

SAFETY_ANSWER = (
    "채팅만으로는 원인이 어딘지, 지금 더 달려도 되는지를 알 수 없어요. "
    "경고등이 켜졌거나, 브레이크가 밀리거나 잘 안 들릴 때, 타는 냄새나 연기가 날 때, "
    "오일이나 냉각수가 샐 때, 시동이 안 걸리거나 엔진이 과열됐을 때는 안전한 곳에 바로 세우세요. "
    "공기가 빠진 타이어로 계속 가지 마세요. "
    "보험 긴급출동이나 서비스센터에 먼저 연락하고, 차를 움직일 수 있을 때만 가까운 협력업체에서 점검을 받으세요."
)
SAFETY_CHOICES = ["가까운 업체 찾기", "긴급출동·서비스센터 연락"]

_SHOP = {
    "가까운업체찾기": (
        "가까운 협력업체는 앱의 업체 탭에서 찾을 수 있어요. "
        "차가 위험한 상태면 직접 이동하지 말고 보험 긴급출동이나 서비스센터에 먼저 연락하세요."
    ),
    "긴급출동서비스센터연락": (
        "보험 긴급출동 번호는 가입한 보험사 앱이나 보험증권에 있습니다. "
        "제조사 서비스센터 연락처는 차량 설명서나 센터 안내를 확인해 주세요. "
        "채팅에서는 출동을 대신 부르거나 운행 가능 여부를 정해 드리지 않아요."
    ),
}


def is_dangerous(text):
    flat = flatten(text)
    if not flat:
        return False
    if _DANGER.search(flat):
        return True
    if _TIRE_WORD.search(flat) and (
        _TIRE_DAMAGE.search(flat) or _TIRE_FLAT_PRICE.search(flat)
    ):
        return True
    if _TIRE_WITH_FLAT.search(flat) and _FLAT_WORD.search(flat):
        return True
    return False


def safety_reply():
    return dict(
        kind="safety",
        answer=SAFETY_ANSWER,
        choices=list(SAFETY_CHOICES),
        sources=[],
    )


def shop_reply(text):
    answer = _SHOP.get(flatten(text))
    if not answer:
        return None
    return dict(kind="guide", answer=answer, choices=[], sources=[])

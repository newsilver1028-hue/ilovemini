"""Server-selected text models for member questions that need external AI."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class ModelProfile:
    model: str
    effort: str
    max_output: int  # Includes reasoning tokens, also used for the spending hold.
    answer_chars: int
    timeout: int


LUNA = ModelProfile("gpt-6-luna", "none", 800, 350, 12)
SOL = ModelProfile("gpt-6.2-sol", "low", 2048, 650, 18)
ASTRA = ModelProfile("gpt-6.3-astra", "low", 4096, 900, 22)
PROFILES = (LUNA, SOL, ASTRA)

# Recognize real diagnostic clues, not question length, self-reported difficulty,
# model names, or the vehicle's chassis code (F56, R56, ...).
_DTC = re.compile(
    r"(?<![a-z0-9])[pbcu][0-3][0-9a-f]{3}(?![a-z0-9])"
    r"|(?:고장|오류|에러|진단|폴트)\s*코드\s*[:#-]?\s*[0-9a-f]{4,6}(?![a-z0-9])",
    re.IGNORECASE,
)
_SYMPTOMS = tuple(re.compile(s) for s in (
    "소음|잡음|이상음|소리|딱딱|덜컹|끼익|삐걱|달그락|웅웅",
    "진동|떨림|떨려|떨리|덜덜|흔들",
    "실화|부조|미스파이어|(?:rpm|회전수).{0,9}(?:불안|요동|오르내|변동|출렁|튐|튀|떨어)",
    "출력저하|출력이?떨어|힘이?없|가속불량|울컥|변속충격|버벅|가속이?안",
    "누유|누수|누출|새요|샙니|새는|물이?고|젖어",
    "경고등|경고메시지|경고문구|체크엔진|경고가",
    "시동불량|시동이?(?:꺼|안|잘안|늦)|방전",
    "냄새|악취",
    "과열|수온상승|온도상승|찬바람이?안|따뜻하지않",
))
_REPAIRED = re.compile("교체|교환|정비받|수리|갈았|바꿨|세척|재장착|점검받|정비소에다녀")
_PERSIST = re.compile("재발|반복|이후에도|했는데도|해도그대로|여전히|계속|다시|똑같|그대로|안나아")
_FAULT = re.compile("고장|오류|에러|원인|오작동|먹통|불량|안되|안돼|안켜|안열|작동안|끊겨|꺼져|이상증상")
_HOWTO = re.compile(
    "블루투스|bluetooth|카플레이|carplay|안드로이드오토|페어링|내비|네비|인포테인먼트"
    "|스마트키|시트메모리|앰비언트|무드등|트립컴퓨터|라디오|크루즈컨트롤|핸들버튼"
    "|사용법|조작법|설정법|설정방법|버튼위치|어디에있|어디서|켜는법|끄는법"
    "|무슨뜻|무슨의미|약자|뜻이|뭐야|뭔가요|무엇인가요|차이가뭐"
)
_CONTINUATION = re.compile(
    r"^(?:그럼|그러면|그때|그런데|근데|그리고|추가로|같이|또|이경우|이때|그증상|그래도|어디부터|왜그)"
    r"|에도그래|때만그래|도같이|도있어|도나요|도나고|함께나|여전히|마찬가지"
)


def classify(question, history=(), *, quote=False):
    """Use only user questions. Never route on a generated answer or client field."""
    if quote:
        return SOL  # Narrate the verified quote, do not invent a second price.
    flat = re.sub(r"\s+", "", question.lower())
    text = question
    if history and len(question) <= 90 and _CONTINUATION.search(flat):
        text = history[-1][0] + " " + question
        flat = re.sub(r"\s+", "", text.lower())
    if _DTC.search(text) or (_REPAIRED.search(flat) and _PERSIST.search(flat)):
        return ASTRA
    clues = sum(bool(pattern.search(flat)) for pattern in _SYMPTOMS)
    if clues >= 2:
        return ASTRA
    if clues or _FAULT.search(flat) or _REPAIRED.search(flat):
        return SOL
    return LUNA if _HOWTO.search(flat) else SOL

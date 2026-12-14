"""Editorial related links, never model evidence. Only fixed keywords leave the app on tap."""

import re
from urllib.parse import quote

BASE = "https://m.cafe.naver.com/ca-fe/web/cafes/13071593"
TOPICS = [
    (
        "사이드미러|백미러|사이드밀러|빽미러|sidemirror",
        "사이드미러",
        [(1154519, "후진시 사이드미러 각도 조절")],
    ),
    (
        "소프트[탑톱]|오픈[탑톱]|(?:컨버터블|f57|r57|f67).*(?:열리다|안열|멈|접히|지붕|루프|탑)",
        "컨버터블 탑",
        [(536751, "도와주세요 3세대 컨버터블 소프트탑 오류입니다!")],
    ),
    ("와이퍼|윈도브러시", "와이퍼", [(1154500, "클럽맨 와이퍼 교체 관련 질문")]),
    ("히터|난방|온풍", "히터", [(1154577, "히터 작동과 난방 관련 질문")]),
    ("dpf|디피에프", "DPF", [(1154565, "디젤 DPF 재생 관련 질문")]),
    ("첫차", "첫차", [(1154579, "첫차로 미니쿠퍼 현실적인 고민입니다.")]),
    (
        "3도어.*5도어|5도어.*3도어|3[/,·]5도어",
        "3도어 5도어",
        [
            (1082993, "미니 3세대 3/5도어 고민입니다."),
            (1128742, "3도어(클래식 컨버) vs 5도어(클래식)"),
        ],
    ),
]
KEYWORDS = "엔진오일 냉각수 배터리 타이어 브레이크 에어컨 누유 누수 경고등 시동 진동 블루투스 카플레이 블랙박스 선루프 뒷좌석 트렁크 루프랙 주차 중고차 컨버터블 컨트리맨 클럽맨 3도어 5도어 F55 F56 F57 R56".split()


def with_cafe(reply, question, vehicle=""):
    if reply["kind"] in (
        "ledger",
        "consent",
        "busy",
        "duplicate",
        "safety",
        "limit",
        "unavailable",
    ):
        return reply
    text = re.sub(r"\s+", "", question.lower())
    keyword, posts = next(
        ((k, p) for pattern, k, p in TOPICS if re.search(pattern, text)), (None, [])
    )
    if not keyword and re.search("찬바람만|한쪽만따뜻|바람이약", text):
        keyword = "히터"
    keyword = keyword or next((k for k in KEYWORDS if k.lower() in text), None)
    if keyword == "컨버터블 탑" and not any(
        "F57" in s.get("title", "") for s in reply.get("sources", [])
    ):
        posts = []
    if keyword == "와이퍼" and "클럽맨" not in text and "클럽맨" not in vehicle:
        posts = []
    sources = list(reply.get("sources") or [])
    known = {str(s.get("id") or s.get("url", "").split("/")[-1]) for s in sources}
    for number, title in posts:
        if str(number) not in known:
            sources.append(
                dict(
                    role="related",
                    title="카페 질문 · " + title,
                    url=f"{BASE}/articles/{number}",
                )
            )
    if keyword:
        sources.append(
            dict(
                role="related",
                title=f"미니박사에서 ‘{keyword}’ 더 보기",
                url=f"{BASE}/search?q={quote(keyword)}&mi=81&ta=SUBJECT&pc=ALL&od=NEW",
            )
        )
    else:
        sources.append(
            dict(
                role="related", title="미니박사 Q&A 게시판 보기", url=BASE + "/menus/81"
            )
        )
    return dict(reply, sources=sources)

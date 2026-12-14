"""Editorial related links, never model evidence. Only fixed keywords leave the app on tap."""

import re
from urllib.parse import quote

BASE = "https://m.cafe.naver.com/ca-fe/web/cafes/13071593"
TOPICS = [
    ('사이드미러|백미러|사이드밀러|빽미러|sidemirror', '사이드미러'),
    ('소프트[탑톱]|오픈[탑톱]|(?:컨버터블|f57|r57|f67).*(?:열리다|안열|멈|접히|지붕|루프|탑)', '컨버터블 탑'),
    ('와이퍼|윈도브러시', '와이퍼'),
    ('히터|난방|온풍', '히터'),
    ('dpf|디피에프', 'DPF'),
    ('첫차', '첫차'),
    ('3도어.*5도어|5도어.*3도어|3[/,·]5도어', '3도어 5도어'),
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
    keyword = next(
        (k for pattern, k in TOPICS if re.search(pattern, text)), None
    )
    if not keyword and re.search("찬바람만|한쪽만따뜻|바람이약", text):
        keyword = "히터"
    keyword = keyword or next((k for k in KEYWORDS if k.lower() in text), None)
    sources = list(reply.get("sources") or [])
    aliases = {"히터": "난방 불량", "컨버터블 탑": "소프트탑", "사이드미러": "백미러"}
    for term in (keyword, aliases.get(keyword)):
        if term:
            sources.append(dict(
                role="related",
                title=f"{term} 관련 질문 찾아보기",
                url=f"{BASE}/search?q={quote(term)}&mi=81&ta=SUBJECT&pc=ALL&od=NEW",
            ))
    sources.append(dict(role="related", title="미니박사 게시판 열기", url=BASE + "/menus/81"))
    return dict(reply, sources=sources)

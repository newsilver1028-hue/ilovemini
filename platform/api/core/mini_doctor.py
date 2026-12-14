"""Extract only reviewed evidence. No raw question logging or third-party calls."""
import re

from django.db.models import Sum
from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from .models import DoctorPost, DoctorTerm

PRIVATE = re.compile(r"01[016789][ .-]?\d{3,4}[ .-]?\d{4}|\d{2,3}\s*[가-힣]\s*\d{4}|\S+@\S+|https?://\S+|\b[a-z0-9]{17}\b|\d{6}-?\d{7}", re.I)
ALIASES = {
    "사이드미러": ("사이드미러", "백미러", "사이드밀러", "빽미러"),
    "히터": ("히터", "난방", "온풍"),
    "와이퍼": ("와이퍼", "윈도브러시"),
    "후진": ("후진", "리버스"),
    "페어링": ("페어링", "기기등록"),
    "블루투스": ("블루투스", "bluetooth"),
    "엔진오일": ("엔진오일", "엔진오일압력"),
    "배터리": ("배터리", "밧데리", "배터리방전"),
}
STOP = set("미니 미니쿠퍼 쿠퍼 질문 문의 방법 어떻게 되나요 하나요 알려줘 궁금해요 알려주세요 있습니다 답변 안돼요 차량 해요 경우 문제 해결 교체 비용 가격 수리 작동 확인 이상 추천".split())


def terms(text):
    text = text.lower()
    flat = re.sub(r"\s+", "", text)
    result = {key for key, variants in ALIASES.items() if any(v in flat for v in variants)}
    for word in re.findall(r"[a-z0-9가-힣]{2,32}", text):
        word = re.sub(r"(?:에서는|에서|으로|인가요|입니다|하는|하고|할때|이랑|은|는|가|이|를|을|도|에|로|의)$", "", word)
        if len(word) >= 2 and word not in STOP and not word.isdigit():
            result.add(word)
    return result


def index_post(post):
    weights = {}
    for text, weight in [(post.body, 2), (post.title, 5)]:
        for term in terms(text):
            weights[term] = weight
    post.terms.all().delete()
    DoctorTerm.objects.bulk_create([DoctorTerm(post=post, term=k, weight=v) for k, v in weights.items()])


def answer(question):
    words = terms(question)
    models = set(re.findall(r"\b[frju]\d{2}", question.lower()))
    words -= models
    required = words.intersection(ALIASES)
    scores = (DoctorTerm.objects.filter(term__in=words).values("post_id")
              .annotate(score=Sum("weight")).order_by("-score", "-post_id")[:50])
    ids = [s["post_id"] for s in scores]
    posts = DoctorPost.objects.filter(pk__in=ids).prefetch_related("comments").in_bulk()
    evidence = []
    for pk in ids:
        post = posts.get(pk)
        if not post:
            continue
        context = post.title + " " + post.body
        cars = set(re.findall(r"\b[frju]\d{2}", context.lower()))
        if models and not models.intersection(cars):
            continue
        if not required.issubset(terms(context)):
            continue
        if not required and not (words & terms(post.title)):
            continue
        if post.resolution:
            evidence.append((0, post, post.resolution, None))
        for comment in post.comments.all():
            if comment.evidence in ("resolved", "opinion"):
                evidence.append((int(comment.evidence == "opinion"), post, comment.body, comment.comment_id))
    if not evidence:
        return {"kind": "insufficient", "answer": "현재 등록된 자료에서 답변 근거를 찾지 못했어요. 차종과 증상을 구체적으로 적어 주세요.", "sources": []}
    evidence.sort(key=lambda row: row[0])
    selected, seen = [], set()
    for opinion, post, body, comment_id in evidence:
        if opinion != evidence[0][0] or body in seen:
            continue
        seen.add(body)
        selected.append({"id": str(post.pk), "title": post.title, "comment_id": str(comment_id) if comment_id else None,
                         "excerpt": body})
        if len(selected) == 2:
            break
    tentative = bool(evidence[0][0])
    intro = ("해결 여부는 확인되지 않았습니다. 회원이 제시한 의견입니다." if tentative
             else "비슷한 질문에서 작성자가 해결했다고 남긴 내용입니다.")
    lines = [f"“{row['excerpt']}” [{i}]" for i, row in enumerate(selected, 1)]
    return {"kind": "opinion" if tentative else "resolved", "sources": selected,
            "answer": "\n\n".join([intro, *lines, "차종과 연식에 따라 원인이 다를 수 있습니다."])}


class DoctorAnswer(APIView):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "cafe_search"

    def post(self, request):
        q = request.data.get("question") if isinstance(request.data, dict) else None
        if not isinstance(q, str) or not 2 <= len(q.strip()) <= 80 or PRIVATE.search(q):
            return Response({"detail": "개인정보 없이 2~80자로 입력해 주세요."}, status=400)
        return Response(answer(q.strip()), headers={"Cache-Control": "no-store"})

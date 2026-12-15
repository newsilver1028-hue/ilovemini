"""Use only separately reviewed summaries, never raw posts or comments."""
import re
from itertools import chain

from django.conf import settings
from django.db.models import Q, Sum

from . import repair_knowledge
from .assistant_guides import CODES, identity, vehicle_info
from .assistant_safety import is_dangerous
from .mini_doctor import ALIASES, PRIVATE, terms
from .models import DoctorCase
from .vehicle_brands import canonical_manufacturer, catalog_model, manufacturer_from_model, vehicle_catalog


def _summary(value, limit):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= limit:
        raise ValueError
    # A second check after manual review. Never let redacted fragments,
    # contact details, markup or control characters into the short AI fields.
    if (not value.isprintable() or PRIVATE.search(value) or is_dangerous(value)
            or re.search(r"[<>@]|\[삭제\]|(?:\d[ .()-]*){9}|[a-z0-9]{17}|https?:|www\.", value, re.I)):
        raise ValueError
    return value.strip()


def reviewed_case(data, resolution, comments, original):
    if data is None:
        return None
    ai, train = data.get("allow_ai", False), data.get("allow_training", False)
    if type(ai) is not bool or type(train) is not bool:
        raise ValueError
    if not (ai or train):
        return None
    cid = data.get("source_comment_id")
    if cid is None:
        if not resolution:
            raise ValueError
    elif type(cid) is not int or cid not in comments or comments[cid].evidence != "resolved":
        raise ValueError
    question = _summary(data["question"], 120)
    outcome = _summary(data["outcome"], 180)
    codes = vehicle_info(question)[0]
    if cid is not None:
        original += " " + comments[cid].body
    if len(codes) != 1 or vehicle_info(outcome)[0] - codes or vehicle_info(original)[0] - codes:
        raise ValueError
    return dict(source_comment_id=cid, vehicle_code=codes.pop().upper(),
                question=question, outcome=outcome, allow_ai=ai, allow_training=train)


_AGE = re.compile(r"(?<!\d)(?:\d{2,4}\s*(?:년[식형]?|식)|\d+\s*세대)")
_GENERATION = re.compile(r"(?<!\d)(\d{1,2})\s*세대")
_MINI_MODELS = {*vehicle_catalog["MINI"], "쿠퍼", "3도어", "5도어"}
_NAMES = {name.casefold(): name for models in vehicle_catalog.values() for name in models
          if len(name) > 1 and not name.isdigit()}
_NAMES.update({name.casefold(): name for name in _MINI_MODELS})
_MODEL = re.compile(
    r"(?<!\w)(" + "|".join(map(re.escape, sorted(_NAMES, key=len, reverse=True)))
    + r")(?:에서|인데요?|입니다|[이가은는을를의])?(?!\w)", re.I
)
_FILLER = set("mini 미니 차량 문의 3도어 5도어 년형 년식 세대 나요 발생 현상 있어요 합니다 인데요".split())
_VARIANTS = set(chain.from_iterable(ALIASES.values())) - ALIASES.keys()


def _keywords(text):
    # Names, model years and two names for the same part are not two symptoms.
    plain = _MODEL.sub(" ", _AGE.sub(" ", CODES.sub(" ", text)))
    return {word for word in terms(plain) - _FILLER - _VARIANTS
            if not canonical_manufacturer(word)}


def _vehicle(question, vehicle, code):
    """Use the selected make/model or an explicit one, never a conflicting one."""
    brands = {manufacturer_from_model(vehicle), manufacturer_from_model(question)}
    words = re.sub(r"\bbmw\s+(?:mini|미니)\b", "MINI", _MODEL.sub(" ", question), flags=re.I).split()
    brands.update(canonical_manufacturer(word) for word in words)
    if code:
        brands.add("MINI")
    brands.discard("")
    if len(brands) != 1:
        return None
    brand = brands.pop()
    selected = _AGE.sub("", CODES.sub("", vehicle)).strip()
    model = catalog_model(brand, selected)
    if brand == "MINI" and not model and selected.removeprefix("MINI ") in _MINI_MODELS:
        model = selected.removeprefix("MINI ")
    labels = {_NAMES.get(m.casefold(), m) for m in _MODEL.findall(question)}
    if model:
        labels.add(model)
    if len(labels) > 1 or not labels.issubset(_MINI_MODELS if brand == "MINI" else vehicle_catalog[brand]):
        return None
    model = next(iter(labels), "")
    if (brand == "MINI" and not code) or (brand != "MINI" and not model):
        return None
    return brand, model


def _repairs(brand, model, code, years, words):
    eligible = repair_knowledge.usable_cases("ai").filter(manufacturer=brand, vehicle_code=code)
    if model:
        eligible = eligible.filter(model_name=model)
    if years:
        eligible = eligible.filter(Q(model_year__isnull=True) | Q(model_year__in=years))
    # Group only indexed summaries by ID. Load the original records solely for
    # the bounded second-pass validation, without grouping any raw fields.
    scores = dict(eligible.filter(terms__term__in=words).values("pk")
                  .annotate(score=Sum("terms__weight")).order_by("-score", "-pk")
                  .values_list("pk", "score")[:50])
    candidates = eligible.in_bulk(scores)
    for pk, score in scores.items():
        case = candidates.get(pk)
        if case and repair_knowledge.is_usable(case, "ai"):
            yield case, score


def matching_cases(question, vehicle):
    if not settings.MINI_DOCTOR_CASES_ENABLED:
        return []
    codes, generations, years = identity(question, vehicle)
    generations.update(_GENERATION.findall(f"{question} {vehicle}"))
    if len(codes) > 1 or len(generations) > 1 or len(years) > 1:
        return []
    code = next(iter(codes), "").upper()
    target = _vehicle(question, vehicle, code)
    words = _keywords(question)
    if not target or len(words) < 2:
        return []
    # Apply vehicle and permission filters before the per-source candidate limits.
    brand, model = target
    cafe = ()
    if code:
        # index_post gives reviewed summary terms weight 8; exclude raw title/body terms.
        cafe = (DoctorCase.objects.filter(
            allow_ai=True, vehicle_code=code, post__terms__term__in=words, post__terms__weight=8,
        ).exclude(post__rights_ref="").annotate(
            score=Sum("post__terms__weight")
        ).order_by("-score", "-post_id")[:50])

    ranked = []
    for case, score in chain(((c, c.score) for c in cafe), _repairs(brand, model, code, years, words)):
        if isinstance(case, DoctorCase):
            try:
                _summary(case.question, 120)
                _summary(case.outcome, 180)
            except ValueError:
                continue
        if not _vehicle(case.question, f"{brand} {model}", code):
            continue
        case_codes, gens, dates = vehicle_info(case.question)
        gens.update(_GENERATION.findall(case.question))
        if getattr(case, "model_year", None):
            dates.add(case.model_year)
        if case_codes - codes or len(gens | generations) > 1 or len(dates | years) > 1:
            continue
        shared = _keywords(case.question) & words
        if not words.intersection(ALIASES).issubset(shared) or len(shared) < 2:
            continue
        ranked.append(((len(shared), bool(years & dates), bool(generations & gens), score), case))

    matches, seen = [], set()
    for _, case in sorted(ranked, key=lambda entry: entry[0], reverse=True):
        outcome = re.sub(r"[\W_]+", "", case.outcome.casefold())
        if not outcome or outcome in seen:
            continue
        seen.add(outcome)
        matches.append(case)
        if len(matches) == 2:
            break
    return matches


def case_links(cases):
    return [
        dict(role="case", title=f"미니박사 해결 사례 {n}",
             url=f"https://m.cafe.naver.com/minilover/{case.post_id}")
        for n, case in enumerate((c for c in cases if isinstance(c, DoctorCase)), 1)
    ]

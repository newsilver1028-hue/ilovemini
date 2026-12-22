"""PostgreSQL row locks serialize reservations. No locks during external I/O."""

import logging
import os
from datetime import timedelta
from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from .ai_providers import iter_providers, routing_enabled
from .assistant_routing import LUNA, SOL, ASTRA
from .models import AssistantMonth, AssistantCall

# Standard short-context text rates in micro-USD per million tokens.
# https://developers.openai.com/api/docs/pricing (2026-12-22)
# Cached input is cheaper; billing every prompt token at the full input rate
# cannot undercount. Unknown models are not given these rates.
KNOWN_RATES = {
    "gpt-4o-mini": (150_000, 600_000),
    LUNA.model: (100_000, 500_000),
    SOL.model: (2_000_000, 10_000_000),
    ASTRA.model: (8_000_000, 40_000_000),
}
# The linked credit is shared by the organization. This is a local ceiling
# for Mini Doctor, not an account balance or a promise of future grants.
CYCLE_CAP = 179_000_000
CYCLE_DAY = 17
BOUND_INPUT = 3000
BOUND_OUTPUT = 500
LOG = logging.getLogger(__name__)


def fx():
    value = os.getenv("MINI_ASSISTANT_KRW_PER_USD", "1400")
    return (
        int(value)
        if value.isdecimal() and len(value) <= 5 and int(value) >= 1000
        else 0
    )


def _usd_per_million(raw):
    """Parse '0.15' into micro-USD per million tokens. Rejects zero and junk."""
    text = (raw or "").strip()
    if not text or text.count(".") > 1:
        return None
    whole, _, frac = text.partition(".")
    whole = whole or "0"
    if not whole.isdecimal() or (frac and not frac.isdecimal()) or len(frac) > 6:
        return None
    value = int(whole) * 1_000_000 + int((frac or "0").ljust(6, "0"))
    if value <= 0 or value > 1_000_000_000:
        return None
    return value


def openai_model():
    raw = os.environ["OPENAI_MODEL"] if "OPENAI_MODEL" in os.environ else str(
        getattr(settings, "OPENAI_MODEL", "")
    )
    return raw.strip() or "gpt-4o-mini"


def openai_rates(model=None):
    """Input and output micro-USD per million tokens, or None when unpriced.

    A known model never bills below its table rate, so an env value cannot
    silently undercount it. An unknown model is used only when both env rates
    are set. Otherwise the paid provider is skipped and cannot spend.
    """
    known = KNOWN_RATES.get(model or openai_model())
    env_in = _usd_per_million(os.getenv("OPENAI_INPUT_USD_PER_MILLION", ""))
    env_out = _usd_per_million(os.getenv("OPENAI_OUTPUT_USD_PER_MILLION", ""))
    if known:
        return (max(known[0], env_in or 0), max(known[1], env_out or 0))
    if env_in and env_out:
        return (env_in, env_out)
    return None


def openai_priced(model=None):
    return openai_rates(model) is not None


def _billable():
    priced = openai_priced()
    for provider in iter_providers():
        if provider.api_key and (not provider.paid or priced):
            return True
    return False


def token_cost(usage, model=None):
    rates = openai_rates(model)
    if rates is None or not _valid_usage(usage):
        return None
    amount = usage["input_tokens"] * rates[0] + usage["output_tokens"] * rates[1]
    return (amount + 999_999) // 1_000_000


def reservation(profile=None):
    """Hold the maximum billable text, including hidden reasoning."""
    if not any(p.paid and p.api_key for p in iter_providers()):
        return 0
    usage = {
        "input_tokens": BOUND_INPUT,
        "output_tokens": profile.max_output if profile else BOUND_OUTPUT,
    }
    return token_cost(usage, profile.model if profile else None) or 0


def cycle_start(day):
    anchor = day.replace(day=CYCLE_DAY)
    if day < anchor:
        return (day.replace(day=1) - timedelta(days=1)).replace(day=CYCLE_DAY)
    return anchor


def cycle_end(start):
    """Exclusive upper bound. Also handles archived day-one calendar months."""
    return (start.replace(day=1) + timedelta(days=31)).replace(day=start.day)


def _opening_spend(start):
    # Carry in already-accounted calls when changing from calendar months.
    # Include pending and uncertain holds. Never reset on the first of January.
    return AssistantCall.objects.filter(
        day__gte=start, day__lt=cycle_end(start)
    ).aggregate(total=Sum("micro_usd", default=0))["total"]


def enabled(user):
    return bool(
        fx()
        and _billable()
        and os.getenv("MINI_ASSISTANT_ENABLED") == "1"
        and (
            user.is_staff
            or str(user.pk) in os.getenv("MINI_ASSISTANT_PILOT_IDS", "").split(",")
            or os.getenv("MINI_ASSISTANT_PUBLIC") == "1"
        )
    )


def snapshot(user, day, spent, hold):
    limit = 3 if spent * 10 >= 9 * CYCLE_CAP else 10
    calls = AssistantCall.objects.filter(member=user, day=day)
    return {
        "remaining_today": max(0, limit - calls.count()),
        "reset_at": (day + timedelta(days=1)).isoformat() + "T00:00:00+09:00",
        "available": enabled(user) and spent + hold <= CYCLE_CAP,
    }


def quota(user):
    day = timezone.localdate()
    start = cycle_start(day)
    spent = (
        AssistantMonth.objects.filter(pk=start)
        .values_list("micro_usd", flat=True)
        .first()
    )
    if spent is None:
        spent = _opening_spend(start)
    # GET doesn't know the next question. POST always checks its own model.
    return snapshot(user, day, spent, reservation(LUNA if routing_enabled() else None))


@transaction.atomic
def reserve(user, request_id, *, profile=None):
    day = timezone.localdate()
    start = cycle_start(day)
    hold = reservation(profile)
    if profile and not hold:
        return None, "limit"
    month, _ = AssistantMonth.objects.select_for_update().get_or_create(
        month=start, defaults={"micro_usd": lambda: _opening_spend(start)}
    )
    q = snapshot(user, day, month.micro_usd, hold)
    calls = AssistantCall.objects.filter(member=user)
    if calls.filter(request_id=request_id).exists():
        return None, "duplicate"
    if not q["available"] or not q["remaining_today"]:
        return None, "limit"
    if calls.filter(
        status="reserved", started__gte=timezone.now() - timedelta(seconds=60)
    ).exists():
        return None, "busy"
    model = profile.model if profile else openai_model()
    call = AssistantCall.objects.create(
        day=day, member=user, request_id=request_id, micro_usd=hold,
        openai_model=model if hold else None,
    )
    month.micro_usd += hold
    for percent in (50, 80, 90, 95):
        level = CYCLE_CAP * percent * fx() // 100_000_000
        if month.alert_krw < level and month.micro_usd * 100 >= CYCLE_CAP * percent:
            month.alert_krw = level
            LOG.warning("Mini Assistant budget threshold %d%%", percent)
    month.save()
    return call, None


def _valid_usage(usage):
    return isinstance(usage, dict) and all(
        type(usage.get(k)) is int and 0 <= usage[k] <= 10**6
        for k in ("input_tokens", "output_tokens")
    )


def _refund(month, current):
    month.micro_usd = max(0, month.micro_usd - current.micro_usd)
    current.micro_usd = 0
    current.openai_model = None


def _charge(month, current, usage):
    actual = token_cost(usage, current.openai_model)
    if actual is None:
        return False
    current.input_tokens = usage["input_tokens"]
    current.output_tokens = usage["output_tokens"]
    month.micro_usd = max(0, month.micro_usd + actual - current.micro_usd)
    month.save()
    current.micro_usd = actual
    current.status = "settled"
    return True


@transaction.atomic
def settle(call, usage, provider="openai", release=False, paid_usage=None, paid_hold=False):
    """Settle one reservation.

    OpenAI is priced from the reserved model, never below a known official rate.
    Any other provider is unpaid. `release` returns the hold when OpenAI was
    not called. `paid_hold` means OpenAI already ran and a later provider
    answered: charge the paid usage, or keep the reservation when that usage
    is missing. A failed OpenAI attempt with no later answer also keeps the hold.
    """
    month = AssistantMonth.objects.select_for_update().get(pk=cycle_start(call.day))
    current = AssistantCall.objects.select_for_update().get(pk=call.pk)
    if current.status != "reserved":
        return
    if release and not paid_hold:
        _refund(month, current)
        month.save()
        current.provider = ""
        current.status = "released"
        current.save()
        return
    if provider != "openai" and not paid_hold:
        _refund(month, current)
        if _valid_usage(usage):
            current.input_tokens = usage["input_tokens"]
            current.output_tokens = usage["output_tokens"]
        month.save()
        current.provider = provider
        current.status = "settled"
        current.save()
        return
    bill = usage if provider == "openai" else paid_usage
    if _charge(month, current, bill):
        current.provider = provider or ""
    else:
        # Keep the hold. Name the provider only when a later answer was shown.
        current.status = "uncertain"
        current.provider = provider if paid_hold else ""
    current.save()

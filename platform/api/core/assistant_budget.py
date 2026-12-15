"""PostgreSQL row locks serialize reservations. No locks during external I/O."""

import logging
import os
from datetime import timedelta
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from .ai_providers import iter_providers
from .models import AssistantMonth, AssistantCall

# Official gpt-4o-mini text rates, in micro-USD per 1,000,000 tokens.
# https://developers.openai.com/api/docs/models/gpt-4o-mini — $0.15 input, $0.60 output.
# Cached input is cheaper; billing every prompt token at the full input rate
# cannot undercount. Unknown models are not given these rates.
KNOWN_RATES = {
    "gpt-4o-mini": (150_000, 600_000),
}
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


def openai_rates():
    """Input and output micro-USD per million tokens, or None when unpriced.

    A known model never bills below its table rate, so an env value cannot
    silently undercount it. An unknown model is used only when both env rates
    are set. Otherwise the paid provider is skipped and cannot spend.
    """
    model = openai_model()
    known = KNOWN_RATES.get(model)
    env_in = _usd_per_million(os.getenv("OPENAI_INPUT_USD_PER_MILLION", ""))
    env_out = _usd_per_million(os.getenv("OPENAI_OUTPUT_USD_PER_MILLION", ""))
    if known:
        return (max(known[0], env_in or 0), max(known[1], env_out or 0))
    if env_in and env_out:
        return (env_in, env_out)
    return None


def openai_priced():
    return openai_rates() is not None


def _billable():
    priced = openai_priced()
    for provider in iter_providers():
        if provider.api_key and (not provider.paid or priced):
            return True
    return False


def token_cost(usage):
    rates = openai_rates()
    if rates is None or not _valid_usage(usage):
        return None
    amount = usage["input_tokens"] * rates[0] + usage["output_tokens"] * rates[1]
    return (amount + 999_999) // 1_000_000


def reservation():
    """Hold for one paid call at the 3,000-input / 500-output bound. Zero if OpenAI cannot run."""
    if not openai_priced() or not any(p.paid and p.api_key for p in iter_providers()):
        return 0
    return token_cost({"input_tokens": BOUND_INPUT, "output_tokens": BOUND_OUTPUT})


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


def snapshot(user, day, spent):
    limit = 3 if spent * fx() >= 22500 * 10**6 else 10
    calls = AssistantCall.objects.filter(member=user, day=day)
    return {
        "remaining_today": max(0, limit - calls.count()),
        "reset_at": (day + timedelta(days=1)).isoformat() + "T00:00:00+09:00",
        "available": enabled(user) and (spent + reservation()) * fx() <= 25000 * 10**6,
    }


def quota(user):
    day = timezone.localdate()
    spent = (
        AssistantMonth.objects.filter(pk=day.replace(day=1))
        .values_list("micro_usd", flat=True)
        .first()
    )
    return snapshot(user, day, spent or 0)


@transaction.atomic
def reserve(user, request_id):
    day = timezone.localdate()
    month, _ = AssistantMonth.objects.select_for_update().get_or_create(
        month=day.replace(day=1)
    )
    q = snapshot(user, day, month.micro_usd)
    calls = AssistantCall.objects.filter(member=user)
    if calls.filter(request_id=request_id).exists():
        return None, "duplicate"
    if not q["available"] or not q["remaining_today"]:
        return None, "limit"
    if calls.filter(
        status="reserved", started__gte=timezone.now() - timedelta(seconds=60)
    ).exists():
        return None, "busy"
    hold = reservation()
    call = AssistantCall.objects.create(
        day=day, member=user, request_id=request_id, micro_usd=hold
    )
    month.micro_usd += hold
    for level in (10000, 21000, 22500):
        if month.alert_krw < level and month.micro_usd * fx() >= level * 10**6:
            month.alert_krw = level
            LOG.warning("Mini Assistant budget threshold KRW %d", level)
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


def _charge(month, current, usage):
    actual = token_cost(usage)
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

    OpenAI is priced from the active model, never below a known official rate.
    Any other provider is unpaid. `release` returns the hold when OpenAI was
    not called. `paid_hold` means OpenAI already ran and a later provider
    answered: charge the paid usage, or keep the reservation when that usage
    is missing. A failed OpenAI attempt with no later answer also keeps the hold.
    """
    month = AssistantMonth.objects.select_for_update().get(pk=call.day.replace(day=1))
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

"""PostgreSQL row locks serialize reservations. No locks during external I/O."""

import logging
import os
from datetime import timedelta
from django.db import transaction
from django.utils import timezone
from .ai_providers import any_configured
from .models import AssistantMonth, AssistantCall

RESERVE = 550  # ceil(3000 * .10 + 500 * .50) micro USD
LOG = logging.getLogger(__name__)


def fx():
    value = os.getenv("MINI_ASSISTANT_KRW_PER_USD", "1400")
    return (
        int(value)
        if value.isdecimal() and len(value) <= 5 and int(value) >= 1000
        else 0
    )


def enabled(user):
    return bool(
        fx()
        and any_configured()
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
        "available": enabled(user) and (spent + RESERVE) * fx() <= 25000 * 10**6,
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
    call = AssistantCall.objects.create(
        day=day, member=user, request_id=request_id, micro_usd=RESERVE
    )
    month.micro_usd += RESERVE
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


@transaction.atomic
def settle(call, usage, provider="openai", release=False):
    """Settle one reservation.

    OpenAI keeps the existing token price. Any other provider is unpaid: the
    hold is returned and the row records who served the call at zero cost.
    `release` is an unpaid total failure (OpenAI was not called), so the hold
    is returned instead of staying uncertain. A failed OpenAI attempt still
    keeps the hold, matching the previous single-provider accounting.
    """
    month = AssistantMonth.objects.select_for_update().get(pk=call.day.replace(day=1))
    current = AssistantCall.objects.select_for_update().get(pk=call.pk)
    if current.status != "reserved":
        return
    if release:
        _refund(month, current)
        month.save()
        current.provider = ""
        current.status = "released"
        current.save()
        return
    if provider != "openai":
        _refund(month, current)
        if _valid_usage(usage):
            current.input_tokens = usage["input_tokens"]
            current.output_tokens = usage["output_tokens"]
        month.save()
        current.provider = provider
        current.status = "settled"
        current.save()
        return
    if not _valid_usage(usage):
        current.status = "uncertain"
    else:
        current.input_tokens = usage["input_tokens"]
        current.output_tokens = usage["output_tokens"]
        actual = (current.input_tokens + 5 * current.output_tokens + 9) // 10
        month.micro_usd += actual - current.micro_usd
        month.save()
        current.micro_usd = actual
        current.provider = "openai"
        current.status = "settled"
    current.save()

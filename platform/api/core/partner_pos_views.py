import hashlib
import hmac
import json
from datetime import datetime, timezone as dt_timezone

from django.db import transaction
from django.db.models import Sum
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .models import PartnerFinancialEntry, PartnerPayment, PartnerPosIntegration, PartnerWorkOrder
from .workshop_assignment import lock_shop


MAX_EVENT_BYTES = 16 * 1024


def _event_time(event, field):
    # Legacy senders omit the timestamp. Never replace an invalid timestamp with now.
    if field not in event:
        return timezone.now()
    raw = event[field]
    if not isinstance(raw, str) or len(raw) < 16 or raw[10] not in ("T", " "):
        raise ValueError(field)
    stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if timezone.is_naive(stamp):
        stamp = timezone.make_aware(stamp, timezone.get_default_timezone())
    stamp = stamp.astimezone(dt_timezone.utc)
    if stamp > timezone.now() or stamp.year < 2:
        raise ValueError(field)
    return stamp


def _approval_conflict(order, event, previous_pos_total):
    if order.status != PartnerWorkOrder.Status.COMPLETED:
        return "정비 완료된 작업만 수납할 수 있습니다. 작업 상태를 확인하세요."
    if order.booking_id:
        booking = order.booking
        if booking.partner_id != order.partner_id or booking.status in ("cancelled", "rejected"):
            return "취소·거절됐거나 업체가 다른 예약입니다. 원거래를 확인하세요."
        settlement = getattr(booking, "prepaid_settlement", None)
        if settlement or hasattr(booking, "oil_order"):
            # The app-paid line is stored separately. final_total_krw is only the shop's extras.
            if (not settlement or settlement.partner_id != order.partner_id
                    or settlement.state not in ("due", "received")
                    or event.get("extra_only") is not True or not order.final_total_krw):
                return "선결제 금액은 현장 수납에서 제외합니다. 확정된 추가 작업분만 extra_only=true로 보내세요."
    amount = event["amount_krw"]
    if previous_pos_total > order.paid_amount_krw or amount > order.final_total_krw - order.paid_amount_krw:
        return "미수 잔액이 부족하거나 수납 내역이 일치하지 않습니다. 기존 수납을 대조하세요."
    # A manual receipt has no POS ID. Do not silently book an indistinguishable
    # second tender even on a partially paid job with enough room left.
    manual = order.paid_amount_krw - previous_pos_total
    if manual >= amount and event.get("separate_payment") is not True:
        method = "card" if event["method"] == "easy_pay" else event["method"]
        recorded = PartnerFinancialEntry.objects.posted().filter(
            partner_id=order.partner_id, work_order=order, workshop_receipt__isnull=False,
            kind=PartnerFinancialEntry.Kind.INCOME,
        )
        unitemized = manual - (recorded.aggregate(total=Sum("amount_krw"))["total"] or 0)
        if (recorded.filter(amount_krw=amount, payment_method=method).exists()
                or (unitemized == amount and order.payment_method in ("", method, event["method"]))):
            return "같은 금액의 수기 수납이 있습니다. 별개 결제인지 확인한 뒤 대조하세요."
    return None


@csrf_exempt
@require_POST
def partner_pos_event(request):
    """Receive normalized POS payment events; this does not initiate card charges."""
    if len(request.body) > MAX_EVENT_BYTES:
        return JsonResponse({"detail": "요청 크기가 너무 큽니다."}, status=413)
    authorization = request.headers.get("Authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return JsonResponse({"detail": "인증 토큰이 필요합니다."}, status=401)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    integration = PartnerPosIntegration.objects.filter(token_hash=token_hash, is_active=True).select_related("partner").first()
    if not integration or not hmac.compare_digest(integration.token_hash, token_hash):
        return JsonResponse({"detail": "유효하지 않은 POS 연동 토큰입니다."}, status=401)
    if request.content_type != "application/json":
        return JsonResponse({"detail": "application/json 요청만 지원합니다."}, status=415)
    try:
        event = json.loads(request.body)
    except (TypeError, ValueError):
        return JsonResponse({"detail": "JSON 형식을 확인해 주세요."}, status=400)
    if not isinstance(event, dict):
        return JsonResponse({"detail": "JSON 객체가 필요합니다."}, status=400)

    raw_id = event.get("event_id")
    transaction_id = str(raw_id).strip() if type(raw_id) in (str, int) else ""
    work_order_id = event.get("work_order_id")
    event_status = event.get("status")
    if (not transaction_id or len(transaction_id) > 120 or "\x00" in transaction_id
            or not str(work_order_id).isascii() or not str(work_order_id).isdigit()
            or len(str(work_order_id)) > 19 or not 0 < int(work_order_id) <= 2**63 - 1):
        return JsonResponse({"detail": "event_id와 work_order_id가 필요합니다."}, status=400)
    if event_status not in ("approved", "cancelled"):
        return JsonResponse({"detail": "status는 approved 또는 cancelled여야 합니다."}, status=400)

    with transaction.atomic():
        # Same ordering as manual receipts and close/reopen. Recheck token after waiting.
        lock_shop(integration.partner_id)
        integration = PartnerPosIntegration.objects.select_for_update().filter(
            pk=integration.pk, partner_id=integration.partner_id, token_hash=token_hash, is_active=True
        ).first()
        if not integration:
            return JsonResponse({"detail": "유효하지 않은 POS 연동 토큰입니다."}, status=401)
        order = PartnerWorkOrder.objects.select_for_update().filter(
            pk=work_order_id, partner_id=integration.partner_id
        ).first()
        if not order:
            return JsonResponse({"detail": "작업을 찾을 수 없습니다."}, status=404)
        existing = PartnerPayment.objects.select_for_update().filter(
            partner_id=integration.partner_id,
            provider_transaction_id=transaction_id,
        ).first()
        previous_pos_total = PartnerPayment.objects.filter(
            work_order=order, status=PartnerPayment.Status.APPROVED
        ).aggregate(total=Sum("amount_krw"))["total"] or 0
        if event_status == "approved":
            method = event.get("method")
            amount = event.get("amount_krw")
            if method not in PartnerPayment.Method.values or type(amount) is not int or amount <= 0:
                return JsonResponse({"detail": "method 또는 amount_krw 값이 올바르지 않습니다."}, status=400)
            if existing:
                if existing.work_order_id != order.pk or existing.amount_krw != amount or existing.method != method:
                    return JsonResponse({"detail": "이미 처리된 거래와 내용이 다릅니다."}, status=409)
                integration.last_received_at = timezone.now()
                integration.save(update_fields=("last_received_at", "updated_at"))
                return JsonResponse({"ok": True, "duplicate": True, "payment_id": existing.pk})
            conflict = _approval_conflict(order, event, previous_pos_total)
            if conflict:
                return JsonResponse({"detail": conflict}, status=409)
            try:
                paid_at = _event_time(event, "paid_at")
            except (ValueError, OverflowError):
                return JsonResponse({"detail": "paid_at은 현재까지의 ISO-8601 일시여야 합니다."}, status=400)
            payment = PartnerPayment.objects.create(
                partner_id=integration.partner_id,
                work_order=order,
                provider_name=integration.provider_name or "POS",
                provider_transaction_id=transaction_id,
                method=method,
                amount_krw=amount,
                approval_code=str(event.get("approval_code", ""))[:80],
                paid_at=paid_at,
            )
        else:
            if not existing or existing.work_order_id != order.pk:
                return JsonResponse({"detail": "취소할 승인 거래를 찾을 수 없습니다."}, status=404)
            # This normalized receiver currently supports full cancellation only.
            # Never silently turn an explicit partial refund into a full refund.
            for amount_key in ("amount_krw", "cancelled_amount_krw"):
                if amount_key in event and (type(event[amount_key]) is not int or event[amount_key] != existing.amount_krw):
                    return JsonResponse({"detail": "부분 취소는 현재 지원하지 않습니다. 전체 승인 금액과 일치하는 취소만 처리할 수 있습니다."}, status=400)
            if existing.status == PartnerPayment.Status.CANCELLED:
                integration.last_received_at = timezone.now()
                integration.save(update_fields=("last_received_at", "updated_at"))
                return JsonResponse({"ok": True, "duplicate": True, "payment_id": existing.pk})
            try:
                cancelled_at = _event_time(event, "cancelled_at")
            except (ValueError, OverflowError):
                return JsonResponse({"detail": "cancelled_at은 현재까지의 ISO-8601 일시여야 합니다."}, status=400)
            if cancelled_at < existing.paid_at:
                return JsonResponse({"detail": "취소 일시는 승인 일시보다 빠를 수 없습니다."}, status=400)
            existing.status = PartnerPayment.Status.CANCELLED
            existing.cancelled_at = cancelled_at
            existing.cancelled_amount_krw = existing.amount_krw
            existing.save(update_fields=("status", "cancelled_at", "cancelled_amount_krw"))
            payment = existing

        # Keep payments entered manually in the work order while syncing POS totals.
        manual_paid_amount = max(0, order.paid_amount_krw - previous_pos_total)
        totals = PartnerPayment.objects.filter(
            work_order=order, status=PartnerPayment.Status.APPROVED
        ).aggregate(total=Sum("amount_krw"))
        new_pos_total = totals["total"] or 0
        order.paid_amount_krw = manual_paid_amount + new_pos_total
        methods = list(PartnerPayment.objects.filter(
            work_order=order, status=PartnerPayment.Status.APPROVED
        ).values_list("method", flat=True).distinct()[:2])
        if not order.paid_amount_krw:
            order.payment_method = ""
        elif manual_paid_amount == 0:
            order.payment_method = methods[0] if len(methods) == 1 else ""
        order.save(update_fields=("paid_amount_krw", "payment_method", "updated_at"))
        integration.last_received_at = timezone.now()
        integration.save(update_fields=("last_received_at", "updated_at"))
        from .partner_accounting import refresh_daily_close_expected
        affected_days = {timezone.localtime(payment.paid_at).date()}
        if payment.cancelled_at:
            affected_days.add(timezone.localtime(payment.cancelled_at).date())
        for affected_day in sorted(affected_days):
            refresh_daily_close_expected(integration.partner_id, affected_day)
        return JsonResponse({"ok": True, "duplicate": False, "payment_id": payment.pk, "paid_amount_krw": order.paid_amount_krw})

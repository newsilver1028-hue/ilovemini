"""Operator reconciliation. All PortOne requests are read-only. No money moves here."""
import re

import requests
from django.contrib import messages
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from . import oil_checkout
from .models import OilOrder, OilSettlementCheck as Check, PartnerBooking, PartnerPackageSettlement as Entry


SALT = "oil.settlement.confirm.v1"
A = Check.Action


def _choices(order, booking, entry, cancelled, recorded):
    if not oil_checkout.matches_order(order, booking, entry):
        return [], "주문·예약·업체·공임·필터비 연결을 확인하세요. 자동으로 수정하지 않습니다."
    if cancelled is None:
        return [], "결제·취소 처리 중이거나 금액 또는 결제 정보가 다릅니다. 포트원에서 확인하세요."
    highest = order.settlement_checks.aggregate(highest=Max("cancelled_krw"))["highest"] or 0
    if cancelled < highest:
        return [], "기록된 취소 누계보다 적습니다. 포트원 거래내역을 다시 확인하세요."
    complete = booking.status == "completed" and entry.completed_at
    before = (booking.status == "confirmed" and not entry.completed_at
              and not entry.received_at and not recorded)
    if order.status == "review" and entry.state == "review":
        if before and order.price - cancelled < entry.total:
            return [], "결제 잔액이 약정 정산액보다 작습니다. 작업 전에 업체와 계약 조건을 확인하세요."
        if complete or before:
            actions = [A.KEEP]
            if complete and cancelled == order.price and not (entry.received_at or recorded):
                actions.append(A.WAIVE)
            return actions, ""
    if recorded:
        return [], "이미 실지급을 대조했습니다. 같은 주문에 다시 송금하지 마세요."
    if (complete and order.status in ("paid", "cancelled")
            and ((entry.state == "due" and not entry.received_at)
                 or (entry.state == "received" and entry.received_at))):
        if cancelled and not order.settlement_checks.filter(
                action=A.KEEP, settlement=entry, cancelled_krw=cancelled).exists():
            return [], "취소된 거래의 정산 유지 근거가 없습니다."
        if (order.status == "cancelled") != (cancelled == order.price):
            return [], "결제 상태가 바뀌었습니다. 포트원 거래내역을 다시 확인하세요."
        return [A.PAID], ""
    return [], "작업 완료와 정산 상태를 확인하세요. 현재는 추가로 대조할 항목이 없습니다."


def _save(request, order, entry, status, cancelled, actions):
    post = request.POST
    action = post.get("action")
    reason = post.get("reason", "").strip()
    if action not in actions:
        return "허용되지 않는 처리입니다."
    if post.get("verified") != "on" or not reason or len(reason) > 300:
        return "확인 항목과 처리 근거(1~300자)를 입력하세요."
    if post.get("net") != str(order.price - cancelled):
        return "취소 후 결제 잔액이 포트원 조회와 다릅니다."
    bank_reference = None
    if action == A.PAID:
        if post.get("transferred") != str(entry.total):
            return "실제 이체액이 약정 정산액과 다릅니다. 저장하지 않았습니다."
        bank_reference = re.sub(r"[ -]", "", post.get("bank_reference", "")).upper()
        if not re.fullmatch(r"[A-Z0-9]{6,80}", bank_reference):
            return "이체 거래번호를 확인하세요. 영문·숫자 6~80자로 입력하세요."
    else:
        if action == A.WAIVE and post.get("no_debt") != "on":
            return "미송금 사실과 업체의 정산 면제 합의가 모두 필요합니다."
        if action == A.WAIVE:
            entry.state = "void"
        elif entry.received_at:
            entry.state = "received"
        else:
            entry.state = "due" if entry.completed_at else "open"
        entry.updated_by = request.user
        entry.save(update_fields=["state", "updated_by"])
        order.status = "cancelled" if cancelled == order.price else "paid"
        order.save(update_fields=["status"])
    Check.objects.create(order=order, settlement=entry, actor=request.user, action=action,
                         payment_status=status, cancelled_krw=cancelled,
                         settlement_krw=0 if action == A.WAIVE else entry.total,
                         reason=reason, bank_reference=bank_reference)
    return None


@require_http_methods(["GET", "POST"])
def review_view(request, order_id, site):
    if not request.user.is_superuser:
        raise PermissionDenied
    order = get_object_or_404(OilOrder, pk=order_id)
    context = {**site.each_context(request), "opts": OilOrder._meta,
               "title": "결제·환불 및 실지급 대조", "order": order}
    if request.method == "POST":
        preview = request.POST.get("action") == "check"
        if not preview:
            try:
                prior = signing.loads(request.POST.get("token", ""), salt=SALT, max_age=600)
            except signing.BadSignature:
                return HttpResponse("검토 시간이 지났습니다. 포트원 내역을 다시 조회하세요.", status=409)
            if prior[:2] != [request.user.pk, order.pk]:
                raise PermissionDenied
        if not oil_checkout.configured():
            return HttpResponse("포트원 설정을 확인하세요. 대조하지 않았습니다.", status=503)
        try:
            # Keep the network call outside database locks. Never trust posted payment amounts.
            payment = oil_checkout.fetch_payment(order.reference)
            if not isinstance(payment, dict) or not isinstance(payment.get("status"), str):
                raise ValueError
            if not isinstance(payment.get("amount"), dict) or not isinstance(payment.get("channel"), dict):
                raise ValueError
            if payment.get("id") != order.reference:
                raise ValueError
            oil_checkout.reconcile(order.reference, payment)
        except (requests.RequestException, ValueError):
            return HttpResponse("포트원에서 이 주문을 확인하지 못했습니다. 다시 조회하세요.", status=503)
        with transaction.atomic():
            order = OilOrder.objects.select_for_update().get(pk=order.pk)
            booking = PartnerBooking.objects.select_for_update().filter(pk=order.booking_id).first()
            entry = Entry.objects.select_for_update().filter(booking=booking).first() if booking else None
            recorded = order.settlement_checks.filter(action=A.PAID).first()
            cancelled = oil_checkout.verified_cancellation(order, payment)
            actions, warning = _choices(order, booking, entry, cancelled, recorded)
            context.update(order=order, warning=warning, actions=actions, cancelled=cancelled,
                           net=order.price - cancelled if cancelled is not None else None,
                           provider_status=payment["status"])
            if actions:
                last = order.settlement_checks.order_by("-pk").values_list("pk", flat=True).first()
                state = [request.user.pk, order.pk, order.reference, order.status, order.partner_id,
                         order.price, booking.pk, booking.status, entry.pk, entry.state, entry.labor,
                         entry.filters, payment["status"], cancelled, last]
                if preview:
                    context["token"] = signing.dumps(state, salt=SALT)
                else:
                    if prior != state:
                        return HttpResponse("검토 중 내역이 변경됐습니다. 다시 조회하세요.", status=409)
                    try:
                        with transaction.atomic():
                            error = _save(request, order, entry, payment["status"], cancelled, actions)
                    except IntegrityError:
                        return HttpResponse("이미 대조한 주문 또는 거래번호입니다. 재송금하지 마세요.", status=409)
                    if error:
                        return HttpResponse(error, status=400)
                    messages.success(request, "대조 결과를 기록했습니다. 실제 송금이나 환불은 실행되지 않았습니다.")
                    return redirect(request.path)
            elif not preview:
                return HttpResponse(warning, status=409)
    entry = Entry.objects.filter(booking_id=order.booking_id).first() if order.booking_id else None
    if oil_checkout.matches_order(order, order.booking, entry):
        context["entry"] = entry
    context["history"] = order.settlement_checks.select_related("actor").order_by("-pk")
    context["paid_out"] = order.settlement_checks.filter(action=A.PAID).first()
    return render(request, "admin/core/oilorder/review.html", context)

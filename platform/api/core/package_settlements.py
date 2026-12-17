from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Exists, F, OuterRef
from .operations_metrics import balances
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from .models import OilSettlementCheck, Partner, PartnerBooking, PartnerPackageSettlement as Entry
from .oil_checkout import matches_order
from .prepaid_records import finish_prepaid
from .workshop_assignment import lock_shop


def _invalid_booking_link(row, booking):
    if booking is None:
        return row.booking_id is not None or row.reference.startswith("um-")
    return row.booking_id != booking.pk or row.partner_id != booking.partner_id


@require_http_methods(["GET", "POST"])
def settlement_view(request, site):
    from .partner_admin import staff_partners
    shops = Partner.objects.filter(pk__in=staff_partners(request, booking=True))
    if not shops.exists():
        raise PermissionDenied
    # Use the same evidence for the form and for a direct POST. A check for
    # another order, an old agreed amount, or an empty bank id is insufficient.
    proof = OilSettlementCheck.objects.filter(
        settlement_id=OuterRef("pk"), action=OilSettlementCheck.Action.PAID,
        order__booking_id=OuterRef("booking_id"), order__partner_id=OuterRef("partner_id"),
        order__reference=OuterRef("reference"), order__labor=OuterRef("labor"),
        order__filters=OuterRef("filters"), settlement_krw=F("order__labor")+F("order__filters"),
        bank_reference__regex=r"^[A-Z0-9]{6,80}$",
    )
    rows = Entry.objects.filter(partner__in=shops).annotate(transfer_checked=Exists(proof))
    S = Entry.State
    if request.method == "POST":
        action = request.POST.get("action")
        key = request.POST.get("id","")
        if not key.isdecimal() or len(key)>18:
            return HttpResponse(status=400)
        with transaction.atomic():
            snapshot = get_object_or_404(rows, pk=key)
            lock_shop(snapshot.partner_id)
            linked = snapshot.booking_id
            booking = get_object_or_404(PartnerBooking.objects.select_for_update(),pk=linked,partner__in=shops) if linked else None
            row = get_object_or_404(rows.select_for_update(),pk=key)
            if row.partner_id != snapshot.partner_id or _invalid_booking_link(row, booking):
                return HttpResponse("예약 연결을 확인할 수 없습니다. 본사에 주문번호를 알려 주세요.", status=409)
            if booking:
                booking.prepaid_settlement = row
                order = getattr(booking, "oil_order", None)
                if order and (not matches_order(order, booking, row) or order.status not in ("paid", "cancelled")):
                    return HttpResponse("결제 또는 약정 금액이 보류 중입니다. 본사에 확인해 주세요.", status=409)
            allowed = {(S.OPEN,S.DUE),(S.DUE,S.RECEIVED)}
            if not row.reference.startswith("um-") and not linked:
                allowed.add((S.OPEN,S.VOID))
            if (row.state,action) not in allowed:
                return HttpResponse("상태를 새로고침해 주세요.",status=409)
            if action == S.DUE:
                if booking:
                    if booking.status != "confirmed":
                        return HttpResponse("예약 상태를 확인하세요.",status=409)
                    from .booking_schedule import check_linked_completion
                    try:
                        check_linked_completion(booking, "completed")
                    except ValidationError as exc:
                        return HttpResponse(exc.messages[0], status=409)
                    booking.status = "completed"
                    booking.save(update_fields=["status","updated_at"])
                    finish_prepaid(request, booking)
                    from .push import send_booking_status_notification
                    transaction.on_commit(lambda: send_booking_status_notification(booking), robust=True)
                row.completed_at = booking.prepaid_settlement.completed_at if booking else timezone.now()
            if action == S.RECEIVED:
                if (row.received_at or not row.completed_at
                        or (booking and booking.status != "completed")):
                    return HttpResponse("완료와 입금 상태를 다시 확인하세요.", status=409)
                if request.POST.get("verified") != "on":
                    return HttpResponse("입금액을 확인하세요.",status=400)
                if not row.transfer_checked:
                    return HttpResponse("본사 실지급 대조가 필요합니다. 입금 대기 상태를 유지합니다.", status=409)
                if request.POST.get("received_amount") != str(row.total):
                    return HttpResponse("본사 지급액과 입금액이 다릅니다. 다시 확인하세요.", status=400)
                row.received_at = timezone.now()
            row.state = action
            row.updated_by = request.user
            row.save()
        return redirect(request.path)
    totals = balances(rows)
    state = request.GET.get("state","")
    if state in S.values:
        rows = rows.filter(state=state)
    ordering = ("-pk",)
    if state == "open":
        ordering = ("booking__scheduled_at", "pk")
    elif state == "due":
        ordering = ("completed_at", "pk")
    page = Paginator(rows.select_related("partner","booking","booking__vehicle","booking__work_order").order_by(*ordering),30).get_page(request.GET.get("page"))
    for row in page:
        row.invalid_booking_link = _invalid_booking_link(row, row.booking)
        job = getattr(row.booking, "work_order", None)
        if row.completed_at and job and job.partner_id == row.partner_id and not row.invalid_booking_link:
            row.record_status = "차계부 발급 완료" if job.verified_entry_id else "정비기록 인증 대기"
    request.current_app = site.name
    return render(request,"core/package_settlements.html",{
        **site.each_context(request),"title":"오일·필터 선결제 정산",**totals,
        "states":S.choices,"state":state if state in S.values else "",
        "page":page,
    })


@require_http_methods(["GET"])
def upcoming(request):
    from .partner_admin import staff_partners
    from django.http import JsonResponse
    shops = staff_partners(request, booking=True)
    if not shops.exists():
        raise PermissionDenied
    rows = Entry.objects.filter(partner_id__in=shops)
    now = timezone.now()
    latest = rows.filter(state="open", booking__scheduled_at__gte=now, booking__partner_id=F("partner_id")).select_related(
        "booking","partner").order_by("booking__scheduled_at","pk")[:5]
    return JsonResponse({**balances(rows),"recent":[
        {"shop":str(row.partner),"time":timezone.localtime(row.booking.scheduled_at).strftime("%m.%d %H:%M"),
         "name":row.booking.service_type,"total":row.total,"booking":row.booking_id}
        for row in latest]})

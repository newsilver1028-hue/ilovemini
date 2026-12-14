from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from .models import Partner, PartnerBooking, PartnerPackageSettlement as Entry


@require_http_methods(["GET", "POST"])
def settlement_view(request, site):
    from .partner_admin import staff_partners
    shops = Partner.objects.filter(pk__in=staff_partners(request, booking=True))
    if not shops.exists():
        raise PermissionDenied
    rows = Entry.objects.filter(partner__in=shops)
    S = Entry.State
    if request.method == "POST":
        action = request.POST.get("action")
        key = request.POST.get("id","")
        if not key.isdecimal() or len(key)>18:
            return HttpResponse(status=400)
        with transaction.atomic():
            linked = get_object_or_404(rows,pk=key).booking_id
            booking = get_object_or_404(PartnerBooking.objects.select_for_update(),pk=linked,partner__in=shops) if linked else None
            row = get_object_or_404(rows.select_for_update(),pk=key)
            allowed = {(S.OPEN,S.DUE),(S.DUE,S.RECEIVED)}
            if not row.reference.startswith("um-") and not linked:
                allowed.add((S.OPEN,S.VOID))
            if (row.state,action) not in allowed:
                return HttpResponse("상태를 새로고침해 주세요.",status=409)
            if action == S.DUE:
                if booking:
                    if booking.status != "confirmed":
                        return HttpResponse("예약 상태를 확인하세요.",status=409)
                    booking.status = "completed"
                    booking.save(update_fields=["status","updated_at"])
                row.completed_at = timezone.now()
            if action == S.RECEIVED:
                if request.POST.get("verified") != "on":
                    return HttpResponse("입금액을 확인하세요.",status=400)
                row.received_at = timezone.now()
            row.state = action
            row.updated_by = request.user
            row.save()
        return redirect(request.path)
    due = rows.filter(state=S.DUE).aggregate(amount=Sum("labor")+Sum("filters"))["amount"] or 0
    expected = rows.filter(state=S.OPEN).aggregate(amount=Sum("labor")+Sum("filters"))["amount"] or 0
    state = request.GET.get("state","")
    if state in S.values:
        rows = rows.filter(state=state)
    request.current_app = site.name
    return render(request,"core/package_settlements.html",{
        **site.each_context(request),"title":"오일·필터 선결제 정산","due":due,"expected":expected,
        "states":S.choices,"state":state if state in S.values else "",
        "page":Paginator(rows.select_related("partner","booking","booking__vehicle").order_by("-pk"),30).get_page(request.GET.get("page"))
    })


@require_http_methods(["GET"])
def upcoming(request):
    from .partner_admin import staff_partners
    from django.http import JsonResponse
    shops = staff_partners(request, booking=True)
    if not shops.exists():
        raise PermissionDenied
    rows = Entry.objects.filter(partner_id__in=shops,state="open")
    total = rows.aggregate(amount=Sum("labor")+Sum("filters"))["amount"] or 0
    latest = rows.filter(booking__isnull=False).select_related("booking","partner").order_by("-pk")[:3]
    return JsonResponse({"expected":total,"recent":[
        {"shop":str(row.partner),"time":timezone.localtime(row.booking.scheduled_at).strftime("%m.%d %H:%M"),
         "name":row.booking.service_type,"total":row.total,"booking":row.booking_id}
        for row in latest]})

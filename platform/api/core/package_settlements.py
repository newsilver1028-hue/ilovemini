from django import forms
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from .models import Partner, PartnerPackageSettlement as Entry


class EntryForm(forms.Form):
    partner = forms.ModelChoiceField(Partner.objects.none(), label="업체")
    reference = forms.RegexField(r"^[A-Za-z0-9_-]+\Z", max_length=64, label="판매처 주문번호",
                                 help_text="영문·숫자·하이픈·밑줄만 입력하세요. 고객 정보는 제외하세요.")
    labor = forms.IntegerField(min_value=1, max_value=10000000, label="약정 공임(원)")
    filters = forms.IntegerField(min_value=0, max_value=10000000, initial=0, label="업체 제공 필터비(원)")
    confirmed = forms.BooleanField(label="판매처에서 오일·필터 교환 선결제와 주문번호를 확인했습니다.")


@require_http_methods(["GET", "POST"])
def settlement_view(request, site):
    from .partner_admin import staff_partners
    shops = Partner.objects.filter(pk__in=staff_partners(request, booking=True))
    if not shops.exists():
        raise PermissionDenied
    rows = Entry.objects.filter(partner__in=shops)
    form = EntryForm(request.POST if request.method == "POST" else None)
    form.fields["partner"].queryset = shops
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "add":
            if form.is_valid():
                data = form.cleaned_data
                _, created = Entry.objects.get_or_create(
                    partner=data["partner"], reference=data["reference"],
                    defaults=dict(labor=data["labor"], filters=data["filters"], updated_by=request.user))
                if created:
                    return redirect(request.path)
                form.add_error("reference", "이미 등록한 주문번호입니다. 취소 내역도 확인하세요.")
        else:
            S = Entry.State
            with transaction.atomic():
                row = get_object_or_404(rows.select_for_update(), pk=request.POST.get("id", "")) if request.POST.get("id","").isdecimal() else None
                if not row or (row.state, action) not in {(S.OPEN, S.DUE), (S.OPEN, S.VOID), (S.DUE, S.RECEIVED)}:
                    return HttpResponse("상태를 확인하고 새로고침해 주세요.", status=409)
                if action == S.DUE:
                    row.completed_at = timezone.now()
                if action == S.RECEIVED:
                    if request.POST.get("verified") != "on":
                        return HttpResponse("입금액을 먼저 확인하세요.", status=400)
                    row.received_at = timezone.now()
                row.state = action
                row.updated_by = request.user
                row.save()
            return redirect(request.path)
    due = rows.filter(state=Entry.State.DUE).aggregate(amount=Sum("labor") + Sum("filters"))["amount"] or 0
    state = request.GET.get("state", "")
    if state in Entry.State.values:
        rows = rows.filter(state=state)
    request.current_app = site.name
    return render(request, "core/package_settlements.html", {
        **site.each_context(request), "title": "오일·필터 선결제 정산", "form": form, "due": due,
        "states": Entry.State.choices, "state": state if state in Entry.State.values else "",
        "page": Paginator(rows.select_related("partner").order_by("-pk"), 30).get_page(request.GET.get("page"))
    })

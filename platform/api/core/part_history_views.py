"""Read-only lookup of parts recorded on a shop's work orders."""
import re

from django import forms
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import F, Q, Value
from django.db.models.functions import Coalesce, Replace
from django.shortcuts import render
from django.views.decorators.http import require_GET

from .models import Partner, PartnerPart, PartnerWorkOrder, PartnerWorkOrderLine
from .workshop_views import ACTIVE_WORK


class PartHistoryFilter(forms.Form):
    part = forms.IntegerField(required=False, min_value=1, max_value=2**63-1, widget=forms.HiddenInput)
    q = forms.CharField(
        label="부품명·품번·관리번호", required=False, max_length=160,
        widget=forms.TextInput(attrs={"placeholder": "직접 입력한 내역도 검색"}),
    )
    plate = forms.CharField(
        label="차량번호", required=False, max_length=24,
        widget=forms.TextInput(attrs={"placeholder": "전체 또는 끝 4자리"}),
    )
    partner = forms.ChoiceField(label="업체", required=False)
    status = forms.ChoiceField(label="작업 상태", choices=(
        ("completed", "정비 완료"), ("active", "진행 중"), ("all", "전체 · 취소 제외"),
    ))
    source = forms.ChoiceField(label="등록 구분", choices=(
        ("all", "전체"), ("stock", "재고 연결"), ("manual", "직접 입력"),
    ))
    start = forms.DateField(label="시작일", required=False, widget=forms.DateInput(
        format="%Y-%m-%d", attrs={"type": "date"},
    ))
    end = forms.DateField(label="종료일", required=False, widget=forms.DateInput(
        format="%Y-%m-%d", attrs={"type": "date"},
    ))

    def clean(self):
        data = super().clean()
        if data.get("start") and data.get("end") and data["start"] > data["end"]:
            self.add_error("end", "시작일과 같거나 이후 날짜를 선택해 주세요.")
        return data


def _compact(field):
    return Replace(Replace(field, Value(" "), Value("")), Value("-"), Value(""))


def _history(shop_ids, data):
    # A malformed foreign key must never bring another shop's catalogue into a result.
    rows = PartnerWorkOrderLine.objects.filter(
        Q(part__isnull=True) | Q(part__partner_id=F("work_order__partner_id")),
        work_order__partner_id__in=shop_ids,
        kind__in=(PartnerWorkOrderLine.Kind.PART, PartnerWorkOrderLine.Kind.OTHER),
    ).exclude(work_order__status=PartnerWorkOrder.Status.CANCELLED)
    if data["part"]:
        rows = rows.filter(part_id=data["part"])
    if data["partner"]:
        rows = rows.filter(work_order__partner_id=data["partner"])
    if data["status"] == "completed":
        rows = rows.filter(work_order__status=PartnerWorkOrder.Status.COMPLETED)
    elif data["status"] == "active":
        rows = rows.filter(work_order__status__in=ACTIVE_WORK)
    if data["source"] != "all":
        rows = rows.filter(part__isnull=data["source"] == "manual")
    rows = rows.annotate(work_date=Coalesce("work_order__completed_at", "work_order__created_at"))
    if data["start"]:
        rows = rows.filter(work_date__date__gte=data["start"])
    if data["end"]:
        rows = rows.filter(work_date__date__lte=data["end"])
    if data["q"]:
        needle = re.sub(r"[\s-]", "", data["q"]) or data["q"]
        rows = rows.alias(
            item=_compact("description"), part_name=_compact("part__name"),
            number=_compact("part__part_number"), code=_compact("part__sku"),
        ).filter(
            Q(item__icontains=needle) | Q(part_name__icontains=needle)
            | Q(number__icontains=needle) | Q(code__icontains=needle)
        )
    if data["plate"]:
        plate = re.sub(r"[\s-]", "", data["plate"]) or data["plate"]
        rows = rows.alias(plate=_compact("work_order__plate_number")).filter(plate__icontains=plate)
    return rows.select_related("work_order", "part").only(
        "description", "kind", "quantity", "unit", "unit_price_krw",
        "part__name", "part__part_number", "part__sku", "part__unit",
        "work_order__partner_id", "work_order__plate_number", "work_order__vehicle_model",
        "work_order__status", "work_order__created_at", "work_order__completed_at",
    ).order_by("-work_date", "-work_order_id", "sort_order", "pk")


@require_GET
def part_history(request):
    from .partner_admin import partner_admin_site, staff_partners

    shops = Partner.objects.filter(pk__in=staff_partners(request, booking=True)).only(
        "name", "branch_label"
    )
    labels = {shop.pk: str(shop) for shop in shops}
    if not labels:
        raise PermissionDenied
    params = request.GET.copy()
    params.setdefault("status", "completed")
    params.setdefault("source", "all")
    form = PartHistoryFilter(params)
    form.fields["partner"].choices = [("", "담당 업체 전체"), *labels.items()]
    page = selected_part = None
    if form.is_valid() and form.cleaned_data["part"]:
        selected_part = PartnerPart.objects.filter(
            pk=form.cleaned_data["part"], partner_id__in=labels.keys()
        ).first()
        if not selected_part:
            form.add_error("part", "담당 업체에 등록된 부품을 선택해 주세요.")
    if form.is_valid():
        rows = _history(labels.keys(), form.cleaned_data)
        page = Paginator(rows, 30).get_page(request.GET.get("page"))
        for row in page:
            row.shop_name = labels[row.work_order.partner_id]
    request.current_app = partner_admin_site.name
    return render(request, "core/part_history.html", {
        **partner_admin_site.each_context(request), "selected_part": selected_part, "title": "부품별 정비 이력",
        "filters": form, "page": page,
    })

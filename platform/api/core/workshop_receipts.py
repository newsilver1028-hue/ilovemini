"""Post-completion collections. No calls to payment providers."""
import re
from datetime import timedelta
from uuid import uuid4

from django import forms
from django.contrib import messages
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import BigIntegerField, Case, Count, F, Max, Min, Q, Sum, Value, When
from django.db.models.functions import Coalesce, Replace
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from .models import Partner, PartnerFinancialEntry as Entry, PartnerWorkOrder as Order, WorkshopReceipt
from .partner_accounting import closed_days
from .workshop_assignment import lock_shop

SALT = "workshop.manual-collection.v1"


class CollectionForm(forms.Form):
    amount = forms.IntegerField(min_value=1, max_value=2147483647)
    method = forms.ChoiceField(choices=Entry.Method.choices)
    note = forms.CharField(max_length=160, required=False)
    verified = forms.BooleanField()


def _key(value):
    if not re.fullmatch("[1-9][0-9]{0,17}", value):
        raise Http404
    return int(value)


def _token(user, order, receipt=None):
    return signing.dumps([user.pk, order.pk, order.updated_at.isoformat(),
                          receipt.pk if receipt else None, str(uuid4())], salt=SALT)


@transaction.atomic
def _record(request, shops):
    data = request.POST
    try:
        actor, pk, version, cancel_id, nonce = signing.loads(data.get("token", ""), salt=SALT, max_age=1800)
    except signing.BadSignature:
        raise PermissionDenied("화면을 새로 열고 다시 확인해 주세요.")
    if actor != request.user.pk:
        raise PermissionDenied
    # Serialize day closure, collections and POS in the same shop -> order sequence.
    partner_id = get_object_or_404(Order.objects.only("partner_id"), pk=pk, partner_id__in=shops).partner_id
    lock_shop(partner_id)
    order = get_object_or_404(Order.objects.select_for_update(), pk=pk, partner_id=partner_id, partner_id__in=shops,
                              status=Order.Status.COMPLETED)
    if order.updated_at.isoformat() != version or WorkshopReceipt.objects.filter(operation_id=nonce).exists():
        return pk, "작업 또는 수납 내역이 이미 변경됐습니다. 최신 잔액을 확인해 주세요."
    if cancel_id:
        receipt = get_object_or_404(WorkshopReceipt.objects.select_for_update(),
            pk=cancel_id, entry__work_order=order, entry__partner_id=order.partner_id,
            entry__kind=Entry.Kind.INCOME)
        reason = data.get("reason", "").strip()
        if data.get("action") != "void" or not reason or len(reason) > 160 or data.get("verified") != "on":
            return pk, "취소 사유(1~160자)를 입력하고 기록 취소를 확인해 주세요."
        if receipt.voided_at or receipt.entry.amount_krw > order.paid_amount_krw:
            return pk, "이미 취소되었거나 잔액을 다시 확인해야 하는 기록입니다."
        if closed_days(partner_id).filter(business_date=receipt.entry.occurred_at).exists():
            return pk, "이미 마감한 입금입니다. 일일 매출 마감에서 원래 입금일을 다시 열어 주세요."
        receipt.voided_by = request.user
        receipt.voided_at = timezone.now()
        receipt.void_reason = reason
        receipt.save(update_fields=["voided_by", "voided_at", "void_reason"])
        order.paid_amount_krw -= receipt.entry.amount_krw
    else:
        form = CollectionForm(data)
        if data.get("action") != "record" or not form.is_valid():
            return pk, "수납액, 수단, 실제 입금 확인을 모두 입력해 주세요."
        if order.booking_id and hasattr(order.booking, "prepaid_settlement") and data.get("extra_only") != "on":
            return pk, "선결제 항목은 제외하고 별도 추가 작업분만 등록하세요."
        amount = form.cleaned_data["amount"]
        if amount > order.final_total_krw - order.paid_amount_krw:
            return pk, "미수 잔액을 초과할 수 없습니다."
        day = timezone.localdate()
        if closed_days(partner_id).filter(business_date=day).exists():
            return pk, "오늘 영업일은 이미 마감했습니다. 일일 매출 마감에서 다시 열어 주세요."
        order.paid_amount_krw += amount
        entry = Entry.objects.create(
            partner_id=order.partner_id, work_order=order, kind=Entry.Kind.INCOME, occurred_at=day,
            category="정비 미수 회수", amount_krw=amount, payment_method=form.cleaned_data["method"],
            counterparty=order.customer_name, note=form.cleaned_data["note"], created_by=request.user,
        )
        WorkshopReceipt.objects.create(entry=entry, operation_id=nonce,
            balance_after=order.final_total_krw - order.paid_amount_krw)
    # Keep historical payment methods and POS events intact. Each new payment
    # has its own method in the cashbook, including mixed-tender jobs.
    order.save(update_fields=["paid_amount_krw", "updated_at"])
    return pk, None


def _accounts(rows):
    # Never merge unrelated drivers just because a name or phone matches.
    return rows.annotate(
        account_kind=Case(
            When(customer__partner_id=F("partner_id"), then=Value("customer")),
            When(booking__partner_id=F("partner_id"), booking__customer_id__isnull=False, then=Value("member")),
            default=Value("order")),
        account_id=Case(
            When(customer__partner_id=F("partner_id"), then=F("customer_id")),
            When(booking__partner_id=F("partner_id"), booking__customer_id__isnull=False, then=F("booking__customer_id")),
            default=F("pk"), output_field=BigIntegerField()),
        finished=Coalesce("completed_at", "created_at"),
        outstanding=F("final_total_krw") - F("paid_amount_krw"),
    )


def _history(rows):
    return WorkshopReceipt.objects.filter(entry__work_order__in=rows,
        entry__partner_id=F("entry__work_order__partner_id")).select_related(
            "entry__work_order", "entry__partner", "entry__created_by", "voided_by").defer(
            "entry__partner__storefront_photo_data", "entry__partner__representative_photo_data"
        ).order_by("-pk")


@require_http_methods(["GET", "POST"])
def receivables(request):
    from .partner_admin import partner_admin_site, staff_partners
    request.current_app = partner_admin_site.name
    shops = staff_partners(request, booking=True)
    if not shops.exists() and not request.user.is_superuser:
        raise PermissionDenied
    if request.method == "POST":
        pk, error = _record(request, shops)
        if error:
            messages.error(request, error)
        else:
            messages.success(request, "수납 기록을 취소했습니다." if request.POST.get("action") == "void"
                             else "작업 수납액과 입금 장부에 함께 기록했습니다.")
        return redirect(reverse("partner_admin:workshop-receivables") + f"?order={pk}")

    ctx = {**partner_admin_site.each_context(request), "title": "고객별 미수 · 수납",
           "opts": Order._meta, "today": timezone.localdate(), "methods": Entry.Method.choices}
    rows = Order.objects.filter(partner_id__in=shops, status=Order.Status.COMPLETED).defer(
        "partner__storefront_photo_data", "partner__representative_photo_data"
    )
    if "order" in request.GET:
        order = get_object_or_404(rows.select_related("partner", "booking__prepaid_settlement"),
                                  pk=_key(request.GET["order"]))
        events = _history(rows.filter(pk=order.pk))
        details = Paginator(events, 20).get_page(request.GET.get("page"))
        days = {ctx["today"], *(event.entry.occurred_at for event in details)}
        closes = dict(closed_days(order.partner_id).filter(business_date__in=days).values_list("business_date", "pk"))
        ctx["today_close_id"] = closes.get(ctx["today"])
        for event in details:
            event.close_id = closes.get(event.entry.occurred_at)
            if not event.voided_at and not event.close_id:
                event.token = _token(request.user, order, event)
        prior = Entry.objects.filter(work_order=order, partner_id=order.partner_id,
                                     kind=Entry.Kind.INCOME, workshop_receipt__isnull=True)
        ctx.update(order=order, balance=max(0, order.final_total_krw-order.paid_amount_krw),
                   token=_token(request.user, order), page=details, previous=prior.aggregate(
                       total=Sum("amount_krw", default=0))["total"],
                   prepaid=bool(order.booking_id and hasattr(order.booking, "prepaid_settlement")))
    else:
        shop = request.GET.get("shop", "")
        query = request.GET.get("q", "").strip()[:100]
        age = request.GET.get("age", "")
        mode = request.GET.get("mode", "customers")
        if shop:
            rows = rows.filter(partner_id=_key(shop))
        rows = _accounts(rows)
        if "account" in request.GET:
            anchor = get_object_or_404(rows, pk=_key(request.GET["account"]))
            rows = rows.filter(partner_id=anchor.partner_id, account_kind=anchor.account_kind,
                               account_id=anchor.account_id)
            ctx["anchor"] = anchor
            mode = "orders"
        if query:
            match = Q(customer_name__icontains=query) | Q(plate_number__icontains=query) | Q(contact_phone__icontains=query)
            digits = re.sub(r"[ -]", "", query)
            if digits.isdecimal():
                rows = rows.alias(phone_key=Replace(Replace("contact_phone", Value("-"), Value("")), Value(" "), Value("")))
                match |= Q(phone_key__contains=digits)
            order_id = re.fullmatch(r"(?:#|WO-(?:[0-9]{6}-)?)?([0-9]{1,18})", query, flags=re.I)
            if order_id:
                match |= Q(pk=int(order_id[1]))
            rows = rows.filter(match)
        if mode == "history":
            data = _history(rows)
        else:
            rows = rows.filter(outstanding__gt=0)
            if age in ("30", "60", "90"):
                rows = rows.filter(finished__date__lte=ctx["today"] - timedelta(days=int(age)))
            ctx["total"] = rows.aggregate(total=Sum("outstanding", default=0))["total"]
            if mode == "orders":
                data = rows.select_related("partner").order_by("finished", "pk")
            else:
                mode = "customers"
                data = rows.values("partner_id", "partner__name", "partner__branch_label",
                                   "account_kind", "account_id").annotate(
                    first=Min("finished"), amount=Sum("outstanding"), jobs=Count("pk"),
                    example=Max("pk")).order_by("first", "example")
        page = Paginator(data, 25).get_page(request.GET.get("page"))
        if mode == "customers":
            examples = rows.in_bulk(row["example"] for row in page)
            for row in page:
                row["owner"] = examples.get(row["example"])
                row["days"] = (ctx["today"] - timezone.localdate(row["first"])).days
        elif mode == "orders":
            for row in page:
                row.days = (ctx["today"] - timezone.localdate(row.finished)).days
        ctx.update(page=page, mode=mode, shops=Partner.objects.filter(pk__in=shops).only("name", "branch_label").order_by("name"),
                   shop=shop, query=query, age=age, ages=("30","60","90"))
    return render(request, "core/workshop_receivables.html", ctx)

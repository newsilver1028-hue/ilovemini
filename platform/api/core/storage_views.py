"""Partner inventory transfers and two-step physical inventory counts."""
import uuid
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from .models import Partner, PartnerPart, PartnerStockMovement
from .workshop_storage import (
    MAX_STOCK, PRIMARY, PartnerWarehouse, WarehouseEvent, WarehouseStock, allocated_quantities,
)


class StockAction(forms.Form):
    kind = forms.ChoiceField(choices=WarehouseEvent.Kind.choices)
    source = forms.TypedChoiceField(coerce=int)
    destination = forms.TypedChoiceField(coerce=int, required=False, empty_value=None)
    quantity = forms.IntegerField(min_value=0, max_value=MAX_STOCK, widget=forms.NumberInput(
        attrs={"inputmode": "numeric", "placeholder": "수량 입력"},
    ))
    note = forms.CharField(max_length=160, required=False)

    def __init__(self, warehouses, *args, **kwargs):
        super().__init__(*args, **kwargs)
        choices = [(key, row["name"]) for key, row in warehouses.items()]
        self.fields["source"].choices = choices
        self.fields["destination"].choices = [("", "도착 창고 선택"), *choices]


def _number(raw):
    if not raw or len(raw) > 18 or not raw.isascii() or not raw.isdigit():
        raise Http404
    return int(raw)


def _balances(shop, part):
    places = {0: {"name": PRIMARY, "quantity": part.stock_quantity}}
    for site in shop.warehouses.all():
        places[site.pk] = {"name": site.name, "quantity": 0}
    for site, amount in part.warehouse_stock.values_list("warehouse_id", "quantity"):
        if site not in places:
            raise PermissionDenied
        places[site]["quantity"] = amount
        places[0]["quantity"] -= amount
    return places


def _version(part):
    # Also reject a count when net quantity is unchanged after intervening work.
    last_event = part.warehouse_events.order_by("-pk").values_list("pk", flat=True).first()
    last_stock = part.movements.order_by("-pk").values_list("pk", flat=True).first()
    return f"{part.pk}.{part.stock_quantity}.{last_event}.{last_stock}"


def _preview(part, places, values):
    source, destination = values["source"], values["destination"]
    before, amount = places[source]["quantity"], values["quantity"]
    after, incoming, total = amount, None, part.stock_quantity
    if places[0]["quantity"] < 0:
        raise ValidationError("창고 재고 합계가 매장 총재고보다 많습니다. 관리자에게 확인해 주세요.")
    if values["kind"] == WarehouseEvent.Kind.MOVE:
        if destination is None or destination == source:
            raise ValidationError("출발 창고와 다른 도착 창고를 선택해 주세요.")
        if amount < 1 or amount > before:
            raise ValidationError(f"이동 수량은 1 이상 출발 창고 재고({before:,}) 이하여야 합니다.")
        after = before - amount
        incoming = places[destination]["quantity"] + amount
    else:
        destination = None
        total += after - before
        if total > MAX_STOCK:
            raise ValidationError("조정 후 매장 총재고가 허용 범위를 초과합니다.")
    return {
        "kind": values["kind"], "source": source, "destination": destination,
        "before": before, "after": after, "destination_after": incoming, "total": total,
        "note": values["note"],
    }


def _apply(part, change, operation_id, user):
    # Caller locks the shop's part row before reading balances and recalculates
    # all quantities under that lock. An internal transfer is not a shop issue.
    source, destination = change["source"], change["destination"]
    for site, amount in ((source, change["after"]), (destination, change["destination_after"])):
        if site:
            WarehouseStock.objects.update_or_create(
                warehouse_id=site, part=part, defaults={"quantity": amount},
            )
    adjustment = None
    delta = change["total"] - part.stock_quantity
    if delta:
        part.stock_quantity = change["total"]
        part.save(update_fields=["stock_quantity", "updated_at"])
        adjustment = PartnerStockMovement.objects.create(
            partner_id=part.partner_id, part=part, created_by=user, quantity=abs(delta),
            direction=PartnerStockMovement.Direction.IN if delta > 0 else PartnerStockMovement.Direction.OUT,
            reason=PartnerStockMovement.Reason.ADJUSTMENT, balance_after=part.stock_quantity,
            note=f"창고 실사 · {change['source_name']} · {change['note']}".rstrip(" ·"),
        )
    WarehouseEvent.objects.create(
        operation_id=operation_id, part=part, created_by=user, kind=change["kind"],
        source_id=source or None, destination_id=destination or None,
        before=change["before"], after=change["after"], destination_after=change["destination_after"],
        total_after=part.stock_quantity, adjustment=adjustment, note=change["note"],
    )


@transaction.atomic
def _operate(request, shop, part_id, context):
    part = get_object_or_404(
        PartnerPart.objects.select_for_update(), pk=part_id, partner=shop, is_active=True,
    )
    places = _balances(shop, part)
    version = _version(part)
    confirm = request.POST.get("action") == "confirm"
    salt = f"partner-stock:{request.user.pk}:{shop.pk}:{part.pk}"
    if confirm:
        try:
            pending = signing.loads(request.POST.get("token", ""), salt=salt, max_age=900)
        except signing.BadSignature:
            raise ValidationError("확인 시간이 지났거나 유효하지 않은 요청입니다. 다시 검토해 주세요.")
        if part.warehouse_events.filter(operation_id=pending["id"]).exists():
            return "이미 반영한 내역입니다. 수량은 다시 변경하지 않았습니다."
        data = pending["data"]
    else:
        data = request.POST.dict()
    if version != data.get("version"):
        raise ValidationError("다른 작업으로 재고가 변경되었습니다. 현재 수량을 확인하고 다시 입력해 주세요.")
    form = StockAction(places, data)
    context["form"] = form
    if not form.is_valid():
        raise ValidationError("입력한 창고와 수량을 확인해 주세요.")
    change = _preview(part, places, form.cleaned_data)
    change["source_name"] = places[change["source"]]["name"]
    if change["destination"] is not None:
        change["destination_name"] = places[change["destination"]]["name"]
    if confirm:
        _apply(part, change, pending["id"], request.user)
        return "재고 이동이 완료되었습니다." if change["kind"] == "move" else "실사 내역을 기록했습니다."
    context["preview"] = {**change, "delta": change["after"] - change["before"],
                          "quantity": form.cleaned_data["quantity"]}
    payload = {name: data.get(name, "") for name in (*form.fields, "version")}
    context["token"] = signing.dumps({"id": str(uuid.uuid4()), "data": payload}, salt=salt)
    return None


@require_http_methods(["GET", "POST"])
def workshop_storage(request):
    from .partner_admin import partner_admin_site, staff_partners

    shops = Partner.objects.filter(pk__in=staff_partners(request, booking=True), is_active=True).only("name", "branch_label")
    args = request.POST if request.method == "POST" else request.GET
    shop = get_object_or_404(shops, pk=_number(args["partner"])) if "partner" in args else shops.first()
    if not shop or (request.method == "POST" and not args.get("partner")):
        raise PermissionDenied
    context = {**partner_admin_site.each_context(request), "title": "창고 재고 이동·실사",
               "shops": shops, "shop": shop}
    query = args.get("q", "").strip()[:80]
    part_id = _number(args["part"]) if args.get("part") else None
    params = {"partner": shop.pk, "q": query, "page": args.get("page", "1")[:8]}
    if request.method == "POST":
        try:
            action = args.get("action")
            if action == "create":
                name = " ".join(args.get("name", "").split())
                if not name or len(name) > 60 or name.replace(" ", "") == PRIMARY:
                    raise ValidationError("기본창고 외에 추가할 창고 이름을 60자 이내로 입력해 주세요.")
                try:
                    with transaction.atomic():
                        PartnerWarehouse.objects.create(partner=shop, name=name)
                except IntegrityError:
                    raise ValidationError("같은 이름의 창고가 이미 있습니다.")
                result = "창고를 등록했습니다."
            elif action in ("preview", "confirm") and part_id:
                result = _operate(request, shop, part_id, context)
            else:
                raise ValidationError("부품과 작업 종류를 확인해 주세요.")
            if result:
                messages.success(request, result)
                if part_id:
                    params["part"] = part_id
                return redirect(f"{request.path}?{urlencode(params)}#inventory-action")
        except ValidationError as error:
            context["problem"] = error.messages[0]

    parts = PartnerPart.objects.filter(partner=shop, is_active=True)
    matches = parts.filter(Q(name__icontains=query) | Q(sku__icontains=query) | Q(part_number__icontains=query))
    page = Paginator(matches, 15).get_page(params["page"])
    rows = list(page)
    allocated = allocated_quantities([row.pk for row in rows])
    for row in rows:
        row.available = row.stock_quantity - allocated.get(row.pk, 0)
    part = get_object_or_404(parts, pk=part_id) if part_id else next(iter(rows), None)
    history = WarehouseEvent.objects.filter(part__partner=shop)
    if part:
        # Read the version first. A concurrent transfer can leave the total
        # unchanged but must still invalidate any previously displayed count.
        version = _version(part)
        places = _balances(shop, part)
        history = history.filter(part=part)
        context.update({"part": part, "places": places, "version": version})
        context.setdefault("form", StockAction(places, initial={"kind": "move" if len(places) > 1 else "count"}))
    context.update({"page": page, "rows": rows, "q": query,
                    "events": history.select_related("part", "source", "destination", "created_by")[:30]})
    request.current_app = partner_admin_site.name
    return render(request, "core/workshop_storage.html", context)

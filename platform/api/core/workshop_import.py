"""Tenant-scoped CSV preview and commit. Never cache contact details in session or HTML tokens."""
import csv
import hashlib
import io
import re
from dataclasses import dataclass, field

from django.contrib import messages
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from .models import Partner, PartnerCustomer, PartnerPart, PartnerStockMovement, PartnerVehicle
from .workshop_intake import desk_context, scope, selected_shop

COLUMNS = {
    "customers": ["고객명", "연락처", "차량번호", "제조사", "차종", "연식", "주행거리 km"],
    "parts": ["관리번호", "부품번호", "부품명", "제조사", "단위", "위치", "매입단가", "판매단가", "현재고", "재주문 기준"],
}
SALT = "workshop.import.v1"


def number(row, key, default=0):
    raw = row[key]
    if not raw:
        return default
    if not re.fullmatch(r"[0-9]{1,10}", raw) or int(raw) > 2147483647:
        raise ValueError(f"{key} 항목에 쉼표 없는 정수를 입력하세요.")
    return int(raw)


def phone_key(value):
    return re.sub(r"[()\s.-]", "", value)


def plate_key(value):
    return "".join(value.split()).upper()


@dataclass
class Batch:
    customers: list = field(default_factory=list)
    vehicles: list = field(default_factory=list)
    parts: list = field(default_factory=list)

    @property
    def summary(self):
        return f"고객 {len(self.customers)}명 · 차량 {len(self.vehicles)}대 · 부품 {len(self.parts)}종"

    def apply(self, actor):
        PartnerCustomer.objects.bulk_create(self.customers)
        PartnerVehicle.objects.bulk_create(self.vehicles)
        PartnerPart.objects.bulk_create(self.parts)
        PartnerStockMovement.objects.bulk_create([
            PartnerStockMovement(partner=part.partner, part=part, direction="in", quantity=part.stock_quantity,
                                 balance_after=part.stock_quantity, reason="adjustment", note="자료 이관 · 초기 실사",
                                 created_by=actor) for part in self.parts if part.stock_quantity
        ])


def parse_batch(shop, kind, raw):
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeError:
        try:
            text = raw.decode("cp949")
        except UnicodeError:
            raise ValueError("CSV 파일을 UTF-8로 저장해 주세요.") from None
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    columns = COLUMNS[kind]
    if next(reader, None) != columns:
        raise ValueError("양식의 첫 행과 열 순서를 그대로 유지하세요.")
    batch = Batch()
    contacts, plates, codes = {}, set(), set()
    if kind == "customers":
        for c in PartnerCustomer.objects.filter(partner=shop).only("name", "phone", "is_active"):
            key = phone_key(c.phone)
            contacts[key] = c if key not in contacts and c.is_active else None
        plates.update(plate_key(p) for p in PartnerVehicle.objects.filter(partner=shop).values_list("plate_number", flat=True))
    else:
        codes.update(s.strip().casefold() for s in PartnerPart.objects.filter(partner=shop).values_list("sku", flat=True))
    for index, values in enumerate(reader, 2):
        if index > 1001:
            raise ValueError("한 번에 1,000행까지 가져올 수 있습니다.")
        if not any(v.strip() for v in values):
            continue
        try:
            if len(values) != len(columns):
                raise ValueError("열 수가 양식과 다릅니다.")
            row = dict(zip(columns, [v.strip() for v in values]))
            if any(re.search(r"[\x00-\x1f]|^[=+@-]", v) for v in row.values()):
                raise ValueError("제어문자나 수식으로 시작하는 값을 확인하세요.")
            if kind == "parts":
                code = row["관리번호"].casefold()
                if not code or code in codes:
                    raise ValueError("관리번호가 비어 있거나 중복됩니다.")
                if not row["현재고"]:
                    raise ValueError("실사 수량을 입력하세요. 재고가 없으면 0입니다.")
                part = PartnerPart(partner=shop, sku=row["관리번호"], part_number=row["부품번호"], name=row["부품명"],
                                   maker=row["제조사"], unit=row["단위"] or "개", location=row["위치"],
                                   purchase_price_krw=number(row, "매입단가"), sale_price_krw=number(row, "판매단가"),
                                   stock_quantity=number(row, "현재고"), reorder_level=number(row, "재주문 기준"))
                part.clean_fields(exclude=["partner"])
                batch.parts.append(part)
                codes.add(code)
                continue
            key = phone_key(row["연락처"])
            if not row["고객명"] or not re.fullmatch(r"0[0-9]{8,11}", key):
                raise ValueError("고객명과 0으로 시작하는 연락처를 확인하세요.")
            if key not in contacts:
                customer = PartnerCustomer(partner=shop, name=row["고객명"], phone=row["연락처"])
                customer.clean_fields(exclude=["partner"])
                batch.customers.append(customer)
                contacts[key] = customer
            customer = contacts[key]
            if not customer or customer.name != row["고객명"]:
                raise ValueError("연락처가 다른 고객과 겹치거나 비활성 상태입니다.")
            plate = plate_key(row["차량번호"])
            if not plate:
                if any(row[k] for k in columns[3:]):
                    raise ValueError("차량 정보가 있으면 차량번호도 필요합니다.")
                continue
            if plate in plates:
                raise ValueError("이미 등록됐거나 파일에서 중복된 차량번호입니다.")
            vehicle = PartnerVehicle(partner=shop, customer=customer, plate_number=plate,
                                     manufacturer=row["제조사"], model_name=row["차종"],
                                     model_year=number(row, "연식", None),
                                     current_odometer_km=number(row, "주행거리 km", None))
            if vehicle.model_year is not None and not 1886 <= vehicle.model_year <= 9999:
                raise ValueError("연식을 네 자리로 입력하세요.")
            vehicle.clean_fields(exclude=["partner", "customer"])
            batch.vehicles.append(vehicle)
            plates.add(plate)
        except ValidationError as exc:
            raise ValueError(f"{index}행 · 입력값 확인 필요 · " + ", ".join(exc.messages[:2])) from None
        except ValueError as exc:
            raise ValueError(f"{index}행 · {exc}") from None
    if not any([batch.customers, batch.vehicles, batch.parts]):
        raise ValueError("새로 등록할 자료가 없습니다.")
    return batch


@require_http_methods(["GET", "POST"])
def import_data(request):
    ids = scope(request)
    shop = selected_shop(request, ids, request.GET.get("shop", ""))
    kind = request.GET.get("kind", "customers")
    if kind not in COLUMNS:
        raise Http404
    if request.method == "GET" and "template" in request.GET:
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="ilovemini-{kind}.csv"'
        response.write("\ufeff")
        csv.writer(response).writerow(COLUMNS[kind])
        return response
    context = {**desk_context(request, "자료 이관"), "shop": shop, "kind": kind}
    if request.method == "POST":
        try:
            file = request.FILES.get("file")
            if not file or file.size > 2 * 1024 * 1024:
                raise ValueError("2MB 이하의 CSV 파일을 선택하세요.")
            raw = file.read()
            confirm = request.POST.get("token", "")
            with transaction.atomic():
                if confirm:
                    shop = Partner.objects.select_for_update().get(pk=shop.pk, is_active=True, pk__in=scope(request))
                batch = parse_batch(shop, kind, raw)
                snapshot = [shop.pk, request.user.pk, kind, hashlib.sha256(raw).hexdigest(), batch.summary]
                if confirm:
                    if signing.loads(confirm, salt=SALT, max_age=600) != snapshot:
                        raise ValueError("검토한 파일이나 매장 정보가 달라졌습니다. 다시 검토하세요.")
                    batch.apply(request.user)
                else:
                    context.update(token=signing.dumps(snapshot, salt=SALT), preview=batch.summary)
            if confirm:
                messages.success(request, f"{shop.name} · {batch.summary} 등록했습니다.")
                return redirect("partner_admin:setup")
        except Partner.DoesNotExist:
            raise Http404
        except (IntegrityError, signing.BadSignature):
            context["error"] = "검토 시간이 지났거나 중복 자료가 있습니다. 등록하지 않았습니다."
        except csv.Error:
            context["error"] = "CSV 형식이나 열 구분을 확인하세요."
        except ValueError as exc:
            context["error"] = str(exc)
    return render(request, "core/workshop_import.html", context)

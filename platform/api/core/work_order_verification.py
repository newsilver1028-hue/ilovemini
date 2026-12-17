"""Bind a walk-in to a member vehicle and certify a closed job once."""
import re

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from .integrity import ledger_record_hash
from .models import LedgerEntry, PartnerBooking, PartnerWorkOrder, Vehicle, VehicleOwnership
from .partner_admin import partner_admin_site, staff_partners
from .prepaid_records import prepaid_item
from .vehicle_identity import normalize_plate_number


def walk_in_ownership(request, partner_id, code, plate):
    if partner_id not in staff_partners(request, records=True):
        raise ValidationError("이 업체의 인증 정비기록 담당자만 차량 QR을 연결할 수 있습니다.")
    qr = re.fullmatch(
        r"ilovemini://vehicle/([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})", code.strip(), re.I
    )
    if not qr:
        raise ValidationError("회원 앱의 차량 QR을 다시 스캔해 주세요.")
    try:
        plate = normalize_plate_number(plate)
    except ValueError as error:
        raise ValidationError(str(error))
    vehicle = Vehicle.objects.select_for_update().filter(
        status="active", public_id=qr[1], plate_number=plate,
    ).first()
    if vehicle:
        ownership = VehicleOwnership.objects.select_for_update().filter(
            vehicle=vehicle, ended_at__isnull=True, user__is_active=True,
        ).first()
        if ownership:
            return ownership
    raise ValidationError("회원 차량 QR과 실물 번호판, 현재 차량 등록 상태를 확인해 주세요.")


def check_walk_in(form, data, partner):
    raw = form.request.POST.get("vehicle_qr", "").strip()
    order = form.instance
    if not raw and not order.intake_ownership_id:
        return
    if data.get("booking"):
        raise ValidationError("앱 예약은 예약 차량으로 연결됩니다. 현장 방문 QR을 함께 사용할 수 없습니다.")
    local_plate = getattr(data.get("partner_vehicle"), "plate_number", "")
    plate = data.get("plate_number") or local_plate
    vehicle = order.vehicle
    if order.intake_ownership_id:
        if raw:
            raise ValidationError("이미 연결한 차량 QR은 변경할 수 없습니다.")
        if not plate:
            plate = order.vehicle.plate_number if order.vehicle else ""
        try:
            matches = order.vehicle and normalize_plate_number(plate) == order.vehicle.plate_number
        except ValueError:
            matches = False
        if not matches:
            raise ValidationError("이미 연결한 차량과 번호판이 다릅니다. 접수 차량을 확인해 주세요.")
    else:
        ownership = walk_in_ownership(form.request, partner.pk, raw, plate)
        vehicle = ownership.vehicle
        # An invalid line form must not render an unsaved QR as already linked.
        form.walk_in_ownership = ownership
    if local_plate and re.sub(r"[\s-]+", "", local_plate).upper() != vehicle.plate_number:
        raise ValidationError("업체 차량대장의 번호판과 회원 차량 QR이 다릅니다.")
    data["plate_number"] = vehicle.plate_number
    data["vehicle_model"] = data.get("vehicle_model") or vehicle.model_name


def _eligible_vehicle(order):
    if not order.vehicle_id:
        raise ValidationError("회원 차량이 연결되지 않았습니다. 인증 담당자가 실물 번호판과 회원 차량 QR을 확인해 주세요.")
    vehicle = Vehicle.objects.select_for_update().filter(pk=order.vehicle_id, status="active").first()
    if not vehicle:
        raise ValidationError("현재 사용 중인 차량만 정비기록을 발급할 수 있습니다.")
    plate = re.sub(r"[\s-]+", "", order.plate_number).upper()
    if plate and plate != re.sub(r"[\s-]+", "", vehicle.plate_number).upper():
        raise ValidationError("접수 차량번호와 등록 차량번호가 달라 인증을 중단했습니다.")
    ownership = VehicleOwnership.objects.select_for_update().filter(
        vehicle=vehicle, user__is_active=True, ended_at__isnull=True, started_at__lte=order.completed_at,
    )
    if order.booking_id:
        booking = order.booking
        if (booking.partner_id != order.partner_id or booking.vehicle_id != vehicle.pk
                or booking.status not in (PartnerBooking.Status.CONFIRMED, PartnerBooking.Status.COMPLETED)):
            raise ValidationError("작업지시와 연결된 예약 및 차량을 확인해 주세요.")
        ownership = ownership.filter(user_id=booking.customer_id)
    else:
        if not plate or not order.intake_ownership_id:
            raise ValidationError("현장 방문 차량은 실물 번호판과 회원 차량 QR을 먼저 확인해 주세요.")
        ownership = ownership.filter(pk=order.intake_ownership_id)
    if not ownership.exists():
        raise ValidationError("정비 완료 당시의 회원 차량 등록이 종료되었거나 확인되지 않아 발급하지 않았습니다.")
    return vehicle


@transaction.atomic
def issue_record(request, order_id, *, code=""):
    # The order is also locked for normal completion. Serialise manual retries
    # on the very same row and never repeat stock, settlement or push actions.
    order = PartnerWorkOrder.objects.select_for_update().get(pk=order_id)
    if order.partner_id not in staff_partners(request, records=True):
        raise PermissionDenied
    if order.status != PartnerWorkOrder.Status.COMPLETED or not order.completed_at:
        raise ValidationError("정비 완료된 작업만 인증할 수 있습니다.")
    if order.verified_entry_id:
        raise ValidationError("이미 발급된 작업입니다.")
    if code:
        if order.booking_id or order.intake_ownership_id:
            raise ValidationError("이미 연결된 차량을 다른 QR로 변경할 수 없습니다.")
        ownership = walk_in_ownership(request, order.partner_id, code, order.plate_number)
        if order.vehicle_id and order.vehicle_id != ownership.vehicle_id:
            raise ValidationError("작업지시의 차량과 다른 QR입니다.")
        order.vehicle_id = ownership.vehicle_id
        order.intake_ownership = ownership
    vehicle = _eligible_vehicle(order)
    from .workshop_approval import validate_approval
    lines = list(order.lines.all())
    validate_approval(order, lines)
    description = f"작업지시 #{order.pk} 정비 완료"
    if LedgerEntry.objects.filter(
        vehicle=vehicle, partner_id=order.partner_id, source=LedgerEntry.Source.PARTNER,
        kind=LedgerEntry.Kind.SERVICE, description=description, corrects__isnull=True,
    ).exists():
        raise ValidationError("이미 해당 작업번호로 발급된 인증 정비기록이 있습니다.")
    items = [{"name": line.description, "amount_krw": line.amount_krw} for line in lines]
    if not items:
        items = [
            {"name": item["title"], "amount_krw": item["amount_krw"]}
            for item in order.items
            if isinstance(item, dict) and isinstance(item.get("title"), str)
            and type(item.get("amount_krw")) is int and item["amount_krw"] >= 0
        ]
    total = order.final_total_krw
    method = order.payment_method
    if order.booking_id:
        package = prepaid_item(order.booking)
        if package:
            # Workshop totals contain local extras only. The app ledger has
            # one combined record and never includes the shop settlement.
            if total and not items:
                items.append({"name": "추가 정비", "amount_krw": total})
            items.insert(0, package)
            method = LedgerEntry.PaymentMethod.MIXED if total else LedgerEntry.PaymentMethod.CARD
            total += package["amount_krw"]
            if total > 2_147_483_647:
                raise ValidationError("선결제와 추가 정비 금액 합계가 저장 가능한 범위를 넘었습니다.")
    entry = LedgerEntry.objects.create(
        vehicle=vehicle, kind=LedgerEntry.Kind.SERVICE, entry_date=timezone.localdate(order.completed_at),
        odometer_km=order.odometer_km, amount_krw=total,
        gross_amount_krw=total, payment_method=method,
        description=description, line_items=items, source=LedgerEntry.Source.PARTNER,
        partner_id=order.partner_id, verified_by=request.user, verified_at=timezone.now(),
    )
    entry.record_hash = ledger_record_hash(entry)
    entry.save(update_fields=["record_hash"])
    PartnerWorkOrder.objects.filter(pk=order.pk).update(
        verified_entry=entry, vehicle_id=order.vehicle_id, intake_ownership_id=order.intake_ownership_id)
    return entry


@require_http_methods(["GET", "POST"])
def pending_records(request):
    scope = staff_partners(request, records=True)
    if not scope.exists():
        raise PermissionDenied
    rows = PartnerWorkOrder.objects.filter(
        partner_id__in=scope, status=PartnerWorkOrder.Status.COMPLETED, completed_at__isnull=False,
    ).filter(
        Q(booking__status="completed", booking__partner_id=F("partner_id"),
          booking__vehicle_id=F("vehicle_id"), vehicle_id__isnull=False)
        | (Q(booking__isnull=True) & ~Q(plate_number=""))
    )
    if request.method == "POST":
        raw = request.POST.get("order", "")
        if not re.fullmatch(r"[0-9]{1,18}", raw):
            raise Http404
        order = get_object_or_404(rows, pk=raw)
        try:
            if request.POST.get("confirm") != "yes":
                raise ValidationError("차량과 정비 내역을 확인한 후 인증해 주세요.")
            issue_record(request, order.pk, code=request.POST.get("vehicle_qr", "").strip())
        except ValidationError as error:
            messages.error(request, error.messages[0])
        else:
            messages.success(request, f"작업지시 #{order.pk} 인증 정비기록을 발급했습니다.")
        return redirect("partner_admin:workorder-verifications")
    rows = rows.filter(verified_entry__isnull=True).select_related(
        "partner", "booking__oil_order", "booking__prepaid_settlement",
    ).prefetch_related(
        "lines").order_by("-completed_at", "-pk")
    query = request.GET.get("q", "").strip()[:48]
    if query:
        matches = Q(plate_number__icontains=query) | Q(partner__name__icontains=query)
        if re.fullmatch(r"[0-9]{1,18}", query):
            matches |= Q(pk=int(query))
        rows = rows.filter(matches)
    request.current_app = partner_admin_site.name
    page = Paginator(rows, 20).get_page(request.GET.get("page"))
    for job in page:
        job.record_total = job.final_total_krw
        if job.booking_id:
            try:
                job.prepaid_item = prepaid_item(job.booking)
            except ValidationError as exc:
                job.prepaid_warning = exc.messages[0]
            else:
                if job.prepaid_item:
                    job.record_total += job.prepaid_item["amount_krw"]
    return render(request, "core/work_order_verification.html", {
        **partner_admin_site.each_context(request), "title": "정비기록 인증 대기",
        "page": page, "query": query,
    })

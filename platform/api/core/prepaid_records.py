"""Bridge an app-paid exchange to the existing workshop verification queue."""
import logging

from django.core.exceptions import ValidationError

from .models import OilSettlementCheck, PartnerPackageSettlement, PartnerWorkOrder
from .oil_checkout import matches_order

log = logging.getLogger(__name__)


def check_prepaid(booking):
    """Call after locking the booking, before completing the booking or the work order."""
    settlement = getattr(booking, "prepaid_settlement", None)
    order = getattr(booking, "oil_order", None)
    if not settlement and not order:
        return
    if settlement and settlement.state in ("review", "void"):
        raise ValidationError("정산이 보류되거나 취소된 예약입니다. 결제 상태를 먼저 확인하세요.")
    if (not settlement or settlement.partner_id != booking.partner_id
            or (not order and settlement.reference.startswith("um-"))):
        raise ValidationError("예약과 선결제 주문 연결을 확인할 수 없습니다. 본사에 문의하세요.")
    if not order:  # Historical non-UM rows have no customer payment to infer.
        return
    if (order.status != "paid" or not matches_order(order, booking, settlement)
            or not order.vehicle_id or order.vehicle_id != booking.vehicle_id
            or not order.customer_id or order.customer_id != booking.customer_id):
        raise ValidationError("선결제 주문의 상태·업체·차량·예약자·약정 금액을 먼저 확인하세요.")
    if booking.status == "confirmed" and (
            settlement.state != "open" or settlement.completed_at or settlement.received_at):
        raise ValidationError("이미 처리된 선결제 정산입니다. 예약과 정산 내역을 확인하세요.")
    return order


def prepaid_item(booking):
    """Only the net customer payment belongs on the app ledger, never the shop payout."""
    order = check_prepaid(booking)
    if not order:
        return None
    cancelled = order.settlement_checks.filter(
        action=OilSettlementCheck.Action.KEEP, settlement_id=booking.prepaid_settlement.pk,
    ).order_by("-pk").values_list("cancelled_krw", flat=True).first() or 0
    if cancelled >= order.price:
        raise ValidationError("취소된 선결제 금액을 확인하세요.")
    return {"name": f"{order.name} · 앱 선결제", "amount_krw": order.price - cancelled}


def finish_prepaid(request, booking):
    """Complete under the caller's booking lock, after the settlement signal ran.

    A linked job already follows the work-order path. Quick completion creates
    one *zero local charge* job so a booking-only employee cannot issue an
    authenticated record, and a verifier can retry from the normal queue.
    """
    from .partner_admin import staff_partners
    from .work_order_verification import issue_record

    settlement = PartnerPackageSettlement.objects.filter(booking=booking).first()
    if not settlement:
        return
    booking.prepaid_settlement = settlement  # Drop the pre-save cached 'open' state.
    order = check_prepaid(booking)
    if not order:
        return
    job, created = PartnerWorkOrder.objects.get_or_create(
        booking=booking,
        defaults=dict(
            partner_id=booking.partner_id, vehicle_id=booking.vehicle_id,
            plate_number=booking.vehicle.plate_number, vehicle_model=booking.vehicle.model_name,
            assigned_resource_id=booking.assigned_resource_id,
            status=PartnerWorkOrder.Status.COMPLETED, completed_at=settlement.completed_at,
            created_by=request.user, work_notes=f"{order.name} · 앱 선결제 (현장 수납 없음)",
        ),
    )
    if created and job.partner_id in staff_partners(request, records=True):
        try:
            issue_record(request, job.pk)
        except ValidationError:
            # Ownership may have changed. Leave this visible for a verifier;
            # never fall back to an unverified or reassigned owner's record.
            log.warning("Prepaid work order %s awaits record verification", job.pk)

"""Use the same customer approval rules for closing a job and issuing its record."""
from django.core.exceptions import ValidationError
from django.utils import timezone

from .estimate_items import estimate_items
from .models import PartnerBooking, PartnerWorkOrder, PartnerWorkResource, ServiceEstimate
from .quote_sharing import quote_matches_share


class ApprovalRequired(ValidationError):
    """A work order write must be rolled back before the user can retry."""


def latest_estimate(booking_id):
    if booking_id:
        return ServiceEstimate.objects.filter(booking_id=booking_id).exclude(
            status="draft").order_by("-revision").first()


def _same_items(lines, items):
    # Compare each line, including its stock identity. The part catalogue's
    # current price must never replace the customer's agreed unit price.
    if not lines or not isinstance(items, list) or len(lines) != len(items):
        return False
    for line, item in zip(lines, items):
        if not isinstance(item, dict) or (
            line.kind, line.part_id, line.description, line.quantity, line.unit_price_krw, line.amount_krw
        ) != (
            item.get("kind", "other"), item.get("part_id"), item.get("title"), item.get("quantity", 1),
            item.get("unit_price_krw", item.get("amount_krw")), item.get("amount_krw")
        ):
            return False
        if "unit" in item and item["unit"] != line.unit:
            return False
    return True


def validate_approval(order, lines):
    """Caller holds the order and booking locks. Never trust posted approval fields."""
    total = order.final_total_krw
    if lines and total != sum(line.amount_krw for line in lines):
        raise ApprovalRequired("최종 정비 금액과 정비 항목 합계가 다릅니다. 항목을 수정하고 고객 승인을 다시 받아 주세요.")
    if not lines and order.items:
        amounts = [row.get("amount_krw") for row in order.items if isinstance(row, dict)]
        if len(amounts) != len(order.items) or any(type(n) is not int or n < 0 for n in amounts) or sum(amounts) != total:
            raise ApprovalRequired("기존 견적의 항목과 최종 정비 금액을 확인해 주세요.")

    app = latest_estimate(order.booking_id)
    if app or order.app_estimate_id:
        if not app or app.status != "accepted":
            raise ApprovalRequired("최신 앱 견적에 대한 고객 승인이 필요합니다. 거절된 견적은 수정 후 다시 보내 주세요.")
        if app.total_krw != total or not _same_items(lines, app.items):
            raise ApprovalRequired("앱에서 승인한 견적과 작업 항목 또는 금액이 다릅니다. 수정 견적을 앱으로 다시 보내 주세요.")

    share = order.quote_shares.select_for_update().order_by("-created_at", "-pk").first()
    # A deliberate reissue from this job to the app retires the previous
    # link. Editing, revoking or declining a link alone never waives approval.
    replaced = (app and order.app_estimate_id == app.pk and share and share.revoked_at
                and app.created_at > share.created_at and order.quote_status == "draft")
    if (order.quote_revision or order.quote_status != "draft" or share) and not replaced:
        if (order.quote_status != "approved" or not order.quote_responded_at or not share
                or share.revoked_at or share.quote_revision != order.quote_revision
                or not quote_matches_share(order, share) or share.snapshot.get("total_krw") != total):
            raise ApprovalRequired("공유 견적과 일치하는 고객 승인이 필요합니다. 최신 견적을 다시 공유해 주세요.")

    if total and order.booking_id and getattr(order.booking, "oil_order", None):
        if not app and not share:
            raise ApprovalRequired("앱 선결제 금액은 현장에서 다시 청구할 수 없습니다. 추가 작업은 별도 견적 승인이 필요합니다.")
        from .prepaid_records import prepaid_item
        try:
            package = prepaid_item(order.booking)
        except ValidationError as error:
            raise ApprovalRequired(error.messages[0]) from error
        if total + package["amount_krw"] > 2_147_483_647:
            raise ApprovalRequired("선결제와 추가 정비 금액 합계가 저장 가능한 금액을 초과했습니다.")
    return app


def check_assignment(order):
    if (not order.assigned_resource_id and not order.technician_name.strip()
            and PartnerWorkResource.objects.filter(partner_id=order.partner_id, is_active=True).exists()):
        raise ApprovalRequired("등록한 정비사 또는 작업대를 배정한 뒤 정비 완료해 주세요.")


def send_revision(order, lines):
    """Issue a new immutable app quote from the saved work lines, in the admin transaction."""
    if not order.booking_id or order.status in ("completed", "cancelled"):
        raise ApprovalRequired("진행 중인 앱 예약의 작업지시에서만 견적을 보낼 수 있습니다.")
    booking = PartnerBooking.objects.select_for_update().get(pk=order.booking_id, partner_id=order.partner_id)
    if not booking.customer_id or booking.status not in ("requested", "confirmed"):
        raise ApprovalRequired("예약 회원과 예약 상태를 확인해 주세요.")
    if any(line.quantity != int(line.quantity) for line in lines):
        raise ApprovalRequired("앱 견적은 정수 수량만 지원합니다. 단가와 수량을 확인해 주세요.")
    try:
        items = estimate_items([
            dict(title=line.description, kind=line.kind, part_id=line.part_id, quantity=int(line.quantity),
                 unit_price_krw=line.unit_price_krw) for line in lines
        ], order.partner_id, lock=True)
    except ValidationError as exc:
        raise ApprovalRequired(exc.messages[0]) from exc
    total = sum(row["amount_krw"] for row in items)
    if order.final_total_krw not in (0, total):
        raise ApprovalRequired("최종 정비 금액을 항목 합계와 맞추거나 0으로 두고 앱 견적을 보내 주세요.")
    if not _same_items(lines, items):
        raise ApprovalRequired("부품 단위와 정비 항목을 확인해 주세요.")
    last = booking.estimates.order_by("-revision").first()
    booking.estimates.filter(status="sent").update(status="superseded")
    order.quote_shares.filter(revoked_at__isnull=True).update(revoked_at=timezone.now())
    order.app_estimate = ServiceEstimate.objects.create(
        booking=booking, revision=last.revision + 1 if last else 1, items=items,
        note=order.customer_message, total_krw=total, status="sent",
    )
    order.items = items
    order.quote_status = PartnerWorkOrder.QuoteStatus.DRAFT
    order.quote_responded_at = None
    order.quote_decline_reason = ""
    order.status = PartnerWorkOrder.Status.WAITING_APPROVAL
    order.save(update_fields=("app_estimate", "items", "quote_status", "quote_responded_at",
                              "quote_decline_reason", "status", "updated_at"))
    return order.app_estimate

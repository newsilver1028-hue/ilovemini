from datetime import datetime, time, timedelta

from django.db.models import F, OuterRef, Subquery, Sum
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone

from .models import PartnerDailyClose, PartnerFinancialEntry, PartnerPayment, PartnerWorkOrder


def closed_days(partner_id):
    """For writes, first lock the shop, even for a day with no close row yet."""
    return PartnerDailyClose.objects.filter(partner_id=partner_id, reopened_at__isnull=True)


def _work_order_only(close):
    """Undated manual receipts cannot safely be assigned to a cash day."""
    def amounts(rows):
        sums = rows.filter(partner_id=close.partner_id, work_order_id=OuterRef("pk")).order_by().values(
            "work_order_id").annotate(total=Sum("amount_krw")).values("total")
        return Coalesce(Subquery(sums), 0)

    pos = amounts(PartnerPayment.objects.filter(status=PartnerPayment.Status.APPROVED))
    manual = amounts(PartnerFinancialEntry.objects.posted().filter(
        kind=PartnerFinancialEntry.Kind.INCOME, workshop_receipt__isnull=False))
    completed = PartnerWorkOrder.objects.filter(
        partner_id=close.partner_id, completed_at__date=close.business_date,
        status=PartnerWorkOrder.Status.COMPLETED, paid_amount_krw__gt=0)
    return completed.aggregate(total=Sum(Greatest(0, F("paid_amount_krw") - pos - manual), default=0))["total"]


def daily_collections(close):
    """Read live, non-void receipts without changing the historical POS-only fields."""
    methods = (("cash", "현금"), ("card", "카드·간편결제"), ("transfer", "계좌이체"))
    book = PartnerFinancialEntry.objects.posted().filter(
        partner_id=close.partner_id, occurred_at=close.business_date, kind=PartnerFinancialEntry.Kind.INCOME)
    receipts = book.filter(workshop_receipt__isnull=False, work_order__partner_id=close.partner_id)
    collected = dict(receipts.values("payment_method").annotate(total=Sum("amount_krw")).values_list(
        "payment_method", "total"))
    rows = []
    for method, label in methods:
        pos = getattr(close, f"expected_{method}_krw")
        manual = collected.get(method, 0)
        counted = getattr(close, f"counted_{method}_krw")
        rows.append(dict(method=method, label=label, pos=pos, manual=manual, expected=pos + manual,
                         counted=counted, difference=counted - pos - manual))
    other_refund = PartnerPayment.objects.filter(
        partner_id=close.partner_id, cancelled_at__date=close.business_date,
        method=PartnerPayment.Method.OTHER).aggregate(total=Sum("cancelled_amount_krw", default=0))["total"]
    refund = close.expected_refund_krw - other_refund
    counted_refund = close.counted_refund_krw
    expected = sum(row["expected"] for row in rows) - refund
    counted = sum(row["counted"] for row in rows) - counted_refund
    return {
        "rows": rows, "refund": refund, "counted_refund": counted_refund,
        "refund_difference": counted_refund - refund,
        "expected": expected, "counted": counted, "difference": counted - expected,
        "manual": sum(row["manual"] for row in rows),
        "work_order_only": _work_order_only(close), "other_refund": other_refund,
        "other_receipts": sum(collected.values()) - sum(row["manual"] for row in rows),
        "other_pos": PartnerPayment.objects.filter(
            partner_id=close.partner_id, paid_at__date=close.business_date,
            method=PartnerPayment.Method.OTHER).aggregate(total=Sum("amount_krw", default=0))["total"],
        "other_income": book.filter(workshop_receipt__isnull=True).aggregate(total=Sum("amount_krw", default=0))["total"],
    }


def pos_totals(partner_id, day):
    """Capture gross sales on the payment day and refunds on the cancellation day."""
    tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(day, time.min), tz)
    end = timezone.make_aware(datetime.combine(day + timedelta(days=1), time.min), tz)
    sales = PartnerPayment.objects.filter(
        partner_id=partner_id,
        status__in=(PartnerPayment.Status.APPROVED, PartnerPayment.Status.CANCELLED),
        paid_at__gte=start,
        paid_at__lt=end,
    ).values("method").annotate(total=Sum("amount_krw"))
    totals = {row["method"]: row["total"] or 0 for row in sales}
    refunds = PartnerPayment.objects.filter(
        partner_id=partner_id,
        cancelled_at__gte=start,
        cancelled_at__lt=end,
    ).aggregate(total=Sum("cancelled_amount_krw"))["total"] or 0
    return dict(
        expected_cash_krw=totals.get(PartnerPayment.Method.CASH, 0),
        expected_card_krw=totals.get(PartnerPayment.Method.CARD, 0) + totals.get(PartnerPayment.Method.EASY_PAY, 0),
        expected_transfer_krw=totals.get(PartnerPayment.Method.TRANSFER, 0),
        expected_refund_krw=refunds,
    )


def refresh_daily_close_expected(partner_id, day):
    """A late POS event must be retained but cannot silently rewrite a closed day.

    The POS receiver holds the shop lock through the entire payment transaction.
    A refund on another date has no effect on the original day's gross sales.
    """
    rows = PartnerDailyClose.objects.filter(partner_id=partner_id, business_date=day)
    if rows.exists():
        totals = pos_totals(partner_id, day)
        rows.exclude(**totals).update(**totals, reopened_at=timezone.now())

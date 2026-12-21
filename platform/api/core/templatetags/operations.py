from datetime import timedelta
from django import template
from django.db.models import Count, F, Q, Sum
from django.utils import timezone
from core.models import PartnerBooking, LedgerEntry, PointTransaction

from core.models import OilOrder, Partner, PartnerPackageSettlement
from core.operations_metrics import balances, shop_segment, broken_orders

register = template.Library()

@register.inclusion_tag('admin/operations_summary.html', takes_context=True)
def operations_summary(context):
    if not context['request'].user.is_superuser:
        return {}
    from core.workshop_intake import counts
    today = timezone.localdate()
    bookings = PartnerBooking.objects.filter(scheduled_at__date=today)
    records = LedgerEntry.objects.filter(source='partner', entry_date=today)
    points = PointTransaction.objects.filter(created_at__date=today)
    shops = Partner.objects.all()
    now = timezone.now()
    status_counts = dict(bookings.order_by().values_list("status").annotate(total=Count("pk")))
    point_totals = points.aggregate(
        earned=Sum("points_delta", filter=Q(points_delta__gt=0), default=0),
        spent=Sum("points_delta", filter=Q(points_delta__lt=0), default=0),
    )
    inbox = counts(shops.filter(is_active=True).values("pk"), True)
    return {
        "request": context["request"], "counts": inbox,
        "pending_access": inbox["applications"],
        "booking_total": sum(status_counts.values()),
        "schedule": bookings.select_related("partner", "vehicle").order_by("scheduled_at", "pk")[:4],
        "inactive_bookings": PartnerBooking.objects.filter(
            partner__is_active=False, status__in=("requested", "confirmed")).count(),
        "broken": broken_orders(OilOrder.objects.all()).count(),
        **{key: shop_segment(shops,key,now).count() for key in ("busy","quiet","no_rate","profile","default_hours")},
        **balances(PartnerPackageSettlement.objects.filter(
            booking__oil_order__partner_id=F("partner_id"), booking__oil_order__reference=F("reference"))),
        "review": OilOrder.objects.filter(status="review").count(),
        'visible': True, 'today': today,
        'statuses': [(value, label, status_counts.get(value, 0)) for value, label in PartnerBooking.Status.choices],
        'paid': records.aggregate(total=Sum('amount_krw'))['total'] or 0,
        'earned': point_totals["earned"],
        'spent': abs(point_totals["spent"]),
        'overdue': PartnerBooking.objects.filter(status='requested', requested_at__lt=timezone.now()-timedelta(hours=24)).count(),
        'unrecorded': PartnerBooking.objects.filter(status='confirmed', scheduled_at__lt=timezone.now()).count(),
    }

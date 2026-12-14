from datetime import timedelta

from django.contrib import admin
from django.db.models import Count, Q, Sum
from django.utils import timezone

from .models import OilPackage, PartnerBooking, PartnerWorkOrder


def shop_segment(shops, segment, now):
    active = shops.filter(is_active=True)
    if segment == "no_rate":
        return active.exclude(pk__in=OilPackage.objects.filter(active=True).values("partner_id"))
    since = now - timedelta(days=30)
    used = Q(pk__in=PartnerWorkOrder.objects.filter(created_at__gte=since).values("partner_id")) | Q(
        pk__in=PartnerBooking.objects.filter(requested_at__gte=since).values("partner_id"))
    if segment == "busy":
        return active.filter(used)
    if segment == "quiet":
        return active.exclude(used)
    return shops


class ShopSegment(admin.SimpleListFilter):
    title = "운영 점검 (활성 업체)"
    parameter_name = "segment"

    def lookups(self, request, model_admin):
        return (("busy","30일 내 예약·접수 있음"), ("quiet","30일 내 예약·접수 없음"),
                ("no_rate","승인된 오일 상품 없음"))

    def queryset(self, request, queryset):
        return shop_segment(queryset, self.value(), timezone.now())


def balances(rows):
    return rows.aggregate(
        expected=Sum("labor", filter=Q(state="open"), default=0)+Sum("filters", filter=Q(state="open"), default=0),
        due=Sum("labor", filter=Q(state="due"), default=0)+Sum("filters", filter=Q(state="due"), default=0),
        pending_count=Count("pk",filter=Q(state="open")),
        due_count=Count("pk",filter=Q(state="due")),
        held=Count("pk",filter=Q(state="review")),
    )


class BookingAttentionFilter(admin.SimpleListFilter):
    title = "확인할 업무"
    parameter_name = "attention"

    def lookups(self, request, model_admin):
        return (("overdue", "24시간 이상 미응답"), ("past", "예약 시간이 지난 확정 건"))

    def queryset(self, request, queryset):
        if self.value() == "overdue":
            return queryset.filter(status="requested", requested_at__lt=timezone.now()-timedelta(hours=24))
        if self.value() == "past":
            return queryset.filter(status="confirmed", scheduled_at__lt=timezone.now())
        return queryset

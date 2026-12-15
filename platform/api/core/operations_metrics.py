from datetime import time, timedelta

from django.contrib import admin
from django.db.models import Count, F, Q, Sum
from django.db.models.functions import Trim
from django.utils import timezone

from .models import OilPackage, PartnerBooking, PartnerWeeklySchedule, PartnerWorkOrder


PROFILE_FIELDS = {"address": "주소", "phone": "전화번호", "hours": "영업시간 안내"}


def default_hours_shops():
    return PartnerWeeklySchedule.objects.filter(
        weekday__range=(0, 6), opens_at=time(9), closes_at=time(18),
        slot_interval_minutes=30, is_closed=False,
    ).order_by().values("partner_id").annotate(days=Count("weekday")).filter(days=7).values("partner_id")


def shop_segment(shops, segment, now):
    active = shops.filter(is_active=True)
    if segment == "profile":
        return active.alias(
            _address=Trim("address"), _phone=Trim("phone"), _hours=Trim("hours"),
        ).filter(Q(_address="") | Q(_phone="") | Q(_hours=""))
    if segment == "default_hours":
        return active.filter(pk__in=default_hours_shops())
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
                ("no_rate","승인된 오일 상품 없음"), ("profile","주소·전화·영업시간 안내 누락"),
                ("default_hours","주 7일 기본 예약 시간"))

    def queryset(self, request, queryset):
        return shop_segment(queryset, self.value(), timezone.now())


def valid_entries(rows):
    return rows.filter(
        Q(booking__partner_id=F("partner_id")) |
        (Q(booking__isnull=True) & ~Q(reference__startswith="um-"))
    )


def balances(rows):
    return valid_entries(rows).aggregate(
        expected=Sum("labor", filter=Q(state="open"), default=0)+Sum("filters", filter=Q(state="open"), default=0),
        due=Sum("labor", filter=Q(state="due"), default=0)+Sum("filters", filter=Q(state="due"), default=0),
        pending_count=Count("pk",filter=Q(state="open")),
        due_count=Count("pk",filter=Q(state="due")),
        held=Count("pk",filter=Q(state="review")),
    )


def broken_orders(orders):
    return orders.filter(status="paid").filter(
        Q(booking__isnull=True) | Q(booking__prepaid_settlement__isnull=True) |
        ~Q(booking__partner_id=F("partner_id")) |
        ~Q(booking__prepaid_settlement__partner_id=F("partner_id")) |
        ~Q(booking__prepaid_settlement__reference=F("reference"))
    )


class BookingAttentionFilter(admin.SimpleListFilter):
    title = "확인할 업무"
    parameter_name = "attention"

    def lookups(self, request, model_admin):
        options = [("overdue", "24시간 이상 미응답"), ("past", "예약 시간이 지난 확정 건")]
        if model_admin.admin_site.name == "admin":
            options.append(("inactive", "비활성 업체의 대기·확정 예약"))
        return options

    def queryset(self, request, queryset):
        if self.value() == "inactive":
            return queryset.filter(partner__is_active=False, status__in=("requested", "confirmed"))
        if self.value() == "overdue":
            return queryset.filter(status="requested", requested_at__lt=timezone.now()-timedelta(hours=24))
        if self.value() == "past":
            return queryset.filter(status="confirmed", scheduled_at__lt=timezone.now())
        return queryset

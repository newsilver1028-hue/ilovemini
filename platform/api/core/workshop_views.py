"""Shared definitions for the workshop dashboard, report and filtered lists."""
from django.contrib import admin
from django.db.models import Count, F, Q, Sum
from django.utils import timezone

from .models import PartnerBooking, PartnerWorkOrder

ACTIVE_WORK = (
    PartnerWorkOrder.Status.RECEIVED, PartnerWorkOrder.Status.INSPECTING,
    PartnerWorkOrder.Status.QUOTE, PartnerWorkOrder.Status.WAITING_APPROVAL,
    PartnerWorkOrder.Status.WAITING_PARTS, PartnerWorkOrder.Status.IN_PROGRESS,
    PartnerWorkOrder.Status.READY,
)
DUE = ~Q(status=PartnerWorkOrder.Status.CANCELLED) & Q(final_total_krw__gt=F("paid_amount_krw"))
EXCESS = ~Q(status=PartnerWorkOrder.Status.CANCELLED) & Q(paid_amount_krw__gt=F("final_total_krw"))


def payment_summary(orders):
    # Never offset one job's outstanding balance with another job's advance.
    return orders.aggregate(
        receivable=Sum(F("final_total_krw") - F("paid_amount_krw"), filter=DUE, default=0),
        due_count=Count("pk", filter=DUE),
        excess=Sum(F("paid_amount_krw") - F("final_total_krw"), filter=EXCESS, default=0),
        excess_count=Count("pk", filter=EXCESS),
    )


def today_visits(bookings, day):
    return bookings.filter(scheduled_at__date=day, status__in=(
        PartnerBooking.Status.REQUESTED, PartnerBooking.Status.CONFIRMED,
        PartnerBooking.Status.COMPLETED,
    ))


class VisitFilter(admin.SimpleListFilter):
    title = "예약일"
    parameter_name = "visit"

    def lookups(self, request, model_admin):
        return (("today", "오늘 예약 (취소·거절 제외)"),)

    def queryset(self, request, queryset):
        if self.value() == "today":
            return today_visits(queryset, timezone.localdate())
        return queryset


class WorkflowFilter(admin.SimpleListFilter):
    title = "업무 구분"
    parameter_name = "flow"

    def lookups(self, request, model_admin):
        return (("active", "진행 중 작업"), ("due", "미수 잔액 있음"), ("excess", "선수·초과 수납"))

    def queryset(self, request, queryset):
        if self.value() == "active":
            return queryset.filter(status__in=ACTIVE_WORK)
        if self.value() == "due":
            return queryset.filter(DUE)
        if self.value() == "excess":
            return queryset.filter(EXCESS)
        return queryset

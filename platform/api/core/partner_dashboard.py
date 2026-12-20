"""Read-only dashboard projections. Always start with the site's scoped querysets."""

from datetime import timedelta

from django.db.models import Count, Q, prefetch_related_objects
from django.urls import reverse
from django.utils import timezone

from .models import PartnerBooking, PartnerWorkOrder
from .workshop_views import ACTIVE_WORK, today_visits


Status = PartnerWorkOrder.Status
WORK_FILTERS = (
    ("", "전체"), (Status.IN_PROGRESS, "작업 중"),
    (Status.WAITING_APPROVAL, "승인 대기"), (Status.READY, "출고 대기"),
)
TASKS = {
    Status.WAITING_APPROVAL: ("승인 대기", "견적 보기", "고객 승인 여부 확인"),
    Status.READY: ("출고 대기", "출고 확인", "수납·차량 인도 확인"),
    Status.WAITING_PARTS: ("부품 대기", "입고 확인", "부품 입고 일정 확인"),
    Status.RECEIVED: ("접수", "접수 확인", "점검 시작"),
}
TASK_LIMIT = 12


def _describe(order):
    # Prefer the same saved line items and quoted amount used on the printout.
    lines = list(order.lines.all())
    items = order.items if isinstance(order.items, list) else []
    if lines:
        titles = [line.description for line in lines]
        subtotal = sum(line.amount_krw for line in lines)
    else:
        titles = [str(item["title"]) for item in items if isinstance(item, dict) and item.get("title")]
        subtotal = sum(item["amount_krw"] for item in items
                       if isinstance(item, dict) and type(item.get("amount_krw")) is int)
    order.desk_item = " · ".join(titles) or order.customer_concern or "항목 미입력"
    order.desk_amount = order.quoted_total_krw or subtotal
    order.desk_has_quote = bool(order.desk_amount or lines or titles)
    order.desk_plate = order.plate_number or getattr(order.vehicle, "plate_number", "")
    order.desk_model = order.vehicle_model or getattr(order.vehicle, "model_name", "")
    order.desk_url = reverse("partner_admin:core_partnerworkorder_change", args=[order.pk])


def dashboard_activity(orders, bookings, today, requested, selected):
    visits = today_visits(bookings, today).select_related("vehicle", "partner")
    summary = orders.aggregate(
        active_orders=Count("pk", filter=Q(status__in=ACTIVE_WORK)),
        in_progress=Count("pk", filter=Q(status=Status.IN_PROGRESS)),
        task_orders=Count("pk", filter=Q(status__in=TASKS.keys())),
        awaiting_approval=Count("pk", filter=Q(status=Status.WAITING_APPROVAL)),
        ready=Count("pk", filter=Q(status=Status.READY)),
    )
    selected = selected if selected in dict(WORK_FILTERS) else ""
    filtered = orders.filter(status=selected) if selected else orders
    recent = list(filtered.order_by("-updated_at", "-pk")[:8])
    queue = []
    # Include fresh requests immediately. Within each status the oldest comes first.
    waiting = bookings.filter(status=PartnerBooking.Status.REQUESTED).select_related(
        "vehicle", "partner").order_by("requested_at", "pk")[:TASK_LIMIT]
    stale_before = timezone.now() - timedelta(hours=24)
    for booking in waiting:
        queue.append({
            "status": "booking", "title": "예약 요청", "action": "예약 확인", "booking": booking,
            "stale": booking.requested_at < stale_before,
            "url": reverse("partner_admin:core_partnerbooking_change", args=[booking.pk]),
        })
    # Keep room for other tasks even on busy days with many new bookings.
    batches = []
    for status, (title, action, hint) in TASKS.items():
        rows = orders.filter(status=status).order_by("updated_at", "pk")[:TASK_LIMIT]
        batches.append([{"status": status, "title": title, "action": action,
                         "hint": hint, "order": row} for row in rows])
    batches.insert(0, queue)
    tasks = [batch[i] for i in range(TASK_LIMIT) for batch in batches if len(batch) > i][:TASK_LIMIT]
    shown = recent + [task["order"] for task in tasks if "order" in task]
    prefetch_related_objects(shown, "lines")
    for order in shown:
        _describe(order)
    return {
        **summary, "action_queue": tasks, "total_tasks": requested + summary["task_orders"],
        "today_bookings": visits.count(), "today_visits": visits.order_by("scheduled_at", "pk")[:4],
        "recent_orders": recent, "work_filters": WORK_FILTERS, "work_filter": selected,
    }

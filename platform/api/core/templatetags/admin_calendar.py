from copy import copy
from datetime import date, datetime, time, timedelta

from django import template
from django.db.models import Count, F, Q, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone

register = template.Library()


def _month_rows(cl, request, field_name):
    day = f"{field_name}__day"
    if request is None or day not in request.GET:
        return cl.queryset
    # Reapply the admin's filters and search to its original scoped queryset.
    # Keep the actual list and its filter links on the selected day.
    month = copy(cl)
    month.params = cl.params.copy()
    month.params.pop(day, None)
    month.filter_params = {key: list(values) for key, values in cl.filter_params.items() if key != day}
    month_request = copy(request)
    month_request.GET = request.GET.copy()
    month_request.GET.pop(day)
    return month.get_queryset(month_request)


@register.inclusion_tag("admin/core/admin_mini_calendar.html", takes_context=True)
def mini_admin_calendar(context, cl):
    model_admin = getattr(cl, "model_admin", None)
    field_name = getattr(cl, "date_hierarchy", None)
    request = context.get("request")
    resolver_match = getattr(request, "resolver_match", None)
    if (
        not model_admin
        or not field_name
        or getattr(resolver_match, "namespace", None) == "partner_admin"
    ):
        return {"show_calendar": False}

    today = timezone.localdate()
    params = request.GET if request else {}
    try:
        year = int(params.get(f"{field_name}__year", today.year))
        month = int(params.get(f"{field_name}__month", today.month))
        month_start = date(year, month, 1)
    except (TypeError, ValueError):
        month_start = today.replace(day=1)
    next_month = (month_start.replace(day=28) + timedelta(days=4)).replace(day=1)
    grid_start = month_start - timedelta(days=month_start.weekday())
    final_day = next_month - timedelta(days=1)
    grid_end = final_day + timedelta(days=6 - final_day.weekday())

    model_field = cl.opts.get_field(field_name)
    if getattr(model_field, "get_internal_type", lambda: "")() in {"DateTimeField", "DateField"}:
        if model_field.get_internal_type() == "DateTimeField":
            lower = timezone.make_aware(datetime.combine(month_start, time.min))
            upper = timezone.make_aware(datetime.combine(next_month, time.min))
            day_expression = TruncDate(field_name)
        else:
            lower, upper = month_start, next_month
            day_expression = F(field_name)
        grouped = (
            _month_rows(cl, request, field_name)
            .filter(**{f"{field_name}__gte": lower, f"{field_name}__lt": upper})
            .order_by()
            .annotate(_calendar_day=day_expression)
            .values("_calendar_day")
        )
        annotations = {"_count": Count("pk")}
        if cl.opts.model_name == "partnerbooking":
            annotations.update({
                "_cancelled": Count("pk", filter=Q(status="cancelled")),
                "_rejected": Count("pk", filter=Q(status="rejected")),
                "_completed": Count("pk", filter=Q(status="completed")),
            })
        if cl.opts.model_name == "pointtransaction":
            annotations.update({
                "_earned": Sum("points_delta", filter=Q(points_delta__gt=0)),
                "_spent": Sum("points_delta", filter=Q(points_delta__lt=0)),
            })
        counts = grouped.annotate(**annotations)
    else:
        return {"show_calendar": False}
    counts_by_day = {}
    points_by_day = {}
    bookings_by_day = {}
    for row in counts:
        day = row["_calendar_day"]
        if not day:
            continue
        counts_by_day[day] = row["_count"]
        if "_cancelled" in row:
            bookings_by_day[day] = {
                "cancelled": row["_cancelled"],
                "rejected": row["_rejected"],
                "completed": row["_completed"],
            }
        if "_earned" in row:
            earned = row["_earned"] or 0
            spent = abs(row["_spent"] or 0)
            points_by_day[day] = {
                "earned": earned,
                "spent": spent,
                "earned_display": f"{earned:,}P 적립",
                "spent_display": f"{spent:,}P 사용",
            }

    remove = [f"{field_name}__year", f"{field_name}__month", f"{field_name}__day"]

    def query_for(day):
        return cl.get_query_string({
            f"{field_name}__year": day.year,
            f"{field_name}__month": day.month,
            f"{field_name}__day": day.day,
        }, remove)

    def month_query(day):
        return cl.get_query_string({
            f"{field_name}__year": day.year,
            f"{field_name}__month": day.month,
        }, remove)

    weeks = []
    current = grid_start
    while current <= grid_end:
        week = []
        for _ in range(7):
            week.append({
                "date": current,
                "in_month": current.month == month_start.month,
                "is_today": current == today,
                "count": counts_by_day.get(current, 0),
                "points": points_by_day.get(current),
                "bookings": bookings_by_day.get(current),
                "url": query_for(current),
            })
            current += timedelta(days=1)
        weeks.append(week)

    return {
        "show_calendar": True,
        "calendar_open": remove[1] in params and remove[2] not in params,
        "calendar_filtered": any(key in params for key in remove),
        "calendar_day": params.get(remove[2], ""),
        "calendar_clear_url": cl.get_query_string({}, remove),
        "calendar_month": month_start,
        "calendar_has_records": bool(counts_by_day),
        "calendar_weeks": weeks,
        "calendar_weekdays": ["월", "화", "수", "목", "금", "토", "일"],
        "calendar_prev_url": month_query((month_start - timedelta(days=1)).replace(day=1)),
        "calendar_next_url": month_query(next_month),
        "calendar_today_url": month_query(today.replace(day=1)),
        "calendar_field_label": model_field.verbose_name,
    }

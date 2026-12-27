from datetime import datetime, time, timedelta

from django.utils import timezone

from .models import (
    PartnerBooking,
    PartnerScheduleBlock,
    PartnerScheduleException,
    PartnerServiceDuration,
    PartnerWeeklySchedule,
    PartnerWorkResource,
)
from .workshop_assignment import (
    LIVE, booking_keys, calendar_assignment, keys, reserved_intervals, resource_key, walk_in_conflict,
)


BOOKING_OVERLAP_REASON = "선택한 시간에 다른 예약이 있습니다. 정비 시간 또는 작업대를 확인해 주세요."

ACTIVE_BOOKING_STATUSES = LIVE


def _capacity(partner):
    resources = {}
    for resource in PartnerWorkResource.objects.filter(partner=partner, is_active=True).only("kind", "name"):
        resources.setdefault(resource.kind, set()).add(resource_key(resource))
    return resources


def _busy(intervals, start, end, resources, selected=None):
    occupied = set()
    for left, right, used in intervals:
        if left < end and right > start:
            # An unassigned reservation or a payment hold blocks the shop.
            if not used:
                return True
            occupied.update(used)
    if not occupied:
        return False
    if selected:
        return bool(selected & occupied)
    return not resources or any(not (group - occupied) for group in resources.values())


def service_duration(partner, service_name):
    config = PartnerServiceDuration.objects.filter(
        partner=partner, service_name__iexact=service_name.strip(), is_active=True
    ).first()
    return config.duration_minutes if config else 60


def _day_schedule(partner, day):
    """Date overrides change opening hours, but keep the weekly break."""
    exception = PartnerScheduleException.objects.filter(partner=partner, date=day).first()
    if exception and exception.is_closed:
        return None, None
    weekly = PartnerWeeklySchedule.objects.filter(partner=partner, weekday=day.weekday()).first()
    if exception:
        window = exception.opens_at, exception.closes_at, 30
    elif weekly and not weekly.is_closed:
        window = weekly.opens_at, weekly.closes_at, weekly.slot_interval_minutes
    else:
        return None, None
    pause = None
    if weekly and weekly.break_start is not None and weekly.break_end is not None:
        pause = _aware(day, weekly.break_start), _aware(day, weekly.break_end)
    return window, pause


def opening_window(partner, day):
    return _day_schedule(partner, day)[0]


def _overlaps_break(pause, start, end):
    return pause is not None and start < pause[1] and end > pause[0]


def _aware(day, clock):
    return timezone.make_aware(datetime.combine(day, clock), timezone.get_current_timezone())


def is_slot_available(partner, starts_at, duration_minutes, *, exclude_booking_id=None, resource_id=None, exclude_order=None):
    local_start = timezone.localtime(starts_at)
    day = local_start.date()
    window, pause = _day_schedule(partner, day)
    if not window:
        return False, "업체 휴무일이거나 예약 운영시간이 설정되지 않았습니다."
    if window:
        opens_at, closes_at, interval = window
        end_at = starts_at + timedelta(minutes=duration_minutes)
        opening = _aware(day, opens_at)
        closing = _aware(day, closes_at)
        if starts_at < opening or end_at > closing:
            return False, "정비가 끝나는 시각까지 업체 운영시간 안에 들어오는 예약만 가능합니다."
        minutes_from_open = int((starts_at - opening).total_seconds() // 60)
        if minutes_from_open % interval or starts_at.second or starts_at.microsecond:
            return False, f"예약 시작 시각은 {interval}분 간격으로 선택해 주세요."
    end_at = starts_at + timedelta(minutes=duration_minutes)
    if _overlaps_break(pause, starts_at, end_at):
        return False, "작업 시간이 업체 휴게시간과 겹칩니다. 다른 시간을 선택해 주세요."
    from .models import OilOrder
    holds = OilOrder.objects.filter(partner=partner, status="waiting",
        expires__gt=timezone.now(), scheduled_at__lt=end_at, scheduled_at__gt=starts_at-timedelta(hours=8))
    for hold in holds.exclude(pk=exclude_order).only("scheduled_at", "duration_minutes"):
        if hold.scheduled_at + timedelta(minutes=hold.duration_minutes) > starts_at:
            return False, BOOKING_OVERLAP_REASON
    resource = None
    if resource_id:
        resource = PartnerWorkResource.objects.filter(partner=partner, is_active=True, pk=resource_id).first()
        if not resource:
            return False, "사용 가능한 정비사 또는 작업대를 선택해 주세요."
    selected = keys(resource)
    if exclude_booking_id:
        row = PartnerBooking.objects.select_related("assigned_resource", "work_order__assigned_resource").filter(
            partner=partner, pk=exclude_booking_id,
        ).first()
        if row and getattr(row, "work_order", None):
            # A free-text mechanic may have no primary booking FK.
            selected = (booking_keys(row) if row.assigned_resource_id == resource_id
                        else keys(*calendar_assignment(row, resource)))
    if selected and starts_at <= timezone.now() < end_at and walk_in_conflict(partner.pk, selected):
        return False, BOOKING_OVERLAP_REASON
    intervals = list(reserved_intervals(partner.pk, starts_at, end_at, exclude_booking_id))
    if intervals and _busy(intervals, starts_at, end_at, _capacity(partner) if not selected else {}, selected):
        return False, BOOKING_OVERLAP_REASON
    for block in PartnerScheduleBlock.objects.filter(partner=partner, starts_at__lt=end_at, ends_at__gt=starts_at):
        return False, "업체 사정으로 예약이 막힌 시간입니다. 다른 시간을 선택해 주세요."
    return True, ""


def _has_schedule(partner, day):
    return (PartnerWeeklySchedule.objects.filter(partner=partner).exists()
            or PartnerScheduleException.objects.filter(partner=partner, date=day).exists())


def app_booking_slots(partner, day, service_name):
    # Pause only customer intake. Existing jobs still need a working shop calendar.
    if not partner.accepts_app_bookings:
        return {
            "booking_enabled": False, "slots": [], "configured": _has_schedule(partner, day),
            "duration_minutes": service_duration(partner, service_name),
            "detail": "현재 앱 예약을 받지 않는 업체입니다.",
        }
    return {"booking_enabled": True, **available_slots(partner, day, service_name)}


def available_slots(partner, day, service_name):
    window, pause = _day_schedule(partner, day)
    if not window:
        configured = _has_schedule(partner, day)
        return {"configured": configured,
                "duration_minutes": service_duration(partner, service_name), "slots": []}
    opens_at, closes_at, interval = window
    duration = service_duration(partner, service_name)
    current = _aware(day, opens_at)
    closing = _aware(day, closes_at)
    slots = []
    intervals = list(reserved_intervals(partner.pk, current, closing))
    from .models import OilOrder
    for hold in OilOrder.objects.filter(partner=partner, status="waiting", expires__gt=timezone.now(),
            scheduled_at__lt=closing,scheduled_at__gt=current-timedelta(hours=8)).only("scheduled_at","duration_minutes"):
        intervals.append((hold.scheduled_at, hold.scheduled_at + timedelta(minutes=hold.duration_minutes), set()))
    resources = _capacity(partner)
    blocks = list(PartnerScheduleBlock.objects.filter(
        partner=partner, starts_at__lt=closing, ends_at__gt=current,
    ).only("starts_at", "ends_at"))
    while current + timedelta(minutes=duration) <= closing:
        end_at = current + timedelta(minutes=duration)
        busy = _busy(intervals, current, end_at, resources)
        busy = busy or any(row.starts_at < end_at and row.ends_at > current for row in blocks)
        ok = not busy and not _overlaps_break(pause, current, end_at)
        if ok and current > timezone.now():
            slots.append(timezone.localtime(current).isoformat())
        current += timedelta(minutes=interval)
    return {"configured": True, "duration_minutes": duration, "slots": slots}


def confirmation_problem(booking):
    if booking.scheduled_at <= timezone.now():
        return "방문 희망 시간이 지났습니다. 고객과 새 시간을 정한 후 예약 상세에서 변경하세요."
    available, reason = is_slot_available(booking.partner, booking.scheduled_at, booking.duration_minutes,
                                         exclude_booking_id=booking.pk, resource_id=booking.assigned_resource_id)
    return "" if available else reason


def check_linked_completion(booking, outcome):
    if outcome != "completed" or booking.status != "confirmed":
        return
    from django.core.exceptions import ValidationError
    from .models import PartnerWorkOrder
    from .prepaid_records import check_prepaid
    from .workshop_views import ACTIVE_WORK
    if PartnerWorkOrder.objects.filter(booking=booking, partner_id=booking.partner_id,
                                       status__in=ACTIVE_WORK).exists():
        raise ValidationError("이미 접수한 정비입니다. 업체 작업지시에서 완료해 주세요.")
    if booking.estimates.exclude(status="draft").exists():
        raise ValidationError("앱에 전달한 견적이 있습니다. 최신 견적을 확인하고 업체 작업지시에서 완료해 주세요.")
    if check_prepaid(booking):
        if PartnerWorkOrder.objects.filter(booking=booking).exists():
            raise ValidationError("기존 작업지시 상태를 확인하세요. 선결제 작업을 중복 완료할 수 없습니다.")
        from .models import PartnerWorkResource
        if (not booking.assigned_resource_id and
                PartnerWorkResource.objects.filter(partner_id=booking.partner_id, is_active=True).exists()):
            raise ValidationError("업체 예약 화면에서 정비사 또는 작업대를 배정한 뒤 교환 완료해 주세요.")

"""One reservation interval may consume both a mechanic and a lift.

The booking has a single primary FK. A work order stores its bay in the FK
and the accompanying mechanic by name. Never count these as two bookings.
"""
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.utils import timezone

from .models import Partner, PartnerBooking as Booking, PartnerWorkOrder as Order, PartnerWorkResource as Resource
from .workshop_views import ACTIVE_WORK


LIVE = (Booking.Status.REQUESTED, Booking.Status.CONFIRMED)
CONFLICT = "같은 시간에 이미 배정된 정비사 또는 작업대입니다. 배정이나 예약 시간을 변경해 주세요."


def lock_shop(partner_id):
    # Same first lock as app booking creation and the booking calendar.
    Partner.objects.select_for_update().only("pk").get(pk=partner_id)


def tech_key(name):
    return ("technician", "".join(name.split()).casefold())


def resource_key(resource):
    if resource.kind == Resource.Kind.BAY:
        return ("bay", resource.pk)
    return tech_key(resource.name)


def keys(resource, name=""):
    result = {resource_key(resource)} if resource else set()
    if name.strip() and (not resource or resource.kind == Resource.Kind.BAY):
        result.add(tech_key(name))
    return result


def booking_assignment(booking):
    order = getattr(booking, "work_order", None)
    if order and order.partner_id == booking.partner_id and order.status in ACTIVE_WORK:
        if order.assigned_resource_id or order.technician_name.strip():
            return order.assigned_resource, order.technician_name
    return booking.assigned_resource, ""


def booking_label(booking):
    resource, name = booking_assignment(booking)
    if resource and resource.kind == Resource.Kind.TECHNICIAN:
        return str(resource)
    return " · ".join(filter(None, [name, str(resource) if resource else ""])) or "미배정"


def booking_keys(booking):
    return keys(*booking_assignment(booking))


def booking_rows(partner_id, start, end, exclude_id=None):
    # The same-day range also covers legacy durations longer than the
    # normal eight-hour cap. Load each linked resource in this same query.
    rows = Booking.objects.filter(
        partner_id=partner_id, status__in=LIVE, scheduled_at__lt=end,
        scheduled_at__gte=start - timedelta(days=1),
    ).select_related("assigned_resource", "work_order__assigned_resource").only(
        "partner_id", "scheduled_at", "duration_minutes",
        "assigned_resource__kind", "assigned_resource__name",
        "work_order__partner_id", "work_order__status", "work_order__technician_name",
        "work_order__assigned_resource__kind", "work_order__assigned_resource__name",
    ).order_by()
    return rows.exclude(pk=exclude_id) if exclude_id else rows


def reserved_intervals(partner_id, start, end, exclude_id=None):
    for booking in booking_rows(partner_id, start, end, exclude_id):
        finish = booking.scheduled_at + timedelta(minutes=booking.duration_minutes or 60)
        if finish > start:
            yield booking.scheduled_at, finish, booking_keys(booking)


def walk_in_conflict(partner_id, selected, order_id=None):
    # No appointment means no estimated end. An active walk-in occupies
    # its assigned resources now until explicitly released, not future dates.
    rows = Order.objects.filter(partner_id=partner_id, booking__isnull=True, status__in=ACTIVE_WORK)
    if order_id:
        rows = rows.exclude(pk=order_id)
    return any(selected & keys(row.assigned_resource, row.technician_name)
               for row in rows.select_related("assigned_resource").only(
                   "technician_name", "assigned_resource__kind", "assigned_resource__name"))


def check_assignment(partner_id, booking, order_id, resource, name):
    if booking and booking.status not in LIVE:
        raise ValidationError("종료된 예약에는 배정할 수 없습니다.")
    selected = keys(resource, name)
    if not selected:
        return
    now = timezone.now()
    start = booking.scheduled_at if booking else now
    end = start + (timedelta(minutes=booking.duration_minutes or 60) if booking else timedelta(microseconds=1))
    if start <= now < end and walk_in_conflict(partner_id, selected, order_id):
        raise ValidationError(CONFLICT)
    for _, _, used in reserved_intervals(partner_id, start, end, booking.pk if booking else None):
        if selected & used:
            raise ValidationError(CONFLICT)


def prepare_order_assignment(form, data):
    """Called in the admin POST transaction after locking the shop and order."""
    partner, booking = data.get("partner"), data.get("booking")
    resource = data.get("assigned_resource")
    name = (data.get("technician_name") or "").strip()
    if not partner or (data.get("status") not in ACTIVE_WORK and data.get("status") != "completed") or form.errors:
        return
    if form.instance.pk and not {"assigned_resource", "technician_name"} & set(form.changed_data):
        return
    resource, name, booking = validate_order_assignment(
        partner, booking, form.instance.pk, resource, name, "technician_name" in form.changed_data,
    )
    data.update(booking=booking, assigned_resource=resource, technician_name=name)
    form.assignment_booking = booking


def validate_order_assignment(partner, booking, order_id, resource, name, name_changed=True):
    if booking:
        booking = Booking.objects.select_for_update().filter(pk=booking.pk, partner_id=partner.pk).first()
        if not booking:
            raise ValidationError("해당 업체의 예약을 확인해 주세요.")
        if not order_id:
            resource = resource or booking.assigned_resource
            if resource and resource.kind == Resource.Kind.BAY and not name and booking.assigned_resource_id:
                if booking.assigned_resource.kind == Resource.Kind.TECHNICIAN:
                    name = booking.assigned_resource.name
    resources = Resource.objects.select_for_update().filter(partner_id=partner.pk)
    if resource:
        resource = resources.filter(pk=resource.pk, is_active=True).first()
        if not resource:
            raise ValidationError("현재 사용 중인 정비사·작업대를 선택해 주세요.")
    if resource and resource.kind == Resource.Kind.TECHNICIAN:
        if name and tech_key(name) != resource_key(resource) and name_changed:
            raise ValidationError("담당 정비사 이름과 선택한 정비사가 다릅니다. 작업대와 함께 배정하려면 작업대를 선택해 주세요.")
        name = resource.name
    elif name:
        technician = resources.filter(kind=Resource.Kind.TECHNICIAN, name=name).first()
        if technician and not technician.is_active:
            raise ValidationError("현재 사용 중인 정비사를 선택해 주세요.")
        resource = resource or technician
    check_assignment(partner.pk, booking, order_id, resource, name)
    return resource, name, booking


def sync_booking_assignment(order, booking):
    """The shop, order and active booking are locked by the caller."""
    if not booking or booking.status not in LIVE:
        return
    primary = order.assigned_resource
    previous = booking.assigned_resource
    if previous and resource_key(previous) in keys(primary, order.technician_name):
        primary = previous
    # Bump the calendar version even if just the secondary resource changed.
    booking.assigned_resource = primary
    booking.save(update_fields=["assigned_resource", "updated_at"])


def calendar_assignment(booking, resource):
    """Editing one resource in the calendar preserves the other. Blank releases both."""
    if not resource:
        return None, ""
    current, name = booking_assignment(booking)
    if current and current.kind == Resource.Kind.TECHNICIAN:
        name = current.name
    if resource.kind == Resource.Kind.BAY:
        return resource, name
    if current and current.kind == Resource.Kind.BAY:
        return current, resource.name
    return resource, resource.name


def sync_calendar_assignment(booking, previous):
    if booking.status not in LIVE:
        return
    if (booking.assigned_resource_id == previous["assigned_resource_id"]
            and booking.scheduled_at == previous["scheduled_at"]
            and booking.duration_minutes == previous["duration_minutes"]):
        return
    order = Order.objects.select_for_update().filter(
        partner_id=booking.partner_id, booking_id=booking.pk, status__in=ACTIVE_WORK,
    ).first()
    if not order:
        return
    booking.work_order = order
    changes = {"updated_at": timezone.now()}
    if booking.assigned_resource_id != previous["assigned_resource_id"]:
        resource, name = calendar_assignment(booking, booking.assigned_resource)
        changes.update(assigned_resource=resource, technician_name=name)
    Order.objects.filter(pk=order.pk).update(**changes)

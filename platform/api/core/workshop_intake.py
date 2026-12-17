"""The inbox is a live projection of bookings. A staff grant never copies customer data."""
from datetime import timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Exists, Max, OuterRef, Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods

from .booking_schedule import confirmation_problem
from .models import (Partner, PartnerAccessRequest, PartnerBooking, PartnerPart, PartnerStaff,
                     PartnerWeeklySchedule, PartnerWorkResource)
from .partner_admin import is_system_admin, partner_admin_site, staff_partners


def scope(request):
    ids = staff_partners(request, booking=True)
    if not is_system_admin(request) and not ids.exists():
        raise PermissionDenied
    return ids


def selected_shop(request, ids, raw):
    if not raw.isascii() or not raw.isdigit() or len(raw) > 18:
        raise Http404
    return get_object_or_404(Partner.objects.filter(pk__in=ids, is_active=True), pk=raw)


def desk_context(request, title):
    request.current_app = partner_admin_site.name
    return {**partner_admin_site.each_context(request), "title": title, "hq": is_system_admin(request)}


def handlers():
    return PartnerStaff.objects.filter(is_active=True, can_manage_bookings=True, user__is_active=True,
                                       user__is_superuser=False, partner__is_active=True)


def queue(ids):
    return PartnerBooking.objects.filter(partner_id__in=ids, status="requested").annotate(
        covered=Exists(handlers().filter(partner_id=OuterRef("partner_id"))))


def counts(ids, hq):
    result = queue(ids).aggregate(total=Count("pk"), latest=Max("updated_at"),
                                  unattended=Count("pk", filter=Q(covered=False)),
                                  delayed=Count("pk", filter=Q(requested_at__lte=timezone.now()-timedelta(hours=1))))
    latest = result.pop("latest")
    result["revision"] = f"{result['total']}/{result['unattended']}/{latest.isoformat() if latest else '-'}"
    if hq:
        result["review_url"] = reverse("admin:core_partneraccessrequest_changelist")
        result["applications"] = PartnerAccessRequest.objects.filter(status="pending").count()
    return result


@require_GET
def intake_counts(request):
    return JsonResponse(counts(scope(request), is_system_admin(request)))


@transaction.atomic
def decide(request, ids):
    key = request.POST.get("booking", "")
    if not key.isascii() or not key.isdigit() or len(key) > 18:
        raise Http404
    candidate = get_object_or_404(PartnerBooking.objects.only("partner_id"), pk=key, partner_id__in=ids)
    shop = get_object_or_404(Partner.objects.select_for_update(), pk=candidate.partner_id, is_active=True)
    booking = get_object_or_404(PartnerBooking.objects.select_for_update(), pk=key, partner=shop,
                                partner_id__in=scope(request))
    if booking.status != "requested" or request.POST.get("version") != booking.updated_at.isoformat():
        raise ValidationError("다른 화면에서 변경된 예약입니다. 최신 상태를 확인하세요.")
    status = request.POST.get("decision")
    note = request.POST.get("note", "").strip()
    if status not in ("confirmed", "rejected") or len(note) > 500 or (status == "rejected" and not note):
        raise ValidationError("거절 시 사유가 필요합니다. 고객 안내는 500자 이내로 작성하세요.")
    if hasattr(booking, "prepaid_settlement"):
        raise ValidationError("선결제 예약은 결제와 정산 상태를 먼저 확인하세요.")
    if status == "confirmed":
        problem = confirmation_problem(booking)
        if problem:
            raise ValidationError(problem)
    booking.status, booking.partner_note = status, note
    editor = partner_admin_site.get_model_admin(PartnerBooking)
    editor.save_model(request, booking, None, True)
    editor.log_change(request, booking, "예약 접수함 · " + booking.get_status_display())
    return booking


@require_http_methods(["GET", "POST"])
def intake(request):
    ids = scope(request)
    hq = is_system_admin(request)
    if request.method == "POST":
        try:
            saved = decide(request, ids)
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        else:
            messages.success(request, f"예약 #{saved.pk} · {saved.get_status_display()} 처리했습니다.")
        return redirect("partner_admin:intake")
    summary = counts(ids, hq)
    rows = queue(ids)
    if hq and request.GET.get("unassigned") == "1":
        rows = rows.filter(covered=False)
    if request.GET.get("shop"):
        rows = rows.filter(partner=selected_shop(request, ids, request.GET["shop"]))
    rows = rows.select_related("partner", "vehicle").order_by("scheduled_at", "requested_at", "pk")
    page = Paginator(rows, 25).get_page(request.GET.get("page"))
    for booking in page:
        booking.version = booking.updated_at.isoformat()
    query = request.GET.copy()
    query.pop("page", None)
    return render(request, "core/intake.html", {
        **desk_context(request, "예약 접수함"), "page": page, "filters": query.urlencode(),
        "now": timezone.now(), "counts": summary, "watch_inbox": True,
    })


@require_GET
def setup(request):
    ids = scope(request)
    shops = Partner.objects.filter(pk__in=ids).annotate(
        covered=Exists(handlers().filter(partner_id=OuterRef("pk"))),
        hours_set=Exists(PartnerWeeklySchedule.objects.filter(partner_id=OuterRef("pk"), is_closed=False)),
        mechanic=Exists(PartnerWorkResource.objects.filter(partner_id=OuterRef("pk"), kind="technician", is_active=True)),
        lift=Exists(PartnerWorkResource.objects.filter(partner_id=OuterRef("pk"), kind="bay", is_active=True)),
        stock=Exists(PartnerPart.objects.filter(partner_id=OuterRef("pk"), is_active=True)),
        requests=Count("bookings", filter=Q(bookings__status="requested")),
    ).only("pk", "name", "branch_label").order_by("-requests", "covered", "name", "branch_label")
    hq = is_system_admin(request)
    if hq:
        for shop in shops:
            shop.login_link = settings.ADMIN_CUSTOM_ORIGIN + reverse("partner_admin:login") + "?" + urlencode({"partner_id": shop.pk})
    return render(request, "core/workshop_setup.html", {
        **desk_context(request, "매장 시작 설정"), "shops": shops, "counts": counts(ids, hq),
        "staff_add": reverse("admin:core_partnerstaff_add") if hq else None,
        "staff_list": reverse("admin:core_partnerstaff_changelist") if hq else None,
        "uncovered": sum(s.hours_set and not s.covered for s in shops),
    })

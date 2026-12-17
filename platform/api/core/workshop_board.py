"""Live, shop-scoped work allocation. Scheduling and order transitions stay separate."""
import re
from collections import defaultdict

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Case, CharField, Count, F, Q, Value, When, Window
from django.db.models.functions import Coalesce, NullIf, Trim
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_http_methods

from .models import Partner, PartnerBooking, PartnerWorkOrder as Order, PartnerWorkResource as Resource
from .workshop_views import ACTIVE_WORK
from .workshop_assignment import check_assignment, lock_shop, sync_booking_assignment


class AssignmentForm(forms.Form):
    work_order_id = forms.IntegerField(min_value=1, max_value=2**63 - 1)
    version = forms.CharField(max_length=50)
    technician_name = forms.CharField(max_length=100, required=False)
    bay = forms.IntegerField(min_value=1, max_value=2**63 - 1, required=False)

    def clean_version(self):
        try:
            value = parse_datetime(self.cleaned_data["version"])
        except ValueError:
            value = None
        if value is None:
            raise forms.ValidationError("수정 시각을 확인해 주세요.")
        return value

    def clean(self):
        if not all(key in self.data for key in ("technician_name", "bay")):
            raise forms.ValidationError("배정 내용을 확인해 주세요.")
        return super().clean()


@transaction.atomic
def _assign(request, shop_ids, site):
    form = AssignmentForm(request.POST)
    if not form.is_valid():
        return 400, "담당자와 작업대를 다시 확인해 주세요."
    fields = form.cleaned_data
    partner_id = get_object_or_404(
        Order.objects.only("partner_id"), pk=fields["work_order_id"], partner_id__in=shop_ids,
    ).partner_id
    lock_shop(partner_id)
    order = get_object_or_404(
        Order.objects.select_for_update(), pk=fields["work_order_id"], partner_id=partner_id,
    )
    if order.status not in ACTIVE_WORK or fields["version"] != order.updated_at:
        return 409, "다른 화면에서 변경된 작업입니다. 최신 작업 내용을 확인하고 다시 배정해 주세요."
    booking = None
    if order.booking_id:
        # A customer cancellation changes the booking, not the order version.
        booking = get_object_or_404(
            PartnerBooking.objects.select_for_update(),
            pk=order.booking_id, partner_id=order.partner_id,
        )
        if booking.status == PartnerBooking.Status.CANCELLED:
            return 409, "연결된 예약이 취소되어 배정을 변경할 수 없습니다. 작업지시를 확인해 주세요."

    # A job can have one resource FK. A bay takes that slot while the technician
    # is stored by name; without a bay we retain the registered technician FK.
    name = fields["technician_name"]
    resources = Resource.objects.select_for_update().filter(partner_id=order.partner_id)
    technician = None
    if name:
        technician = resources.filter(kind=Resource.Kind.TECHNICIAN, name=name).first()
        if technician and not technician.is_active:
            return 400, "현재 사용 중인 정비사를 선택해 주세요."
    if fields["bay"]:
        resource = resources.filter(pk=fields["bay"], kind=Resource.Kind.BAY, is_active=True).first()
        if not resource:
            return 400, "해당 업체에서 사용 중인 작업대를 선택해 주세요."
    else:
        resource = technician
    new_id = resource.pk if resource else None
    if (order.technician_name, order.assigned_resource_id) == (name, new_id):
        return 200, "이미 같은 배정입니다."
    try:
        check_assignment(order.partner_id, booking, order.pk, resource, name)
    except ValidationError as exc:
        return 409, exc.messages[0]
    old = order.assigned_resource
    previous = str(old) if old and old.partner_id == order.partner_id else "없음"
    before = order.technician_name or "없음"
    order.technician_name = name
    order.assigned_resource = resource
    order.save(update_fields=["technician_name", "assigned_resource", "updated_at"])
    sync_booking_assignment(order, booking)
    site.get_model_admin(Order).log_change(
        request, order,
        f"작업 현황판에서 배정 변경. 담당 {before} → {name or '없음'}, 자원 {previous} → {resource or '없음'}",
    )
    return 200, f"작업 #{order.pk} 배정을 저장했습니다."


def _jobs(shop_ids):
    def resource_name(kind):
        return Case(
            When(assigned_resource__partner_id=F("partner_id"), assigned_resource__kind=kind,
                 then=F("assigned_resource__name")),
            default=Value(""), output_field=CharField(),
        )
    return Order.objects.filter(partner_id__in=shop_ids, status__in=ACTIVE_WORK).annotate(
        booking_cancelled=Q(booking__status=PartnerBooking.Status.CANCELLED),
        technician=Coalesce(NullIf(Trim("technician_name"), Value("")), resource_name(Resource.Kind.TECHNICIAN)),
        bay_name=resource_name(Resource.Kind.BAY),
    )


@require_http_methods(["GET", "POST"])
def workshop_board(request):
    from .partner_admin import partner_admin_site as site, staff_partners

    shops = list(Partner.objects.filter(pk__in=staff_partners(request, booking=True))
                 .only("name", "branch_label").order_by("name", "branch_label"))
    if not shops:
        raise PermissionDenied
    selected = request.GET.get("partner", "")
    shop_ids = [s.pk for s in shops if not selected or str(s.pk) == selected]
    if not shop_ids:
        raise Http404
    code, error = 200, ""
    if request.method == "POST":
        code, note = _assign(request, shop_ids, site)
        if code == 200:
            messages.success(request, note)
            return redirect(request.get_full_path())
        error = note

    jobs = _jobs(shop_ids)
    status = request.GET.get("status", "")
    if status in ACTIVE_WORK:
        jobs = jobs.filter(status=status)
    query = request.GET.get("q", "").strip()[:100]
    if query:
        term = Q(plate_number__icontains=query) | Q(vehicle_model__icontains=query)
        term |= Q(technician__icontains=query) | Q(bay_name__icontains=query)
        order_id = re.fullmatch(r"(?:#|WO-(?:[0-9]{6}-)?)?([0-9]{1,18})", query, re.I)
        if order_id:
            term |= Q(pk=int(order_id[1]))
        jobs = jobs.filter(term)
    group = "bay_name" if request.GET.get("group") == "bay" else "technician"
    missing = request.GET.get("unassigned") == "1"
    if missing:
        jobs = jobs.filter(**{group: ""})
    jobs = jobs.annotate(
        group_count=Window(Count("pk"), partition_by=[F("partner_id"), F(group)])
    ).select_related("partner", "booking").defer(
        "partner__storefront_photo_data", "partner__representative_photo_data"
    ).order_by("partner_id", group, "created_at", "pk")
    page = Paginator(jobs, 48).get_page(request.GET.get("page"))

    technicians, bays = defaultdict(list), defaultdict(list)
    for resource in Resource.objects.filter(partner_id__in=shop_ids, is_active=True).order_by("name"):
        (bays if resource.kind == Resource.Kind.BAY else technicians)[resource.partner_id].append(resource)
    for job in page:
        job.lane = (job.partner, getattr(job, group))
        job.bays = bays[job.partner_id]
        job.technicians = technicians[job.partner_id]
    request.current_app = site.name
    return render(request, "core/workshop_board.html", {
        **site.each_context(request), "title": "정비 작업 현황판",
        "shops": shops, "selected": selected, "page": page, "query": query,
        "statuses": ACTIVE_WORK, "status": status, "missing": missing,
        "by_bay": group == "bay_name", "assignment_error": error,
    }, status=code)

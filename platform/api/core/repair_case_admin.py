"""Superuser review of repair summaries, separate from the partner portal."""
import re

from django import forms
from django.conf import settings
from django.contrib import admin
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.utils.html import format_html, format_html_join
from django.utils.text import Truncator

from .mini_doctor import PRIVATE
from .models import DoctorReview, PartnerWorkOrder, RepairCase
from .repair_knowledge import source_stamp
from .vehicle_brands import vehicle_catalog


def _signature(case):
    snapshot = (case.pk, case.updated_at.isoformat(), case.status, case.source_stamp, source_stamp(case))
    return salted_hmac("core.repair_case.review", repr(snapshot), algorithm="sha256").hexdigest()


class RepairCaseForm(forms.ModelForm):
    source_signature = forms.CharField(widget=forms.HiddenInput, required=False)

    class Meta:
        model = RepairCase
        fields = (
            "manufacturer", "model_name", "vehicle_code", "model_year", "question", "outcome",
            "resolved", "rights_ref", "allow_ai", "allow_training", "status",
        )
        widgets = {
            "manufacturer": forms.Select(choices=[("", "제조사 선택")] + [(b, b) for b in vehicle_catalog]),
            "model_name": forms.Select(choices=[("", "차종 선택")] + [
                (brand, [(name, name) for name in models])
                for brand, models in {
                    **vehicle_catalog, "MINI": [*vehicle_catalog["MINI"], "쿠퍼", "3도어", "5도어"]
                }.items()
            ]),
            "question": forms.Textarea(attrs={"rows": 2}),
            "outcome": forms.Textarea(attrs={"rows": 3}),
        }
        help_texts = {
            "vehicle_code": "MINI는 확인된 차대 코드(예 F56)를 입력하세요. 다른 제조사는 비워 두세요.",
            "status": "철회하면 요약과 증빙 번호가 지워지고 AI 답변 참고와 학습 자료 제공이 중단됩니다.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.initial["source_signature"] = _signature(self.instance)
            prefix = "partner" if self.instance.work_order_id else "direct"
            self.fields["rights_ref"].help_text = f"{prefix}:ticket-001 형식으로 입력하세요."

    def clean(self):
        data = super().clean()
        if data.get("status") == RepairCase.Status.APPROVED and not constant_time_compare(
            data.get("source_signature", ""), self.initial["source_signature"]
        ):
            raise forms.ValidationError("원본이나 검토 내용이 변경됐습니다. 화면을 새로 고친 뒤 다시 검토해 주세요.")
        return data


def _excerpt(text, identifiers=()):
    # The same contact details can also occur in the free-text fields.
    value = text[:1024]
    for item in identifiers:
        if item.strip():
            value = value.replace(item.strip(), "[삭제]")
    value = PRIVATE.sub("[삭제]", value)
    value = re.sub(r"(?:\d[ .()-]*){8,}", "[삭제]", value)
    return Truncator(value.strip()).chars(300) or "내용 없음"


@admin.register(RepairCase)
class RepairCaseAdmin(admin.ModelAdmin):
    form = RepairCaseForm
    actions = None
    list_display = ("case_number", "origin", "status", "manufacturer", "model_name",
                    "resolved", "allow_ai", "allow_training", "updated_at")
    list_filter = ("status", "allow_ai", "allow_training")
    search_fields = ("=pk", "manufacturer", "model_name", "vehicle_code", "question", "rights_ref")
    readonly_fields = ("origin", "source_preview", "reviewed_by", "reviewed_at", "created_at", "updated_at")
    fieldsets = (
        ("원본 확인", {"fields": ("origin", "source_preview", "source_signature")}),
        ("비식별 요약", {
            "description": "이름, 연락처, 차량번호 등 개인정보를 빼고 실제로 확인한 내용만 직접 작성하세요.",
            "fields": ("manufacturer", "model_name", "vehicle_code", "model_year", "question", "outcome"),
        }),
        ("승인 및 철회", {
            "description": "이용 허락을 확인한 범위만 선택하세요. AI 답변 참고와 학습 자료 제공은 별도입니다.",
            "fields": ("resolved", "rights_ref", "allow_ai", "allow_training", "status"),
        }),
        ("검토 기록", {"fields": ("reviewed_by", "reviewed_at", "created_at", "updated_at")}),
    )

    def changelist_view(self, request, extra_context=None):
        state = "승인 사례 AI 참고 켜짐" if settings.MINI_DOCTOR_CASES_ENABLED else "AI 참고 꺼짐"
        return super().changelist_view(request, {
            **(extra_context or {}), "title": f"미니박사 정비 사례 · {state}",
        })

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    has_change_permission = has_view_permission

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_object(self, request, object_id, from_field=None):
        case = super().get_object(request, object_id, from_field)
        if case is None or request.method != "POST" or not self.has_change_permission(request, case):
            return case
        # Django wraps admin changes in atomic(). Lock the source before the case,
        # matching source update order, and verify both are still linked.
        source = PartnerWorkOrder if case.work_order_id else DoctorReview
        if not source.objects.select_for_update().filter(pk=case.work_order_id or case.report_id).exists():
            return None
        return RepairCase.objects.select_for_update().filter(
            pk=case.pk, work_order_id=case.work_order_id, report_id=case.report_id,
        ).first()

    @admin.display(description="사례 번호", ordering="pk")
    def case_number(self, obj):
        return obj.pk

    @admin.display(description="출처")
    def origin(self, obj):
        return "업체 정비 기록" if obj.work_order_id else "회원 공유 질문"

    @admin.display(description="원본 발췌")
    def source_preview(self, obj):
        identifiers = ()
        if obj.work_order_id:
            order = obj.work_order
            identifiers = (order.customer_name, order.contact_phone, order.plate_number, order.technician_name)
            rows = (("증상", order.customer_concern), ("점검", order.inspection_notes), ("작업", order.work_notes))
        else:
            rows = (("공유 질문", "" if obj.report.helpful else obj.report.question),)
        preview = format_html_join("", "<div><strong>{}</strong> {}</div>",
                                   ((label, _excerpt(text, identifiers)) for label, text in rows))
        if obj.report_id and not obj.report.done:
            return format_html('{}<div><a href="{}">공유 질문 먼저 검토하기</a></div>', preview,
                               reverse("admin:core_doctorreview_change", args=[obj.report_id]))
        return preview

    def save_model(self, request, obj, form, change):
        if obj.status == RepairCase.Status.APPROVED:
            obj.reviewed_by = request.user
            obj.reviewed_at = timezone.now()
        super().save_model(request, obj, form, change)

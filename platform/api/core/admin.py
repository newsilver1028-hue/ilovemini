from base64 import b64encode
from datetime import date, datetime, time, timedelta
from io import BytesIO
from PIL import Image, ImageOps
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.template.response import TemplateResponse
from django.http import HttpResponseRedirect
from django.utils.html import format_html
from django import forms
from .cafe_admin import CafeMemberAdminMixin, CafeStatusFilter
from .cafe_members import STATUS_LABELS, cafe_nickname, cafe_status
from django.contrib import admin
from django.contrib import messages
from django.contrib.admin.widgets import AdminDateWidget, AdminSplitDateTime
from django.contrib.auth.models import Group
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.db import models, transaction
from django.db.models import IntegerField, OuterRef, Subquery, Sum, Value
from django.db.models import Count
from django.db.models.functions import Coalesce
from django.http import JsonResponse
from django.urls import path, reverse
from django.utils import timezone
from .operations_metrics import BookingAttentionFilter, ShopSegment, PROFILE_FIELDS, broken_orders
from .access_decisions import AccessDecisionForm, approval_error
from .member_display import member_nickname, member_label, MemberAutocompleteView, MemberAutocompleteSelect
from .media_views import uploaded_image_url

from .models import (
    LedgerEntry, Notice, Offer, Partner, PartnerImage, PartnerReview, PartnerStaff, PartnerAccessRequest, PushDevice, Reminder, Vehicle, VehiclePlateHistory,
    VehicleOwnership, VehicleTransferCode, AttendanceCheckin, PointTransaction, PointRedemptionRequest,
    SeasonBanner, AppContent, AppRelease, MemberPreference, RecordCorrectionRequest, AppReviewAccount, AppleIdentity,
    PartnerServiceCategoryOption, PartnerBooking, AppRuntimeSettings,
)


admin.site.site_header = "아이러브미니 운영 관리"
admin.site.site_title = "ILOVEMINI 운영자"
admin.site.index_title = "앱 콘텐츠와 회원 데이터 관리"

@admin.register(AppRuntimeSettings)
class AppRuntimeSettingsAdmin(admin.ModelAdmin):
    fields = ('refresh_interval_seconds','show_demo_products')
    list_display = ('__str__','refresh_interval_seconds','show_demo_products')
    def has_add_permission(self, request):
        return not AppRuntimeSettings.objects.exists() and super().has_add_permission(request)
    def has_delete_permission(self, request, obj=None):
        return False


class AdminCalendarMixin:
    """Add date pickers to forms and a small date browser to each model list."""

    change_list_template = "admin/core/change_list_with_calendar.html"

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        if field is None:
            return None
        if isinstance(db_field, models.DateTimeField):
            previous = getattr(field.widget, "widgets", ())
            widget = AdminSplitDateTime()
            for new_widget, old_widget in zip(widget.widgets, previous):
                new_widget.attrs.update(old_widget.attrs)
            field.widget = widget
        elif isinstance(db_field, models.DateField):
            attrs = dict(getattr(field.widget, "attrs", {}))
            field.widget = AdminDateWidget(attrs=attrs)
        return field

    def get_changelist_instance(self, request):
        changelist = super().get_changelist_instance(request)
        if not self.has_change_permission(request):
            changelist.title = str(self.model._meta.verbose_name_plural)
        return changelist

    def changelist_view(self, request, extra_context=None):
        context = dict(extra_context or {})
        if not self.has_change_permission(request):
            # Django builds "Select %s to view" for read-only models. Use the
            # plain model label in both the page heading and browser tab title.
            context["title"] = str(self.model._meta.verbose_name_plural)
        # The calendar template tag uses the permission-filtered ChangeList.
        return super().changelist_view(request, extra_context=context)


class NoticeAdminForm(forms.ModelForm):
    class Meta:
        model = Notice
        fields = "__all__"

    def clean(self):
        cleaned = super().clean()
        published_at = cleaned.get("published_at")
        expires_at = cleaned.get("expires_at")
        if published_at and expires_at and expires_at <= published_at:
            self.add_error("expires_at", "종료 시각은 게시 시각보다 늦어야 합니다.")
        return cleaned


def _apply_admin_image_upload(form, cleaned, upload_field, data_field, content_type_field, clear_field):
    upload = cleaned.get(upload_field)
    clear = cleaned.get(clear_field)
    if upload and clear:
        form.add_error(clear_field, "새 파일을 첨부하거나 기존 파일을 제거하는 작업 중 하나만 선택해 주세요.")
        return
    if clear:
        setattr(form.instance, data_field, None)
        setattr(form.instance, content_type_field, "")
        return
    if not upload:
        return
    if upload.size > 5 * 1024 * 1024:
        form.add_error(upload_field, "이미지는 5MB 이하로 첨부해 주세요.")
        return
    data = upload.read()
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        form.add_error(upload_field, "PNG, JPEG, WebP 이미지 파일만 첨부할 수 있습니다.")
        return
    setattr(form.instance, data_field, data)
    setattr(form.instance, content_type_field, mime)


class PartnerAdminForm(forms.ModelForm):
    logo_upload = forms.FileField(
        label="업체 로고 파일", required=False,
        help_text="권장 512×512px 정사각형, PNG·JPEG·WebP, 최대 5MB. 가로형도 비율을 유지합니다. 새 파일을 선택하고 저장하면 교체됩니다.",
        widget=forms.FileInput(attrs={"accept": "image/png,image/jpeg,image/webp"}),
    )
    clear_logo = forms.BooleanField(label="업체 로고 삭제", required=False,
        help_text="체크하고 저장하면 앱에 기본 아이콘이 표시됩니다.")
    description = forms.CharField(label="업체 소개 글", required=False,
        help_text="앱의 업체 상세 → 사진 아래 ‘업체 소개’에 표시됩니다. 소개 문구를 자유롭게 작성하세요.",
        widget=forms.Textarea(attrs={"rows": 6, "cols": 70, "placeholder": "매장의 특징, 전문 서비스, 고객에게 전하고 싶은 내용을 작성하세요."}))
    business_info = forms.CharField(label="매장 상세 안내", required=False,
        help_text="앱의 업체 상세 → ‘업체 정보’에 표시됩니다. 방문·주차·이용 안내 등을 작성하세요.",
        widget=forms.Textarea(attrs={"rows": 5, "cols": 70}))
    storefront_photo_url = forms.URLField(label="대표 사진 주소 (선택)", required=False,
        help_text="사진 파일 첨부는 아래 ‘매장 사진’에서 가능합니다. 권장 1200×900px(4:3), 최소 800×600px. 주소가 있는 대표 사진만 입력하세요.")
    representative_photo_url = forms.URLField(label="대표자 사진 주소", required=False,
        help_text="권장 800×800px(1:1) 정사각형, 최소 400×400px. 얼굴이 중앙에 오도록 준비해 주세요.")
    storefront_photo_upload = forms.FileField(label="매장 대표 사진 파일", required=False,
        help_text="권장 1200×900px(4:3), 최소 800×600px. PNG, JPEG, WebP, 최대 5MB. 선택하면 사진 주소보다 첨부 파일이 우선 표시됩니다.",
        widget=forms.ClearableFileInput(attrs={"accept": "image/png,image/jpeg,image/webp"}))
    clear_storefront_photo_upload = forms.BooleanField(label="첨부한 매장 사진 제거", required=False)
    representative_photo_upload = forms.FileField(label="대표자 사진 파일", required=False,
        help_text="권장 800×800px(1:1), 최소 400×400px. PNG, JPEG, WebP, 최대 5MB. 선택하면 사진 주소보다 첨부 파일이 우선 표시됩니다.",
        widget=forms.ClearableFileInput(attrs={"accept": "image/png,image/jpeg,image/webp"}))
    clear_representative_photo_upload = forms.BooleanField(label="첨부한 대표자 사진 제거", required=False)
    service_categories = forms.MultipleChoiceField(
        label="서비스 분야",
        required=False,
        help_text="분야를 선택하세요. 아래 ‘+ 분야 추가’에서 새 선택 항목을 등록할 수 있습니다.",
        widget=forms.CheckboxSelectMultiple(attrs={"class": "partner-service-categories"}),
    )

    class Meta:
        model = Partner
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "service_categories" not in self.fields:
            return
        existing = self.initial.get("service_categories", [])
        options = list(PartnerServiceCategoryOption.objects.filter(is_active=True).values_list("name", flat=True))
        if isinstance(existing, list):
            options = list(dict.fromkeys([*options, *existing]))
            self.fields["service_categories"].initial = existing
        self.fields["service_categories"].choices = [(name, name) for name in options]

    def clean_service_categories(self):
        return list(dict.fromkeys(self.cleaned_data["service_categories"]))

    def clean_logo_upload(self):
        upload = self.cleaned_data.get("logo_upload")
        if not upload:
            return None
        if upload.size > 5 * 1024 * 1024:
            raise forms.ValidationError("로고는 5MB 이하로 첨부해 주세요.")
        try:
            with Image.open(upload, formats=("PNG", "JPEG", "WEBP")) as image:
                if image.width * image.height > 16_000_000:
                    raise forms.ValidationError("로고는 1,600만 화소 이하로 첨부해 주세요.")
                if getattr(image, "is_animated", False):
                    raise forms.ValidationError("움직이지 않는 로고 한 장을 선택해 주세요.")
                image.thumbnail((256, 256), Image.Resampling.LANCZOS)
                logo = ImageOps.exif_transpose(image).convert("RGBA")
                logo.info.clear()
                output = BytesIO()
                logo.save(output, format="PNG")
                return output.getvalue()
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as error:
            raise forms.ValidationError("로고를 읽을 수 없습니다. PNG, JPEG, WebP 파일을 확인해 주세요.") from error

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("logo_upload") and cleaned.get("clear_logo"):
            self.add_error("clear_logo", "로고 교체와 삭제 중 하나만 선택해 주세요.")
        elif cleaned.get("logo_upload"):
            self.instance.logo_data = cleaned["logo_upload"]
        elif cleaned.get("clear_logo") and "logo_upload" not in self.errors:
            self.instance.logo_data = None
        _apply_admin_image_upload(self, cleaned, "storefront_photo_upload", "storefront_photo_data", "storefront_photo_content_type", "clear_storefront_photo_upload")
        _apply_admin_image_upload(self, cleaned, "representative_photo_upload", "representative_photo_data", "representative_photo_content_type", "clear_representative_photo_upload")
        return cleaned

    class Media:
        js = ("core/partner_service_categories.js", "core/partner_logo.js")


class OfferAdminForm(forms.ModelForm):
    class Meta:
        model = Offer
        fields = "__all__"

    def clean(self):
        cleaned = super().clean()
        starts_at = cleaned.get("starts_at")
        ends_at = cleaned.get("ends_at")
        if starts_at and ends_at and ends_at <= starts_at:
            self.add_error("ends_at", "종료 시각은 시작 시각보다 늦어야 합니다.")
        return cleaned


@admin.register(Vehicle)
class VehicleAdmin(AdminCalendarMixin, admin.ModelAdmin):
    list_display = ("id", "current_owner", "model_name", "plate_number", "model_year", "current_odometer_km", "public_id", "created_at")
    list_filter = ("model_year",)
    search_fields = ("ownerships__user__username", "ownerships__user__email", "model_name", "nickname", "generation", "plate_number", "vin_hash")
    readonly_fields = ("public_id", "created_at")
    date_hierarchy = "created_at"

    @admin.display(description="현재 등록 사용자")
    def current_owner(self, obj):
        owner = obj.owner
        return member_nickname(owner) if owner else "미지정"

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    def has_delete_permission(self, request, obj=None):
        if obj and obj.ledger_entries.filter(source=LedgerEntry.Source.PARTNER).exists():
            return False
        return super().has_delete_permission(request, obj)


@admin.register(VehiclePlateHistory)
class VehiclePlateHistoryAdmin(AdminCalendarMixin, admin.ModelAdmin):
    list_display = ("vehicle", "plate_number", "started_at", "ended_at", "changed_by_nickname")
    search_fields = ("plate_number", "vehicle__model_name", "changed_by__username", "changed_by__naver_identity__cafe_nickname", "changed_by__apple_identity__cafe_nickname")
    readonly_fields = tuple(field.name for field in VehiclePlateHistory._meta.fields)
    date_hierarchy = "started_at"

    @admin.display(description="변경 담당자")
    def changed_by_nickname(self, obj):
        return member_nickname(obj.changed_by) if obj.changed_by else "—"

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions


@admin.register(VehicleOwnership)
class VehicleOwnershipAdmin(AdminCalendarMixin, admin.ModelAdmin):
    list_display = ("vehicle", "member_nickname", "relationship", "started_at", "ended_at", "verification_method", "verification_status")
    list_filter = ("relationship", "verification_status", "verification_method")
    search_fields = ("vehicle__model_name", "user__username", "user__email", "user__naver_identity__cafe_nickname", "user__apple_identity__cafe_nickname")
    readonly_fields = tuple(field.name for field in VehicleOwnership._meta.fields)
    date_hierarchy = "started_at"

    @admin.display(description="회원 닉네임")
    def member_nickname(self, obj):
        return member_nickname(obj.user)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(LedgerEntry)
class LedgerEntryAdmin(AdminCalendarMixin, admin.ModelAdmin):
    list_display = ("entry_date", "vehicle", "kind", "source", "partner", "gross_amount_display", "amount_krw", "payment_method_display", "odometer_km", "description")
    list_filter = ("source", "partner", "kind", "entry_date")
    search_fields = ("vehicle__model_name", "vehicle__nickname", "description", "part_number")
    date_hierarchy = "entry_date"

    @admin.display(description="정비 총액(원)", ordering="gross_amount_krw")
    def gross_amount_display(self, obj):
        amount = obj.gross_amount_krw if obj.gross_amount_krw is not None else obj.amount_krw
        return f"{amount:,}"

    @admin.display(description="결제 수단")
    def payment_method_display(self, obj):
        return obj.get_payment_method_display() if obj.payment_method else "미기록(이전 앱)"

    def get_readonly_fields(self, request, obj=None):
        if obj and obj.source == LedgerEntry.Source.PARTNER:
            return tuple(field.name for field in LedgerEntry._meta.fields)
        return ("source", "partner", "verified_by", "verified_at", "record_hash", "corrects", "correction_reason", "created_at")

    def has_delete_permission(self, request, obj=None):
        if obj and obj.source == LedgerEntry.Source.PARTNER:
            return False
        return super().has_delete_permission(request, obj)

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    def delete_queryset(self, request, queryset):
        queryset.exclude(source=LedgerEntry.Source.PARTNER).delete()


@admin.register(Reminder)
class ReminderAdmin(AdminCalendarMixin, admin.ModelAdmin):
    list_display = ("title", "vehicle", "due_date", "due_odometer_km", "completed_at", "notification_sent_at")
    list_filter = ("completed_at", "due_date")
    search_fields = ("title", "vehicle__model_name", "vehicle__nickname")
    date_hierarchy = "created_at"
    readonly_fields = ("created_at", "notification_sent_at")


@admin.register(AttendanceCheckin)
class AttendanceCheckinAdmin(AdminCalendarMixin, admin.ModelAdmin):
    list_display = ("checkin_date", "member", "points_awarded", "created_at")
    list_filter = ("checkin_date",)
    search_fields = ("user__username", "user__email", "user__naver_identity__nickname", "user__naver_identity__cafe_nickname", "user__apple_identity__cafe_nickname")
    list_select_related = ("user__naver_identity", "user__apple_identity")
    readonly_fields = tuple(field.name for field in AttendanceCheckin._meta.fields)
    date_hierarchy = "checkin_date"

    @admin.display(description="회원")
    def member(self, obj):
        return member_nickname(obj.user)

    def has_add_permission(self, request): return False
    def has_change_permission(self, request, obj=None): return False
    def has_delete_permission(self, request, obj=None): return False


@admin.register(PointTransaction)
class PointTransactionAdmin(AdminCalendarMixin, admin.ModelAdmin):
    list_display = ("created_at", "member", "transaction_type", "points_delta", "partner_detail", "ledger_detail", "memo")
    list_display_links = ("created_at",)
    list_filter = ("transaction_type", "created_at", "partner")
    search_fields = ("user__username", "user__email", "user__naver_identity__nickname", "user__naver_identity__cafe_nickname", "user__apple_identity__cafe_nickname", "memo", "idempotency_key")
    list_select_related = ("user__naver_identity", "user__apple_identity", "partner", "ledger_entry__vehicle")
    readonly_fields = (
        "member_detail", "transaction_type", "points_delta", "created_at", "available_at",
        "partner_detail", "ledger_detail", "redemption_details", "memo", "idempotency_key",
    )
    fieldsets = (
        ("회원", {"fields": ("member_detail",)}),
        ("포인트 거래", {"fields": ("transaction_type", "points_delta", "created_at", "available_at", "memo")}),
        ("사용처 및 연결 기록", {"fields": ("partner_detail", "ledger_detail", "redemption_details")}),
        ("시스템 정보", {"fields": ("idempotency_key",)}),
    )
    list_per_page = 50
    date_hierarchy = "created_at"

    @admin.display(description="회원 닉네임 / 식별번호")
    def member(self, obj):
        return format_html(
            '<a href="{}">{} · 회원 #{}</a>',
            reverse("admin:auth_user_change", args=[obj.user_id]),
            member_nickname(obj.user), obj.user_id,
        )

    @admin.display(description="회원 닉네임 / 식별번호", ordering="user_id")
    def member_detail(self, obj):
        return self.member(obj)

    @admin.display(description="사용 업체")
    def partner_detail(self, obj):
        if not obj.partner_id:
            return "업체 거래 아님"
        return format_html(
            '<a href="{}">{}{}</a>',
            reverse("admin:core_partner_change", args=[obj.partner_id]),
            obj.partner.name,
            f" · {obj.partner.branch_label}" if obj.partner.branch_label else "",
        )

    @admin.display(description="연결된 차계부 / 정비 기록")
    def ledger_detail(self, obj):
        entry = obj.ledger_entry
        if not entry:
            return "연결된 정비 기록 없음"
        vehicle = entry.vehicle
        title = f"{entry.entry_date:%Y-%m-%d} · {vehicle.plate_number or '번호 미등록'} · {entry.get_kind_display()}"
        odometer = f"{entry.odometer_km:,}km" if entry.odometer_km is not None else "주행거리 미등록"
        amount = f"{entry.amount_krw:,}"
        return format_html(
            '<a href="{}">{} · {}원 · {}</a>',
            reverse("admin:core_ledgerentry_change", args=[entry.pk]),
            title, amount, odometer,
        )

    @admin.display(description="포인트 사용 요청 상세")
    def redemption_details(self, obj):
        requests = list(obj.redemption_requests.select_related("partner").order_by("-created_at"))
        if not requests:
            return "연결된 포인트 사용 요청 없음"
        lines = []
        for point_request in requests:
            completed = timezone.localtime(point_request.completed_at).strftime("%Y-%m-%d %H:%M:%S") if point_request.completed_at else "미완료"
            label = (
                f"{point_request.partner.name} · {point_request.get_status_display()} · "
                f"요청 {point_request.points_requested:,}P · 결제 {point_request.payment_amount_krw:,}원 · "
                f"요청 {timezone.localtime(point_request.created_at):%Y-%m-%d %H:%M:%S} · 완료 {completed}"
            )
            lines.append(format_html(
                '<a href="{}">{}</a>',
                reverse("admin:core_pointredemptionrequest_change", args=[point_request.pk]), label,
            ))
        return format_html("<br>".join("{}" for _ in lines), *lines)

    def has_add_permission(self, request): return False
    def has_change_permission(self, request, obj=None): return False
    def has_delete_permission(self, request, obj=None): return False


@admin.register(PointRedemptionRequest)
class PointRedemptionRequestAdmin(AdminCalendarMixin, admin.ModelAdmin):
    list_display = ("created_at", "member_nickname", "partner", "payment_amount_krw", "points_requested", "status", "expires_at", "responded_at", "completed_at")
    list_filter = ("status", "created_at", "partner")
    search_fields = ("member__username", "member__email", "member__naver_identity__nickname", "member__naver_identity__cafe_nickname", "member__apple_identity__cafe_nickname", "partner__name", "partner__branch_label")
    list_select_related = ("member__naver_identity", "member__apple_identity", "partner", "transaction")
    readonly_fields = tuple(field.name for field in PointRedemptionRequest._meta.fields)
    date_hierarchy = "created_at"

    @admin.display(description="회원")
    def member_nickname(self, obj):
        return member_nickname(obj.member)

    def has_add_permission(self, request): return False
    def has_change_permission(self, request, obj=None): return False
    def has_delete_permission(self, request, obj=None): return False


class OfferInline(admin.TabularInline):
    model = Offer
    form = OfferAdminForm
    extra = 0
    fields = ("title", "is_active", "starts_at", "ends_at", "description", "redemption_instructions")


@admin.register(Notice)
class NoticeAdmin(AdminCalendarMixin, admin.ModelAdmin):
    form = NoticeAdminForm
    list_display = ("title", "category", "is_published", "is_pinned", "published_at", "expires_at")
    list_editable = ("is_published", "is_pinned")
    list_filter = ("is_published", "is_pinned", "category")
    search_fields = ("title", "summary", "body")
    date_hierarchy = "published_at"
    save_on_top = True
    fieldsets = (
        ("공지 내용", {"fields": ("title", "summary", "body", "category", "original_url")}),
        ("게시 일정 및 노출", {"fields": ("published_at", "expires_at", "is_published", "is_pinned")}),
    )


class PartnerImageAdminForm(forms.ModelForm):
    upload = forms.FileField(label="소개 이미지 첨부", required=False,
        help_text="권장 1200×900px(4:3), 최소 800×600px. PNG, JPEG, WebP 파일, 최대 5MB. 기존 이미지를 바꾸려면 새 파일을 선택하세요.",
        widget=forms.ClearableFileInput(attrs={"accept": "image/png,image/jpeg,image/webp"}))

    class Meta:
        model = PartnerImage
        fields = ("partner", "caption", "display_order")

    def clean(self):
        cleaned = super().clean()
        upload = cleaned.get("upload")
        if upload:
            if upload.size > 5 * 1024 * 1024:
                self.add_error("upload", "이미지는 5MB 이하로 첨부해 주세요.")
                return cleaned
            data = upload.read()
            mime = ""
            if data.startswith(b"\x89PNG\r\n\x1a\n"):
                mime = "image/png"
            elif data.startswith(b"\xff\xd8\xff"):
                mime = "image/jpeg"
            elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
                mime = "image/webp"
            if not mime:
                self.add_error("upload", "PNG, JPEG, WebP 이미지 파일만 첨부할 수 있습니다.")
            else:
                self.instance.image_data = data
                self.instance.content_type = mime
        elif not self.instance.pk:
            self.add_error("upload", "소개 이미지 파일을 첨부해 주세요.")
        return cleaned


class PartnerImageInline(admin.TabularInline):
    model = PartnerImage
    form = PartnerImageAdminForm
    fields = ("preview", "upload", "caption", "display_order")
    readonly_fields = ("preview",)
    extra = 1
    verbose_name = "매장 사진"
    verbose_name_plural = "매장 사진 · 파일 첨부 및 교체"

    @admin.display(description="현재 이미지")
    def preview(self, obj):
        if not obj.pk:
            return "저장 후 표시됩니다."
        return format_html('<img src="/api/partners/{}/images/{}/" style="max-width:180px;max-height:120px" alt="업체 소개 이미지">', obj.partner_id, obj.pk)


@admin.register(PartnerImage)
class PartnerImageAdmin(AdminCalendarMixin, admin.ModelAdmin):
    form = PartnerImageAdminForm
    list_display = ("partner", "caption", "display_order")
    list_filter = ("partner",)
    fields = ("partner", "upload", "caption", "display_order")



@admin.register(Partner)
class PartnerAdmin(AdminCalendarMixin, admin.ModelAdmin):
    form = PartnerAdminForm

    def get_list_display(self, request):
        columns = super().get_list_display(request)
        return (*columns, "schedule_link") if request.user.is_superuser else columns

    @admin.display(description="주간 예약")
    def schedule_link(self, obj):
        if not obj.is_active:
            return "비활성"
        return format_html(
            '<a href="{}?partner_id__exact={}">예약 시간 관리</a>',
            reverse("partner_admin:core_partnerweeklyschedule_changelist"), obj.pk,
        )

    @admin.display(description="앱 안내 누락")
    def profile_check(self, obj):
        missing = [label for key, label in PROFILE_FIELDS.items() if not getattr(obj, key).strip()]
        return " · ".join(missing) if missing else "입력 완료"

    list_display = ("name", "branch_label", "region", "profile_check", "is_active", "booking_enabled", "is_sponsored", "display_order")
    list_editable = ("is_active", "booking_enabled", "is_sponsored", "display_order")
    list_filter = (ShopSegment, "is_active", "booking_enabled", "is_sponsored", "region")
    search_fields = ("name", "branch_label", "region", "description", "address")
    save_on_top = True
    inlines = (PartnerImageInline, OfferInline)
    readonly_fields = ("logo_preview", "storefront_upload_status", "representative_upload_status")
    fieldsets = (
        ("업체 기본 정보", {"fields": ("name", "branch_label", "region", "service_categories")}),
        ("업체 로고", {"description": "앱 협력업체 목록의 업체명 앞에 표시됩니다. 저장 후 앱에서 목록을 아래로 당겨 새로고침하세요. 매장 사진과 별도로 관리됩니다.",
                     "fields": ("logo_preview", "logo_upload", "clear_logo")}),
        ("업체 소개 글", {"description": "앱의 사진 아래 소개 문구를 수정하는 곳입니다.", "fields": ("description",)}),
        ("매장 상세 안내", {"description": "앱의 업체 정보에 표시할 방문 및 이용 안내입니다.", "fields": ("business_info",)}),
        ("대표 매장 사진", {"fields": ("storefront_upload_status", "storefront_photo_url", "storefront_photo_upload", "clear_storefront_photo_upload")}),
        ("대표 정비사", {"fields": ("representative_name", "representative_title", "representative_experience_years", "representative_upload_status", "representative_photo_url", "representative_photo_upload", "clear_representative_photo_upload")}),
        ("연락처 및 연결", {"fields": ("address", "phone", "hours", "cafe_url", "kakao_channel_url", "map_url")}),
        ("앱 노출 설정", {"fields": ("is_active", "booking_enabled", "is_sponsored", "display_order")}),
    )

    def get_urls(self):
        custom = [
            path(
                "add-service-category/",
                self.admin_site.admin_view(self.add_service_category),
                name="core_partner_add_service_category",
            ),
        ]
        return custom + super().get_urls()

    @admin.display(description="로고 미리보기")
    def logo_preview(self, obj):
        # Inactive shops have no public media endpoint. Keep this preview admin-only.
        logo = obj.logo_data if obj else None
        image = format_html(
            '<img src="data:image/png;base64,{}" width="72" height="72" '
            'style="object-fit:contain;background:white;border-radius:10px;padding:5px" alt="업체 로고">',
            b64encode(logo).decode("ascii"),
        ) if logo else "미등록 · 앱에 기본 아이콘이 표시됩니다."
        return format_html('<div id="partner-logo-preview" aria-live="polite">{}</div>', image)

    @admin.display(description="첨부 상태")
    def storefront_upload_status(self, obj):
        return "이미지 파일 첨부됨 · 새 파일을 선택하면 교체됩니다." if obj and obj.storefront_photo_data else "첨부 이미지 없음"

    @admin.display(description="첨부 상태")
    def representative_upload_status(self, obj):
        return "이미지 파일 첨부됨 · 새 파일을 선택하면 교체됩니다." if obj and obj.representative_photo_data else "첨부 이미지 없음"

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        if "service_categories" in form.base_fields:
            form.base_fields["service_categories"].widget.attrs["data-add-url"] = reverse(
                "admin:core_partner_add_service_category"
            )
        return form

    def add_service_category(self, request):
        if request.method != "POST" or not self.has_change_permission(request):
            return JsonResponse({"detail": "권한이 없거나 요청 방식이 올바르지 않습니다."}, status=403)
        name = " ".join(request.POST.get("name", "").split())
        if not name or len(name) > 80:
            return JsonResponse({"detail": "서비스 분야를 1~80자로 입력해 주세요."}, status=400)
        option, _ = PartnerServiceCategoryOption.objects.get_or_create(
            name=name, defaults={"display_order": 100}
        )
        if not option.is_active:
            option.is_active = True
            option.save(update_fields=["is_active"])
        return JsonResponse({"value": option.name, "label": option.name})


@admin.register(PartnerServiceCategoryOption)
class PartnerServiceCategoryOptionAdmin(admin.ModelAdmin):
    list_display = ("name", "is_active", "display_order")
    list_editable = ("is_active", "display_order")
    search_fields = ("name",)
    ordering = ("display_order", "name")


class PartnerBookingStatusFilter(admin.SimpleListFilter):
    title = "예약 상태"
    parameter_name = "status"

    def lookups(self, request, model_admin):
        return PartnerBooking.Status.choices

    def queryset(self, request, queryset):
        return queryset.filter(status=self.value()) if self.value() else queryset


BOOKING_CHANGES = {
    PartnerBooking.Status.REQUESTED: {PartnerBooking.Status.CONFIRMED, PartnerBooking.Status.REJECTED},
    PartnerBooking.Status.CONFIRMED: {PartnerBooking.Status.COMPLETED},
}


class CentralBookingForm(forms.ModelForm):
    booking_version = forms.CharField(widget=forms.HiddenInput, label="", required=False)

    class Meta:
        model = PartnerBooking
        fields = ("status", "partner_note")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk and "status" in self.fields:
            self.initial["booking_version"] = self.instance.updated_at.isoformat()
            current = self.instance.status
            allowed = {current} | BOOKING_CHANGES.get(current, set())
            self.fields["status"].choices = [(v, label) for v, label in PartnerBooking.Status.choices if v in allowed]

    def clean(self):
        data = super().clean()
        if self.instance.pk:
            from .booking_schedule import confirmation_problem, check_linked_completion
            Partner.objects.select_for_update().only("pk").get(pk=self.instance.partner_id)
            current = PartnerBooking.objects.select_for_update().get(pk=self.instance.pk)
            if data.get("booking_version") != current.updated_at.isoformat():
                raise forms.ValidationError("예약이 변경되었습니다. 새로고침 후 최신 상태를 확인하세요.")
            check_linked_completion(current, data.get("status"))
            if current.status == "requested" and data.get("status") == "confirmed":
                problem = confirmation_problem(current)
                if problem:
                    self.add_error("status", problem)
        return data


@admin.register(PartnerBooking)
class PartnerBookingAdmin(AdminCalendarMixin, admin.ModelAdmin):
    """Central operator view; partner staff remain scoped to their own bookings."""
    form = CentralBookingForm
    list_display = (
        "booking_details", "status",
    )
    list_filter = (PartnerBookingStatusFilter, BookingAttentionFilter, "partner")
    search_fields = (
        "partner__name", "partner__branch_label", "vehicle__plate_number",
        "vehicle__model_name", "contact_phone", "service_type",
        "customer__naver_identity__cafe_nickname", "customer__naver_identity__nickname",
        "customer__apple_identity__cafe_nickname",
    )
    date_hierarchy = "scheduled_at"
    ordering = ("-scheduled_at", "-pk")
    list_select_related = (
        "partner", "vehicle", "customer__naver_identity", "customer__apple_identity",
    )
    fields = (
        "partner_name", "member_name", "vehicle_registration", "contact_phone",
        "requested_at", "scheduled_at", "service_type", "customer_note", "cancellation_summary",
        "status", "partner_note", "booking_version",
    )
    readonly_fields = (
        "partner_name", "member_name", "vehicle_registration", "contact_phone",
        "requested_at", "scheduled_at", "service_type", "customer_note", "cancellation_summary",
    )
    actions = None
    save_on_top = True

    @admin.display(description="협력업체", ordering="partner__name")
    def partner_name(self, obj):
        return obj.partner.name

    @admin.display(description="회원 닉네임")
    def member(self, obj):
        return member_nickname(obj.customer)

    @admin.display(description="회원 닉네임")
    def member_name(self, obj):
        return member_nickname(obj.customer)

    @admin.display(description="차량번호 / 차량")
    def vehicle_registration(self, obj):
        if not obj.vehicle:
            return "차량 정보 없음"
        return f"{obj.vehicle.plate_number or '차량번호 미등록'} · {obj.vehicle.model_name}"

    @admin.display(description="차량번호", ordering="vehicle__plate_number")
    def vehicle_plate(self, obj):
        return obj.vehicle.plate_number if obj.vehicle and obj.vehicle.plate_number else "미등록"

    @admin.display(description="차량", ordering="vehicle__model_name")
    def vehicle_model(self, obj):
        return obj.vehicle.model_name if obj.vehicle else "차량 정보 없음"

    @admin.display(description="취소 사유")
    def cancellation_summary(self, obj):
        if obj.status != PartnerBooking.Status.CANCELLED:
            return "—"
        return obj.cancellation_reason or "사유 미입력(이전 취소)"

    @admin.display(description="예약 상세")
    def booking_details(self, obj):
        branch = f" · {obj.partner.branch_label}" if obj.partner.branch_label else ""
        vehicle = self.vehicle_registration(obj)
        member_name = member_nickname(obj.customer)
        customer_note = obj.customer_note or "요청 사항 없음"
        partner_note = obj.partner_note or "업체 메모 없음"
        cancellation = self.cancellation_summary(obj)
        return format_html(
            '<div class="booking-admin-card">'
            '<strong>{} · {}</strong>'
            '<div><b>회원 / 차량</b> {} · {} · 연락처 {}</div>'
            '<div><b>요청 정비</b> {} · <b>요청 내용</b> {}</div>'
            '<div><b>업체 메모</b> {}</div>'
            '<div class="booking-admin-cancellation"><b>취소 사유</b> {}</div>'
            '</div>',
            timezone.localtime(obj.scheduled_at).strftime("%Y-%m-%d %H:%M"),
            f"{obj.partner.name}{branch}" + ("" if obj.partner.is_active else " (비활성 업체)"), member_name, vehicle,
            obj.contact_phone or "미등록", obj.service_type,
            customer_note, partner_note, cancellation,
        )

    def changelist_view(self, request, extra_context=None):
        extra_context = extra_context or {}
        response = super().changelist_view(request, extra_context=extra_context)
        cl = getattr(response, "context_data", {}).get("cl")
        if not cl:
            return response
        selected_day = None
        try:
            year = int(request.GET["scheduled_at__year"])
            month = int(request.GET["scheduled_at__month"])
            day = int(request.GET["scheduled_at__day"])
            selected_day = date(year, month, day)
        except (KeyError, TypeError, ValueError):
            pass

        if selected_day:
            day_start = timezone.make_aware(datetime.combine(selected_day, time.min), timezone.get_current_timezone())
            day_end = day_start + timedelta(days=1)
            bookings = cl.queryset.order_by("scheduled_at", "partner__name", "pk")
            report = {"day": selected_day, "bookings": bookings, "booking_count": bookings.count()}
            response.context_data["booking_day_report"] = report
            # The booking list alone does not grant access to point and ledger data.
            if not all(self.admin_site.get_model_admin(model).has_view_or_change_permission(request)
                       for model in (LedgerEntry, PointTransaction, PointRedemptionRequest)):
                return response
            report["show_finance"] = True
            # Financial records have no booking status. Respect the store filter;
            # search and booking status only narrow the booking list.
            stores = request.GET.getlist("partner__id__exact")
            scope = {"partner_id__in": stores} if stores else {}
            entries = list(LedgerEntry.objects.filter(
                **scope,
                source=LedgerEntry.Source.PARTNER,
                entry_date=selected_day,
                partner__isnull=False,
            ).select_related("partner", "vehicle").order_by("partner__name", "-created_at"))
            transactions = PointTransaction.objects.filter(
                **scope, partner__isnull=False,
                created_at__gte=day_start,
                created_at__lt=day_end,
            ).select_related("partner", "user").order_by("partner__name", "-created_at")
            partner_totals = {}

            def partner_report(partner):
                return partner_totals.setdefault(partner.pk, {
                    "partner": partner,
                    "payment_total": 0,
                    "gross_total": 0,
                    "points_offset_total": 0,
                    "service_count": 0,
                    "redemption_gross": 0,
                    "redemption_net": 0,
                    "redemption_count": 0,
                    "earned": 0,
                    "spent": 0,
                    "refunded": 0,
                    "transactions": [],
                    "redemptions": [],
                    "entries": [],
                })

            linked_redemptions = {
                redemption.transaction.ledger_entry_id: redemption
                for redemption in PointRedemptionRequest.objects.filter(
                    transaction__ledger_entry__in=entries,
                    status=PointRedemptionRequest.Status.COMPLETED,
                ).select_related("transaction")
                if redemption.transaction and redemption.transaction.ledger_entry_id
            }
            for entry in entries:
                totals = partner_report(entry.partner)
                linked_redemption = linked_redemptions.get(entry.pk)
                gross = entry.gross_amount_krw
                if gross is None:
                    gross = linked_redemption.payment_amount_krw if linked_redemption else entry.amount_krw
                points_used = max(gross - entry.amount_krw, 0)
                entry.gross_amount_display = f"{gross:,}"
                entry.actual_payment_display = f"{entry.amount_krw:,}"
                entry.points_used_display = f"{points_used:,}"
                entry.payment_method_display = entry.get_payment_method_display() if entry.payment_method else "미기록(이전 앱)"
                totals["payment_total"] += entry.amount_krw
                totals["gross_total"] += gross
                totals["points_offset_total"] += points_used
                totals["service_count"] += 1
                totals["entries"].append(entry)
            for transaction_record in transactions:
                transaction_record.member_display = member_nickname(transaction_record.user)
                totals = partner_report(transaction_record.partner)
                if transaction_record.points_delta > 0 and transaction_record.transaction_type == PointTransaction.Type.SERVICE_EARN:
                    totals["earned"] += transaction_record.points_delta
                elif transaction_record.transaction_type == PointTransaction.Type.REDEMPTION and transaction_record.points_delta < 0:
                    totals["spent"] += abs(transaction_record.points_delta)
                elif transaction_record.transaction_type == PointTransaction.Type.REFUND and transaction_record.points_delta > 0:
                    totals["refunded"] += transaction_record.points_delta
                totals["transactions"].append(transaction_record)
            redemptions = PointRedemptionRequest.objects.filter(
                **scope, status=PointRedemptionRequest.Status.COMPLETED,
                completed_at__gte=day_start,
                completed_at__lt=day_end,
            ).select_related("partner", "member").order_by("partner__name", "-completed_at")
            for redemption in redemptions:
                redemption.member_display = member_nickname(redemption.member)
                redemption.cash_payment_display = f'{max(redemption.payment_amount_krw - redemption.points_requested, 0):,}'
                redemption.gross_payment_display = f'{redemption.payment_amount_krw:,}'
                redemption.points_requested_display = f'{redemption.points_requested:,}'
                totals = partner_report(redemption.partner)
                totals["redemption_gross"] += redemption.payment_amount_krw
                totals["redemption_net"] += max(redemption.payment_amount_krw - redemption.points_requested, 0)
                totals["redemption_count"] += 1
                totals["redemptions"].append(redemption)
            report["partners"] = sorted(partner_totals.values(), key=lambda item: item["partner"].name)
            for report in report["partners"]:
                report["payment_total_display"] = f'{report["payment_total"]:,}'
                report["gross_total_display"] = f'{report["gross_total"]:,}'
                report["points_offset_total_display"] = f'{report["points_offset_total"]:,}'
                report["redemption_gross_display"] = f'{report["redemption_gross"]:,}'
                report["redemption_net_display"] = f'{report["redemption_net"]:,}'
                report["earned_display"] = f'{report["earned"]:,}'
                report["spent_display"] = f'{report["spent"]:,}'
                report["refunded_display"] = f'{report["refunded"]:,}'
        return response

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "partner", "vehicle", "customer__naver_identity", "customer__apple_identity"
        )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        previous_status = PartnerBooking.objects.select_for_update().filter(pk=obj.pk).values_list("status", flat=True).first() if change else None
        if change and obj.status == "completed" and getattr(getattr(obj,"prepaid_settlement",None),"state",None) in ("void","review"):
            raise PermissionDenied("결제 상태를 먼저 확인하세요.")
        if change and obj.status != previous_status and obj.status not in BOOKING_CHANGES.get(previous_status, set()):
            raise PermissionDenied("현재 예약 상태에서 선택할 수 없는 변경입니다.")
        super().save_model(request, obj, form, change)
        if change and obj.status != previous_status:
            if obj.status == PartnerBooking.Status.COMPLETED:
                from .prepaid_records import finish_prepaid
                finish_prepaid(request, obj)
            def notify_customer():
                try:
                    from .push import send_booking_status_notification
                    send_booking_status_notification(obj)
                except Exception:
                    import logging
                    logging.getLogger(__name__).exception(
                        "Admin booking status notification failed (booking_id=%s)", obj.pk
                    )
            transaction.on_commit(notify_customer)


@admin.register(PartnerReview)
class PartnerReviewAdmin(AdminCalendarMixin, admin.ModelAdmin):
    list_display = ("partner", "reviewer_nickname", "rating", "created_at", "updated_at")
    list_filter = ("rating", "created_at")
    search_fields = ("partner__name", "partner__branch_label", "comment", "user__naver_identity__nickname", "user__naver_identity__cafe_nickname", "user__apple_identity__cafe_nickname")
    readonly_fields = ("created_at", "updated_at")

    @admin.display(description="회원 닉네임")
    def reviewer_nickname(self, obj):
        return member_nickname(obj.user)
    date_hierarchy = "created_at"


class StaffPermissionsForm(forms.ModelForm):
    class Meta:
        model = PartnerStaff
        fields = "__all__"
        help_texts = {"is_active": "업체와 담당자가 모두 활성 상태여야 합니다. 활성 담당자는 예약 관리 또는 정비기록 인증 권한이 필요합니다."}

    def clean(self):
        data = super().clean()
        if data.get("is_active") and not (data.get("can_manage_bookings") or data.get("can_verify_records")):
            raise forms.ValidationError("활성 담당자는 예약 관리 또는 정비기록 인증 권한을 하나 이상 선택하세요.")
        if data.get("is_active"):
            user = data.get("user") or (self.instance.user if self.instance.pk else None)
            partner = data.get("partner") or (self.instance.partner if self.instance.pk else None)
            if user and partner:
                if (not partner.is_active or not user.is_active or user.is_superuser
                        or AppReviewAccount.objects.filter(user=user).exists()):
                    raise forms.ValidationError("운영 중인 업체와 활성 일반 회원만 연결할 수 있습니다.")
                if PartnerStaff.objects.filter(user=user, is_active=True).exclude(partner=partner).exists():
                    raise forms.ValidationError("다른 매장에 활성 소속이 있습니다. 기존 권한을 먼저 확인하세요.")
        return data


@admin.register(PartnerStaff)
class PartnerStaffAdmin(AdminCalendarMixin, admin.ModelAdmin):
    form = StaffPermissionsForm

    def get_changelist_form(self, request, **kwargs):
        return super().get_changelist_form(request, form=StaffPermissionsForm, **kwargs)

    autocomplete_fields = ("user",)

    def get_urls(self):
        return [path("member-autocomplete/", self.admin_site.admin_view(MemberAutocompleteView.as_view(admin_site=self.admin_site)), name="core_partnerstaff_member_autocomplete")] + super().get_urls()

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "user":
            kwargs["widget"] = MemberAutocompleteSelect(db_field.remote_field, self.admin_site)
            kwargs["queryset"] = db_field.remote_field.model.objects.select_related("naver_identity", "apple_identity")
            field = super().formfield_for_foreignkey(db_field, request, **kwargs)
            field.label_from_instance = member_label
            return field
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    @admin.display(description="회원 닉네임")
    def member_account(self, obj):
        return member_nickname(obj.user)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("user__naver_identity", "user__apple_identity", "partner")
    list_display = ("member_account", "partner", "can_verify_records", "can_manage_bookings", "is_active", "created_at")
    list_editable = ("can_verify_records", "can_manage_bookings", "is_active")
    list_filter = ("partner", "can_verify_records", "can_manage_bookings", "is_active")
    search_fields = ("user__username", "user__email", "user__naver_identity__nickname", "user__naver_identity__cafe_nickname", "user__apple_identity__cafe_nickname", "=user__id", "partner__name")
    readonly_fields = ("created_at",)
    date_hierarchy = "created_at"


@admin.register(PartnerAccessRequest)
class PartnerAccessRequestAdmin(AdminCalendarMixin, admin.ModelAdmin):
    form = AccessDecisionForm
    list_display = ("partner", "member_account", "status", "can_manage_bookings", "can_verify_records", "created_at", "reviewed_by", "reviewed_at")
    list_filter = ("status", "partner", "created_at")
    search_fields = (
        "partner__name", "partner__branch_label", "user__username", "user__email",
        "user__naver_identity__nickname", "user__naver_identity__cafe_nickname", "=user__id",
    )
    list_select_related = ("partner", "user__naver_identity", "reviewed_by")
    readonly_fields = ("user", "partner", "created_at", "updated_at", "reviewed_by", "reviewed_at")
    fields = ("partner", "user", "status", "can_manage_bookings", "can_verify_records", "created_at", "reviewed_by", "reviewed_at", "updated_at")
    date_hierarchy = "created_at"
    actions = ("approve_selected", "reject_selected", "reopen_rejected")

    @admin.action(description="반려 신청 재검토 · 권한 없이 대기로 복귀")
    @transaction.atomic
    def reopen_rejected(self, request, queryset):
        if not self.has_module_permission(request):
            raise PermissionDenied
        count = 0
        rows = PartnerAccessRequest.objects.filter(pk__in=queryset.values("pk"), status="rejected")
        for item in rows.select_for_update().order_by("pk"):
            item.can_manage_bookings = item.can_verify_records = False
            self._apply_decision(request, item, PartnerAccessRequest.Status.PENDING)
            self.log_change(request, item, "반려 신청 재검토 요청")
            count += 1
        self.message_user(request, f"{count}건을 승인 대기로 변경했습니다.")

    def has_module_permission(self, request):
        return bool(request.user.is_active and request.user.is_superuser)

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_change_permission(self, request, obj=None):
        return self.has_module_permission(request) and (obj is None or obj.status == PartnerAccessRequest.Status.PENDING)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description="네이버 회원", ordering="user__naver_identity__nickname")
    def member_account(self, obj):
        return member_nickname(obj.user)

    def _apply_decision(self, request, obj, status):
        obj.status = status
        pending = status == PartnerAccessRequest.Status.PENDING
        obj.reviewed_by = None if pending else request.user
        obj.reviewed_at = None if pending else timezone.now()
        obj.save(update_fields=("status", "reviewed_by", "reviewed_at", "updated_at",
                                "can_verify_records", "can_manage_bookings"))
        if status == PartnerAccessRequest.Status.APPROVED:
            assign_member_grade(
                request.user, obj.user, "partner", partner=obj.partner,
                can_manage_bookings=obj.can_manage_bookings,
                can_verify_records=obj.can_verify_records,
            )

    def save_model(self, request, obj, form, change):
        self._apply_decision(request, obj, obj.status)

    @transaction.atomic
    def _decide_pending(self, request, queryset, status):
        if not self.has_change_permission(request):
            raise PermissionDenied
        processed = 0
        skipped = 0
        reasons = set()
        # Recheck the submitted rows under lock. Never reopen a past decision.
        rows = PartnerAccessRequest.objects.filter(pk__in=queryset.values("pk")).select_for_update()
        for obj in rows.order_by("user_id", "pk"):
            if obj.status != PartnerAccessRequest.Status.PENDING:
                skipped += 1
                reasons.add("이미 처리된 신청입니다.")
                continue
            if status == PartnerAccessRequest.Status.APPROVED:
                reason = approval_error(obj, obj.can_manage_bookings, obj.can_verify_records)
                if reason:
                    skipped += 1
                    reasons.add(reason)
                    continue
            self._apply_decision(request, obj, status)
            self.log_change(request, obj, f"업체 권한 신청 {obj.get_status_display()}")
            processed += 1
        if processed:
            self.message_user(request, f"{processed}건을 {status.label} 처리했습니다.", messages.SUCCESS)
        if skipped:
            self.message_user(request, f"{skipped}건 제외 · " + " ".join(sorted(reasons)), messages.WARNING)

    @admin.action(description="권한을 지정한 대기 신청 승인")
    def approve_selected(self, request, queryset):
        self._decide_pending(request, queryset, PartnerAccessRequest.Status.APPROVED)

    @admin.action(description="선택한 대기 신청 반려")
    def reject_selected(self, request, queryset):
        self._decide_pending(request, queryset, PartnerAccessRequest.Status.REJECTED)


@admin.register(Offer)
class OfferAdmin(AdminCalendarMixin, admin.ModelAdmin):
    form = OfferAdminForm
    list_display = ("title", "partner", "is_active", "starts_at", "ends_at")
    list_editable = ("is_active",)
    list_filter = ("is_active", "partner")
    search_fields = ("title", "description", "partner__name")
    date_hierarchy = "starts_at"
    save_on_top = True


@admin.register(PushDevice)
class PushDeviceAdmin(AdminCalendarMixin, admin.ModelAdmin):
    list_display = ("member_nickname", "platform", "updated_at")
    list_filter = ("platform",)
    search_fields = ("user__username", "user__email", "user__naver_identity__cafe_nickname", "user__apple_identity__cafe_nickname", "installation_id")
    readonly_fields = ("user", "installation_id", "platform", "created_at", "updated_at")
    date_hierarchy = "updated_at"

    @admin.display(description="회원 닉네임")
    def member_nickname(self, obj):
        return member_nickname(obj.user)

    def has_add_permission(self, request):
        return False


@admin.register(VehicleTransferCode)
class VehicleTransferCodeAdmin(AdminCalendarMixin, admin.ModelAdmin):
    list_display = ("vehicle", "previous_owner_nickname", "new_owner_nickname", "created_at", "expires_at", "accepted_at", "invalidated_at")
    list_filter = ("accepted_at", "invalidated_at", "created_at")
    search_fields = ("vehicle__model_name", "previous_owner__username", "previous_owner__naver_identity__cafe_nickname", "previous_owner__apple_identity__cafe_nickname", "new_owner__username", "new_owner__naver_identity__cafe_nickname", "new_owner__apple_identity__cafe_nickname")
    readonly_fields = tuple(field.name for field in VehicleTransferCode._meta.fields if field.name != "code_digest")
    exclude = ("code_digest",)
    date_hierarchy = "created_at"

    @admin.display(description="이전 소유자 닉네임")
    def previous_owner_nickname(self, obj):
        return member_nickname(obj.previous_owner) if obj.previous_owner else "—"

    @admin.display(description="새 소유자 닉네임")
    def new_owner_nickname(self, obj):
        return member_nickname(obj.new_owner) if obj.new_owner else "—"

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# Grade changes are restricted to operators; staff cannot promote themselves.
from django.contrib.auth import get_user_model
from django.contrib.auth.admin import UserAdmin
from django.core.exceptions import ValidationError
from .member_roles import GRADES, assign_member_grade, member_grade


def grade_action(code):
    @admin.action(description=f"회원 등급을 {GRADES[code]}(으)로 변경")
    def action(modeladmin, request, queryset):
        partner_form = None
        if code == "partner":
            confirming = "confirm_partner_assignment" in request.POST
            partner_form = PartnerGradeAssignmentForm(request.POST if confirming else None)
            if not confirming:
                return TemplateResponse(request, "admin/core/assign_partner_grade.html", {
                    **modeladmin.admin_site.each_context(request),
                    "opts": modeladmin.model._meta,
                    "title": "협력업체 등급 적용",
                    "form": partner_form,
                    "selected_members": list(queryset),
                    "action_name": "set_grade_partner",
                })
            if not partner_form.is_valid():
                return TemplateResponse(request, "admin/core/assign_partner_grade.html", {
                    **modeladmin.admin_site.each_context(request),
                    "opts": modeladmin.model._meta,
                    "title": "협력업체 등급 적용",
                    "form": partner_form,
                    "selected_members": list(queryset),
                    "action_name": "set_grade_partner",
                })
        updated = 0
        rejected = 0
        for user in queryset:
            try:
                assignment = {}
                if code == "partner":
                    assignment = {
                        "partner": partner_form.cleaned_data["partner"],
                        "can_manage_bookings": partner_form.cleaned_data["can_manage_bookings"],
                        "can_verify_records": partner_form.cleaned_data["can_verify_records"],
                    }
                assign_member_grade(request.user, user, code, **assignment)
                modeladmin.log_change(request, user, f"회원 등급: {GRADES[code]}")
                updated += 1
            except (ValidationError, PermissionDenied) as exc:
                details = " ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
                modeladmin.message_user(request, f"{user}: {details}", level="ERROR")
                rejected += 1
        if updated:
            modeladmin.message_user(request, f"{updated}명의 회원 등급을 {GRADES[code]}(으)로 변경했습니다.", level=messages.SUCCESS)
        if rejected:
            modeladmin.message_user(request, f"{rejected}명은 조건을 충족하지 않아 변경하지 않았습니다. 위 안내를 확인해 주세요.", level=messages.WARNING)
        if code == "partner" and updated:
            return HttpResponseRedirect(reverse("admin:auth_user_changelist"))
    action.__name__ = f"set_grade_{code}"
    return action


class PartnerGradeAssignmentForm(forms.Form):
    def clean(self):
        data = super().clean()
        if not (data.get("can_manage_bookings") or data.get("can_verify_records")):
            raise forms.ValidationError("예약 관리 또는 정비기록 인증 권한을 하나 이상 선택하세요.")
        return data

    partner = forms.ModelChoiceField(
        label="소속 업체",
        queryset=Partner.objects.filter(is_active=True).order_by("name", "id"),
        empty_label="업체 선택",
    )
    can_manage_bookings = forms.BooleanField(label="예약 관리", required=False, initial=True)
    can_verify_records = forms.BooleanField(label="정비기록 인증", required=False, initial=True)


class NaverProfileInline(admin.StackedInline):
    from .models import NaverIdentity
    model = NaverIdentity
    verbose_name = "네이버 회원정보"
    verbose_name_plural = "네이버 회원정보 (네이버가 제공한 항목)"
    fields = ("name", "email", "nickname", "profile_image", "gender", "birthday", "age", "birthyear", "mobile")
    readonly_fields = fields
    extra = 0
    can_delete = False
    def has_add_permission(self, request, obj=None):
        return False


class AppleProfileInline(admin.StackedInline):
    model = AppleIdentity
    verbose_name = "Apple 로그인 정보"
    verbose_name_plural = "Apple 로그인 정보"
    fields = ("cafe_nickname", "email", "subject", "created_at")
    readonly_fields = fields
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_view_permission(self, request, obj=None):
        return bool(request.user.is_active and request.user.is_superuser)


class MemberPointTransactionInline(admin.TabularInline):
    model = PointTransaction
    verbose_name = "포인트 거래"
    verbose_name_plural = "전체 포인트 거래 내역"
    fk_name = "user"
    fields = ("created_at", "transaction_type", "points_delta", "partner", "ledger_entry", "memo")
    readonly_fields = fields
    ordering = ("-created_at", "-pk")
    extra = 0
    can_delete = False
    show_change_link = True

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("partner", "ledger_entry")

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_view_permission(self, request, obj=None):
        return bool(request.user.is_active and request.user.is_superuser)


User = get_user_model()
admin.site.unregister(User)


@admin.register(User)
class MemberUserAdmin(CafeMemberAdminMixin, AdminCalendarMixin, UserAdmin):
    inlines = (NaverProfileInline, AppleProfileInline, MemberPointTransactionInline)
    list_display = ("id", "display_cafe_nickname", "display_cafe_check", "display_nickname", "display_member_name", "email", "display_mobile", "ilovemini_grade", "display_points_balance", "display_workplaces", "is_active", "date_joined", "last_login")
    search_fields = ("naver_identity__nickname", "naver_identity__cafe_nickname", "apple_identity__cafe_nickname", "email", "username", "first_name", "last_name", "naver_identity__mobile", "=id")
    list_per_page = 50
    date_hierarchy = "date_joined"
    ordering = ("-date_joined", "-id")
    list_filter = (CafeStatusFilter, "is_active", "is_staff", "is_superuser", "groups")
    search_help_text = "카페 닉네임, 네이버 별명, 이름, 회원번호, 연락처로 검색할 수 있습니다."
    readonly_fields = (*UserAdmin.readonly_fields, "display_cafe_nickname", "display_cafe_check", "display_nickname", "id", "display_workplaces", "display_points_earned", "display_points_used", "display_points_balance", "member_activity")
    fieldsets = (
        ("회원 식별 정보", {"fields": ("id", "display_cafe_nickname", "display_cafe_check", "display_nickname", "display_workplaces")}),
        ("회원 통합 이력", {"fields": ("member_activity",)}),
        ("포인트 요약", {"fields": ("display_points_earned", "display_points_used", "display_points_balance")}),
    ) + UserAdmin.fieldsets

    @admin.display(description="예약·정비·포인트 최근 이력")
    def member_activity(self, obj):
        from django.utils.html import format_html_join
        events = []
        for row in PartnerBooking.objects.filter(customer=obj).select_related("partner").order_by("-requested_at")[:50]:
            events.append((row.requested_at, "예약", f"{row.partner.name} · {row.get_status_display()} · {row.service_type} · 취소사유: {row.cancellation_reason or '없음'}", reverse("admin:core_partnerbooking_change", args=[row.pk])))
        for row in PointTransaction.objects.filter(user=obj).select_related("partner").order_by("-created_at")[:50]:
            events.append((row.created_at, "포인트", f"{row.points_delta:+,}P · {row.partner.name if row.partner else '업체 거래 아님'} · {row.get_transaction_type_display()} · {row.memo}", reverse("admin:core_pointtransaction_change", args=[row.pk])))
        vehicle_ids = VehicleOwnership.objects.filter(user=obj).values_list("vehicle_id", flat=True)
        for row in LedgerEntry.objects.filter(vehicle_id__in=vehicle_ids).select_related("vehicle", "partner").order_by("-created_at")[:50]:
            events.append((row.created_at, "차량 기록", f"{row.vehicle.plate_number} · {row.description} · {row.amount_krw:,}원 · {row.partner.name if row.partner else '차주 입력'}", reverse("admin:core_ledgerentry_change", args=[row.pk])))
        events.sort(key=lambda event: event[0], reverse=True)
        return format_html_join("", '<p>{} · <b>{}</b> · <a href="{}">{}</a></p>', ((timezone.localtime(at).strftime("%Y-%m-%d %H:%M"), kind, link, detail) for at, kind, detail, link in events[:100])) or "이력이 없습니다."

    @admin.display(description="휴대전화번호")
    def display_mobile(self, obj):
        try:
            return obj.naver_identity.mobile or "—"
        except ObjectDoesNotExist:
            return "—"

    @admin.display(description="회원 이름")
    def display_member_name(self, obj):
        return obj.get_full_name() or "이름 미제공"

    @admin.display(description="네이버 별명", empty_value="—")
    def display_nickname(self, obj):
        return getattr(getattr(obj, "naver_identity", None), "nickname", "") or None

    def get_queryset(self, request):
        point_total = PointTransaction.objects.filter(user_id=OuterRef("pk")).order_by().values("user_id").annotate(total=Sum("points_delta")).values("total")[:1]
        return (super().get_queryset(request).select_related("naver_identity", "apple_identity", "cafe_nickname_check")
                .prefetch_related("partner_memberships__partner", "groups")
                .annotate(_point_balance=Coalesce(Subquery(point_total, output_field=IntegerField()), Value(0))))
    actions = [grade_action(code) for code in GRADES] + ["export_members_csv"]

    def get_actions(self, request):
        actions = super().get_actions(request)
        if not request.user.is_superuser:
            actions = {name: value for name, value in actions.items() if not name.startswith("set_grade_")}
        return actions

    def changelist_view(self, request, extra_context=None):
        extra_context = extra_context or {}
        extra_context["member_grade_help"] = True
        return super().changelist_view(request, extra_context=extra_context)

    @admin.display(description="소속 협력업체")
    def display_workplaces(self, obj):
        names = [staff.partner.name for staff in obj.partner_memberships.all() if staff.is_active and staff.partner.is_active]
        return " / ".join(names) or "—"

    @admin.display(description="포인트 잔액", ordering="_point_balance")
    def display_points_balance(self, obj):
        balance = getattr(obj, "_point_balance", None)
        if balance is None:
            balance = obj.point_transactions.aggregate(total=Sum("points_delta"))["total"] or 0
        return f"{balance:,}P"

    @admin.display(description="누적 적립")
    def display_points_earned(self, obj):
        total = obj.point_transactions.filter(points_delta__gt=0).aggregate(total=Sum("points_delta"))["total"] or 0
        return f"{total:,}P"

    @admin.display(description="누적 사용")
    def display_points_used(self, obj):
        total = obj.point_transactions.filter(points_delta__lt=0).aggregate(total=Sum("points_delta"))["total"] or 0
        return f"{abs(total):,}P"

    @admin.action(description="선택한 회원 목록 CSV 다운로드")
    def export_members_csv(self, request, queryset):
        import csv
        from django.http import HttpResponse
        from django.core.exceptions import PermissionDenied
        if not self.has_module_permission(request):
            raise PermissionDenied
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="ilovemini-members.csv"'
        response.write("\ufeff")
        writer = csv.writer(response)
        writer.writerow(["회원번호", "닉네임", "회원 이름", "이메일", "프로필 사진", "성별", "생일", "연령대", "출생연도", "휴대전화번호", "회원등급", "소속 협력업체", "활성화", "가입일", "최근 로그인", "카페 닉네임", "카페 확인 상태"])
        def safe(value):
            value = str(value or "")
            return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value
        for user in queryset:
            writer.writerow([user.pk, safe(member_nickname(user)), safe(user.get_full_name()), safe(user.email), *[safe(getattr(getattr(user, "naver_identity", None), key, "")) for key in ("profile_image", "gender", "birthday", "age", "birthyear", "mobile")], GRADES[member_grade(user)], safe(self.display_workplaces(user)), user.is_active, user.date_joined.isoformat(), user.last_login.isoformat() if user.last_login else "", safe(cafe_nickname(user)), STATUS_LABELS[cafe_status(user)]])
        return response

    @admin.display(description="회원 등급")
    def ilovemini_grade(self, obj):
        return GRADES[member_grade(obj)]

    def has_module_permission(self, request):
        return request.user.is_active and request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return self.has_module_permission(request)

    def has_change_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_delete_permission(self, request, obj=None):
        return self.has_module_permission(request) and (obj is None or obj.pk != request.user.pk)


# Korean labels are limited to administrator presentation.
_MODEL_LABELS = {
    Vehicle: "등록 차량", VehicleOwnership: "차량 소유 이력",
    VehiclePlateHistory: "차량 번호 변경 이력", VehicleTransferCode: "차량 인계 코드",
    LedgerEntry: "차계부 기록", Reminder: "차량 관리 알림",
    PartnerBooking: "업체 예약",
    AttendanceCheckin: "출석 기록", PointTransaction: "포인트 거래 내역",
    PointRedemptionRequest: "포인트 사용 승인 요청",
    Notice: "공지사항", Partner: "협력업체", PartnerStaff: "협력업체 담당자",
    Offer: "제휴 혜택", PushDevice: "알림 수신 기기",
    PartnerImage: "업체 소개 사진", PartnerReview: "업체 리뷰",
    SeasonBanner: "앱 시작 시즌 배너", AppContent: "앱 콘텐츠",
    AppRelease: "앱 업데이트 안내", MemberPreference: "회원 앱 설정",
    RecordCorrectionRequest: "정비 기록 정정 요청",
}
_FIELD_LABELS = {
    "id": "번호", "user": "회원 계정", "partner": "소속 협력업체", "vehicle": "차량",
    "can_verify_records": "QR 차량 조회·인증 기록 등록 허용",
    "can_manage_bookings": "예약 관리 허용", "is_active": "활성화",
    "name": "업체명", "branch_label": "지점명", "region": "지역",
    "service_categories": "서비스 분야", "description": "설명",
    "address": "주소", "phone": "전화번호", "hours": "영업시간",
    "cafe_url": "업체별 카페 게시판 주소", "map_url": "지도 주소",
    "is_sponsored": "광고 제휴 업체", "display_order": "표시 순서",
    "title": "제목", "summary": "요약", "body": "내용", "category": "분류",
    "original_url": "원문 주소", "is_pinned": "상단 고정",
    "published_at": "게시 시각", "expires_at": "만료 시각", "is_published": "공개",
    "starts_at": "시작 시각", "ends_at": "종료 시각",
    "redemption_instructions": "혜택 이용 방법", "created_at": "등록 시각", "updated_at": "수정 시각",
    "nickname": "차량 별명", "model_name": "차종", "generation": "세대", "manufacturer": "제조사",
    "model_year": "연식", "plate_number": "차량 번호", "first_registration_date": "최초 등록일",
    "vin_hash": "차대번호 해시", "public_id": "차량 고유 ID", "passport_public": "차량 이력 공개",
    "status": "상태", "current_odometer_km": "현재 주행거리(km)",
    "started_at": "시작 시각", "ended_at": "종료 시각", "changed_by": "변경한 회원",
    "verification_method": "확인 방법", "verification_status": "소유 확인 상태", "relationship": "차량 이용 관계",
    "previous_owner": "이전 차주", "new_owner": "새 차주", "accepted_at": "인계 완료 시각",
    "invalidated_at": "무효화 시각", "kind": "기록 종류", "entry_date": "기록일",
    "odometer_km": "주행거리(km)", "amount_krw": "금액(원)", "quantity_liters": "주유량(L)",
    "source": "기록 출처", "verified_by": "인증 담당자", "verified_at": "인증 시각",
    "part_number": "부품 번호", "evidence_url": "증빙 주소", "record_hash": "기록 검증 해시",
    "corrects": "정정 대상", "correction_reason": "정정 사유", "due_date": "예정일",
    "due_odometer_km": "예정 주행거리(km)", "completed_at": "완료 시각",
    "notification_sent_at": "알림 발송 시각", "installation_id": "설치 식별자", "platform": "기기 종류",
    "asset_key": "내장 이미지", "subtitle": "부제목", "image_url": "이미지 주소",
    "is_active": "사용", "starts_at": "시작 시각", "ends_at": "종료 시각",
    "duration_seconds": "표시 시간(초)", "priority": "우선순위", "manufacturer": "제조사",
    "first_registration_date": "최초 등록일", "passport_public": "차량 이력 공개",
    "code_digest": "인계 코드 해시", "expires_at": "만료 시각", "consumed_at": "사용 시각",
    "image_data": "이미지 데이터", "content_type": "파일 형식", "file_name": "파일 이름",
    "updated_at": "수정 시각", "caption": "이미지 설명", "display_order": "표시 순서",
    "rating": "평점", "comment": "리뷰 내용", "representative_name": "대표자 이름",
    "representative_title": "대표자 직함", "representative_experience_years": "정비 경력(년)",
    "representative_photo_url": "대표자 사진 주소", "storefront_photo_url": "매장 대표 사진 주소",
    "business_info": "매장 상세 안내", "is_sponsored": "광고 제휴 업체", "hours": "영업시간",
    "customer": "예약 회원", "requested_at": "예약 요청 시각", "scheduled_at": "예약 희망 시각",
    "service_type": "요청 정비 항목", "customer_note": "회원 요청 사항", "contact_phone": "연락처",
    "partner_note": "업체 답변", "marketing_opt_in": "마케팅 수신 동의",
    "terms_accepted_at": "이용약관 동의 시각", "privacy_accepted_at": "개인정보 동의 시각",
    "subject": "네이버 회원 식별값", "cafe_nickname": "네이버 카페 닉네임",
    "profile_data": "프로필 정보", "provider_subject": "네이버 회원 식별값",
    "nickname": "닉네임", "profile_image": "프로필 사진", "gender": "성별",
    "birthday": "생일", "age": "연령대", "birthyear": "출생연도", "mobile": "휴대전화번호",
    "points_awarded": "적립 포인트", "streak_days": "연속 출석 일수",
    "checkin_date": "출석일",
    "transaction_type": "거래 종류", "points_delta": "포인트 변동", "available_at": "사용 가능 시각",
    "memo": "처리 내용", "idempotency_key": "중복 방지 키", "ledger_entry": "정비 기록",
    "payment_amount_krw": "결제 금액(원)", "points_requested": "사용 요청 포인트",
    "responded_at": "회원 응답 시각", "completed_at": "사용 완료 시각",
    "transaction": "포인트 거래", "member": "회원", "primary_vehicle": "대표 차량",
}
for _model, _label in _MODEL_LABELS.items():
    _model._meta.verbose_name = _label
    _model._meta.verbose_name_plural = _label
    for _field in _model._meta.fields:
        if _field.name in _FIELD_LABELS:
            _field.verbose_name = _FIELD_LABELS[_field.name]
PartnerStaff._meta.get_field("can_verify_records").help_text = "담당자가 앱에서 QR로 차량을 조회하고 업체 인증 정비기록을 등록할 수 있습니다."
PartnerStaff._meta.get_field("can_manage_bookings").help_text = "소속 업체의 예약을 확인하고 처리할 수 있습니다."
PartnerStaff._meta.get_field("is_active").help_text = "담당자와 소속 업체가 모두 활성화되어야 협력업체 등급으로 인식합니다."
PartnerAdminForm.base_fields["service_categories"].label = "서비스 분야"
admin.site.index_title = "운영 대시보드"


User._meta.verbose_name = "가입 회원"
User._meta.verbose_name_plural = "가입 회원 목록"
User._meta.get_field("id").verbose_name = "회원 번호"
Group._meta.get_field("id").verbose_name = "번호"

LAUNCH_ART_SIZE = (1320, 2868)
LAUNCH_WIDE_SIZE = (2868, 1434)


def _launch_spec(size):
    return f"권장 {size[0]}×{size[1]}px"


def _launch_dimensions(data):
    try:
        with Image.open(BytesIO(data), formats=("PNG", "JPEG", "WEBP")) as image:
            # Report rotated phone photos in their displayed orientation.
            if image.getexif().get(274) in (5, 6, 7, 8):
                return image.height, image.width
            return image.size
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None


def _launch_upload(label, size):
    return forms.FileField(
        label=label, required=False,
        help_text=f"{_launch_spec(size)}. PNG·JPEG·WebP, 파일당 최대 5MB.",
        widget=forms.ClearableFileInput(attrs={
            "accept": "image/png,image/jpeg,image/webp",
            "data-launch-width": size[0],
            "data-launch-height": size[1],
        }),
    )


class SeasonBannerAdminForm(forms.ModelForm):
    image_upload = _launch_upload("세로 배너 이미지 파일", LAUNCH_ART_SIZE)
    wide_image_upload = _launch_upload("반응형 공용 이미지 파일", LAUNCH_WIDE_SIZE)
    clear_image_upload = forms.BooleanField(label="기존 세로 이미지 제거", required=False)
    clear_wide_image_upload = forms.BooleanField(label="기존 공용 이미지 제거", required=False)

    class Meta:
        model = SeasonBanner
        # The sole bundled launch promotion has been retired from the app.
        exclude = ("asset_key",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["image_url"].help_text = (
            f"세로 이미지 {_launch_spec(LAUNCH_ART_SIZE)}. 공개 HTTPS 이미지 주소를 사용할 수 있습니다. "
            "세로 파일을 첨부하면 주소보다 우선합니다."
        )
        obj = self.instance
        now = timezone.now()
        if obj.pk and obj.is_active and obj.starts_at <= now and (not obj.ends_at or now < obj.ends_at):
            for name, route, data in (
                ("image_upload", "season_banner_image", obj.image_data),
                ("wide_image_upload", "season_banner_wide", obj.wide_image_data),
            ):
                if data:
                    path = reverse(route, args=[obj.pk])
                    self.fields[name].widget.attrs["data-launch-current"] = uploaded_image_url(None, path, data)

    def clean(self):
        cleaned = super().clean()
        for prefix in ("", "wide_"):
            upload = prefix + "image_upload"
            data = prefix + "image_data"
            _apply_admin_image_upload(
                self, cleaned, upload, data, prefix + "image_content_type", "clear_" + upload,
            )
            if cleaned.get(upload) and not self.has_error("clear_" + upload):
                if not _launch_dimensions(getattr(self.instance, data)):
                    self.add_error(upload, "크기를 읽을 수 없습니다. 정상적인 PNG, JPEG, WebP 파일을 선택해 주세요.")
        return cleaned


def _launch_file_status(data, target):
    if not data:
        return "첨부 이미지 없음"
    size = _launch_dimensions(data)
    if not size:
        return "파일 크기를 읽을 수 없습니다. 원본을 확인해 주세요."
    note = "권장 규격과 일치" if size == target else _launch_spec(target)
    return f"첨부 파일 {size[0]}×{size[1]}px · {note}"


@admin.register(SeasonBanner)
class SeasonBannerAdmin(AdminCalendarMixin, admin.ModelAdmin):
    form = SeasonBannerAdminForm
    list_display = ("title", "is_active", "starts_at", "ends_at", "duration_seconds", "priority")
    list_editable = ("is_active", "priority")
    list_filter = ("is_active",)
    search_fields = ("title", "subtitle")
    date_hierarchy = "starts_at"
    save_on_top = True
    fieldsets = (
        ("배너 내용", {"fields": ("title", "subtitle")}),
        ("반응형 공용 · 휴대폰과 펼친 폴드", {
            "description": (
                f"{_launch_spec(LAUNCH_WIDE_SIZE)} (2:1). 한 장만 제작하면 여기에 등록하세요. "
                "좌우는 배경으로 채우고, 차량·글자·로고는 중앙 가로 18% (516px)와 세로 60% 안에 배치하세요. "
                "앱이 화면 비율에 맞춰 중앙부터 보여줍니다. 기존 세로 파일이나 주소가 있으면 일반폰에는 그 이미지가 나옵니다."
            ),
            "fields": ("wide_image_status", "wide_image_upload", "clear_wide_image_upload"),
        }),
        ("세로 전체 화면 · 일반폰과 접은 폴드", {
            "description": (
                f"{_launch_spec(LAUNCH_ART_SIZE)}. 배경은 네 모서리까지 채우고 위 15%, 아래 10%, 좌우 8%에는 "
                "중요한 글자나 로고를 넣지 마세요. 상단에 건너뛰기 버튼이 표시됩니다. "
                "두 파일을 함께 등록하면 화면에 맞춰 전환됩니다. 행사 교체 시 이전 파일도 교체하거나 제거하세요."
            ),
            "fields": ("uploaded_image_status", "image_url", "image_upload", "clear_image_upload"),
        }),
        ("노출 일정", {"fields": ("is_active", "starts_at", "ends_at", "duration_seconds", "priority")}),
    )
    readonly_fields = ("uploaded_image_status", "wide_image_status")

    class Media:
        js = ("core/season_banner.js",)
        css = {"all": ("core/season_banner.css",)}

    @admin.display(description="세로 첨부 상태")
    def uploaded_image_status(self, obj):
        return _launch_file_status(obj and obj.image_data, LAUNCH_ART_SIZE)

    @admin.display(description="공용 첨부 상태")
    def wide_image_status(self, obj):
        return _launch_file_status(obj and obj.wide_image_data, LAUNCH_WIDE_SIZE)


class AppContentAdminForm(forms.ModelForm):
    image_upload = forms.FileField(label="이미지 파일 첨부", required=False,
        help_text="배너·상품 이미지 권장 1200×1200px(1:1), 최소 800×800px. PNG·JPEG·WebP, 최대 5MB. 첨부 파일은 이미지 주소보다 우선 표시됩니다.",
        widget=forms.ClearableFileInput(attrs={"accept": "image/png,image/jpeg,image/webp"}))
    clear_image_upload = forms.BooleanField(label="첨부한 이미지 제거", required=False)

    class Meta:
        model = AppContent
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # A retired key would leave a blank banner on current clients.
        asset = self.fields.get("asset_key")
        if asset is not None:
            asset.choices = [
                (key, label) for key, label in asset.choices
                if key not in {"partner-deutsch", "mini-october"}
            ]
        self.fields["image_url"].help_text = (
            "권장 1200×1200px(1:1 정사각형), 최소 800×800px. "
            "앱 카드에서 잘리지 않도록 주요 피사체를 중앙에 두세요. 공개 HTTPS 이미지 주소를 입력하거나 아래에서 파일을 첨부하세요."
        )

    def clean(self):
        cleaned = super().clean()
        _apply_admin_image_upload(self, cleaned, "image_upload", "image_data", "image_content_type", "clear_image_upload")
        return cleaned


@admin.register(AppContent)
class AppContentAdmin(AdminCalendarMixin, admin.ModelAdmin):
    form = AppContentAdminForm
    list_display = ("title", "kind", "category", "is_active", "display_order", "starts_at", "ends_at")
    list_editable = ("is_active", "display_order")
    list_filter = ("kind", "category", "is_active")
    search_fields = ("title", "description", "compatible_models")
    date_hierarchy = "starts_at"
    save_on_top = True
    fieldsets = (
        ("콘텐츠", {"fields": ("title", "kind", "category", "description", "uploaded_image_status", "image_url", "image_upload", "clear_image_upload", "asset_key", "action_url", "price_krw", "compatible_models")}),
        ("노출 일정과 순서", {"fields": ("is_active", "starts_at", "ends_at", "display_order")}),
    )
    readonly_fields = ("uploaded_image_status",)

    @admin.display(description="첨부 상태")
    def uploaded_image_status(self, obj):
        return "이미지 파일 첨부됨 · 새 파일을 선택하면 교체됩니다." if obj and obj.image_data else "첨부 이미지 없음"

@admin.register(AppRelease)
class AppReleaseAdmin(AdminCalendarMixin, admin.ModelAdmin):
    list_display = ("platform", "version", "build_number", "is_active")
    list_editable = ("is_active",)
    search_fields = ("version", "notes")
    save_on_top = True

class PrimaryVehicleAssignedFilter(admin.SimpleListFilter):
    title = "대표 차량 설정"
    parameter_name = "vehicle_assigned"

    def lookups(self, request, model_admin):
        return (("assigned", "설정됨"), ("unassigned", "미설정"))

    def queryset(self, request, queryset):
        if self.value() == "assigned":
            return queryset.filter(primary_vehicle__isnull=False)
        if self.value() == "unassigned":
            return queryset.filter(primary_vehicle__isnull=True)
        return queryset


class MemberPreferenceAdminForm(forms.ModelForm):
    class Meta:
        model = MemberPreference
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        user_id = self.data.get("user") or self.initial.get("user") or getattr(self.instance, "user_id", None)
        vehicle_field = self.fields["primary_vehicle"]
        vehicle_field.queryset = Vehicle.objects.filter(
            status="active", ownerships__user_id=user_id, ownerships__ended_at__isnull=True,
        ).distinct() if user_id else Vehicle.objects.none()

        def vehicle_label(vehicle):
            plate = vehicle.plate_number or "번호 미등록"
            return f"{plate} · {vehicle.model_name}"

        vehicle_field.label_from_instance = vehicle_label


@admin.register(MemberPreference)
class MemberPreferenceAdmin(AdminCalendarMixin, admin.ModelAdmin):
    form = MemberPreferenceAdminForm
    list_display = ("member", "member_number", "primary_vehicle")
    list_filter = (PrimaryVehicleAssignedFilter,)
    search_fields = (
        "user__naver_identity__cafe_nickname", "user__naver_identity__nickname",
        "user__apple_identity__cafe_nickname", "user__username", "=user__id",
        "primary_vehicle__plate_number", "primary_vehicle__model_name",
    )
    list_select_related = ("user__naver_identity", "user__apple_identity", "primary_vehicle")
    readonly_fields = ("user",)
    list_per_page = 50

    @admin.display(description="회원 닉네임")
    def member(self, obj):
        return member_nickname(obj.user)

    @admin.display(description="회원번호", ordering="user_id")
    def member_number(self, obj):
        return f"#{obj.user_id}"

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
@admin.register(RecordCorrectionRequest)
class RecordCorrectionRequestAdmin(AdminCalendarMixin, admin.ModelAdmin):
    list_display = ("entry", "member", "reason", "created_at", "resolved_at")
    list_select_related = ("requested_by__naver_identity", "requested_by__apple_identity", "entry")
    list_filter = ("resolved_at",)
    date_hierarchy = "created_at"
    readonly_fields = ("entry", "requested_by", "reason", "created_at", "resolved_entry", "resolved_at")
    @admin.display(description="요청 회원")
    def member(self, obj): return member_nickname(obj.requested_by)
    def has_add_permission(self, request): return False
    def has_change_permission(self, request, obj=None): return False
    def has_delete_permission(self, request, obj=None): return False


# Register app review account management after the core admin models.
from . import review_admin as _review_admin

from .models import ServiceEstimate, MaintenanceRecommendation
from .phase_one_admin import EstimateAdmin, RecommendationAdmin
admin.site.register(ServiceEstimate, EstimateAdmin)
admin.site.register(MaintenanceRecommendation, RecommendationAdmin)


from .models import AssistantMonth, AssistantCall
from .assistant_budget import CYCLE_CAP, CYCLE_DAY, cycle_end, fx
from .assistant_routing import PROFILES


@admin.register(AssistantMonth)
class AssistantUsageAdmin(AdminCalendarMixin, admin.ModelAdmin):
    list_display = ("period", "usage_usd", "remaining_usd", "cost_krw", "model_counts", "pending")
    ordering = ("-month",)
    list_per_page = 12

    @admin.display(description="사용 기간 (한국 시간)", ordering="month")
    def period(self, obj):
        if obj.month.day != CYCLE_DAY:
            return f"{obj.month:%Y-%m} (이전 집계 · 기간 중복 가능)"
        return f"{obj.month} ~ {cycle_end(obj.month) - timedelta(days=1)}"

    @admin.display(description="추정 사용액 (예약 포함)", ordering="micro_usd")
    def usage_usd(self, obj):
        return f"${obj.micro_usd / 1_000_000:,.6f}"

    @admin.display(description="미니박사 잔여 한도 / 상한")
    def remaining_usd(self, obj):
        if obj.month.day != CYCLE_DAY:
            return "이전 집계"
        left = max(0, CYCLE_CAP - obj.micro_usd)
        return f"${left / 1_000_000:,.6f} / ${CYCLE_CAP / 1_000_000:,.2f}"

    @admin.display(description="환산 원화 (예약 포함)")
    def cost_krw(self, obj):
        return f"{obj.micro_usd * fx() / 1000000:,.2f}" if fx() else "단가 확인 필요"

    def _counts(self, obj):
        if not hasattr(obj, "_usage_counts"):
            calls = AssistantCall.objects.filter(day__gte=obj.month, day__lt=cycle_end(obj.month))
            if obj.month.day != CYCLE_DAY:
                calls = calls.filter(openai_model__isnull=True)
            obj._usage_counts = list(calls.values("openai_model", "status").annotate(n=Count("pk")))
        return obj._usage_counts

    @admin.display(description="모델별 요청 (예약 포함)")
    def model_counts(self, obj):
        if obj.month.day != CYCLE_DAY:
            return "이전 집계"
        counts = self._counts(obj)
        return " · ".join(
            f"{p.model.split('-')[-1].title()} {sum(r['n'] for r in counts if r['openai_model'] == p.model)}건"
            for p in PROFILES
        )

    @admin.display(description="정산 확인 필요")
    def pending(self, obj):
        return sum(r["n"] for r in self._counts(obj) if r["status"] in ("reserved", "uncertain"))

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


from .models import OilOrder, OilPackage


class OilRateForm(forms.ModelForm):
    class Meta:
        model = OilPackage
        fields = "__all__"

    def clean(self):
        data = super().clean()
        if data.get("labor") == 0:
            self.add_error("labor", "공임은 1원 이상 입력하세요.")
        elif all(k in data for k in ("price","labor","filters")):
            total = data["labor"] + data["filters"]
            if total > data["price"]:
                self.add_error("price", f"업체 정산 예정액 {total:,}원이 고객 결제액보다 큽니다. 금액을 확인하세요.")
        return data


@admin.register(OilPackage)
class OilPackageAdmin(admin.ModelAdmin):
    form = OilRateForm
    list_display = ("partner", "name", "price", "labor", "filters", "settlement_total", "active")
    search_fields = ("name","partner__name")

    @admin.display(description="정산 예정액")
    def settlement_total(self, obj):
        return f"{obj.labor + obj.filters:,}원"

    class Media:
        js = ("core/oil-rate-preview.js",)

    list_filter = ("active", "partner")
    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    has_change_permission = has_view_permission
    has_delete_permission = has_view_permission
    has_add_permission = has_module_permission


class OilStateFilter(admin.SimpleListFilter):
    title = "결제 상태"
    parameter_name = "status__exact"

    def lookups(self, request, model_admin):
        return [*OilOrder._meta.get_field("status").choices, ("expired","결제 만료"), ("broken","결제 완료 · 예약·정산 연결 오류")]

    def queryset(self, request, queryset):
        if self.value() == "broken":
            return broken_orders(queryset)
        if self.value() == "expired":
            return queryset.filter(status="waiting",expires__lte=timezone.now())
        if self.value() == "waiting":
            return queryset.filter(status="waiting",expires__gt=timezone.now())
        return queryset.filter(status=self.value()) if self.value() else queryset


class OilTransferFilter(admin.SimpleListFilter):
    title = "본사 실지급 대조"
    parameter_name = "transfer"

    def lookups(self, request, model_admin):
        return (("pending", "작업 완료 · 대조 전"), ("paid", "실지급 대조 완료"),
                ("held", "실지급 후 보류"))

    def queryset(self, request, queryset):
        if self.value() == "pending":
            return queryset.filter(transfer_checked=False, booking__prepaid_settlement__state__in=("due", "received"))
        if self.value() == "paid":
            return queryset.filter(transfer_checked=True)
        if self.value() == "held":
            return queryset.filter(transfer_checked=True, status="review")
        return queryset


@admin.register(OilOrder)
class OilOrderAdmin(admin.ModelAdmin):
    readonly_fields = tuple(field.name for field in OilOrder._meta.fields if field.name != "status") + ("payment_label","settlement_label","check_link")
    list_display = ("reference","partner","scheduled_at","price","payment_label","settlement_label","check_link")
    list_select_related = ("partner","booking__prepaid_settlement")
    list_filter = (OilStateFilter, OilTransferFilter, "booking__prepaid_settlement__state", "partner")

    def get_queryset(self, request):
        from .models import OilSettlementCheck
        return super().get_queryset(request).annotate(transfer_checked=models.Exists(
            OilSettlementCheck.objects.filter(order_id=OuterRef("pk"), action="paid")))

    def get_urls(self):
        from .oil_settlement_review import review_view
        return [path("<int:order_id>/review/", self.admin_site.admin_view(review_view),
                     {"site": self.admin_site}, name="core_oilorder_review")] + super().get_urls()

    @admin.display(description="결제·환불 / 실지급")
    def check_link(self, obj):
        label = "실지급 대조 완료" if obj.transfer_checked else "내역 조회·대조"
        if obj.status == "review":
            label = "기지급 · 보류 검토" if obj.transfer_checked else "보류 검토"
        return format_html('<a href="{}">{}</a>', reverse("admin:core_oilorder_review", args=[obj.pk]), label)

    @admin.display(description="결제 상태")
    def payment_label(self, obj):
        return obj.status_label

    @admin.display(description="업체 정산")
    def settlement_label(self, obj):
        entry = getattr(obj.booking,"prepaid_settlement",None)
        if obj.status == "paid" and (not entry or entry.partner_id != obj.partner_id
                or obj.booking.partner_id != obj.partner_id or entry.reference != obj.reference):
            return "예약·정산 연결 확인 필요"
        return f"{entry.get_state_display()} · {entry.total:,}원" if entry else "—"

    def changelist_view(self, request, extra_context=None):
        return super().changelist_view(request, {**(extra_context or {}),"title":"포트원 선결제 주문 및 정산"})

    search_fields = ("reference",)
    ordering = ("-id",)
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    has_delete_permission = has_change_permission

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

from .models import DoctorReview
from . import repair_case_admin  # noqa: F401

class DoctorQueueFilter(admin.SimpleListFilter):
    title = '접수 상태'
    parameter_name = 'queue'

    def lookups(self, request, model_admin):
        return [('open','미해결 · 검토 대기'), ('done','미해결 · 검토 완료'), ('solved','해결 평가')]

    def queryset(self, request, queryset):
        if self.value() == 'solved':
            return queryset.filter(helpful=True)
        if self.value() in ('open','done'):
            return queryset.filter(helpful=False, done=self.value() == 'done')
        return queryset


@admin.register(DoctorReview)
class DoctorReviewAdmin(admin.ModelAdmin):
    change_list_template = 'admin/doctor_reviews.html'
    list_display = ('created', 'state_label', 'shared_question', 'answer_type', 'memo')
    list_display_links = ('created','shared_question')
    list_filter = (DoctorQueueFilter, 'kind')
    search_fields = ('question', 'memo')
    fields = ('created', 'state_label', 'shared_question', 'answer_type', 'done', 'memo')
    readonly_fields = fields[:4]
    ordering = ('helpful', 'done', '-created')

    def get_fields(self, request, obj=None):
        return self.readonly_fields if obj and obj.helpful else self.fields

    def has_add_permission(self, request):
        return False

    @admin.display(description='접수 상태')
    def state_label(self, obj):
        if obj.helpful:
            return '해결 평가'
        return '미해결 · 검토 완료' if obj.done else '미해결 · 검토 대기'

    @admin.display(description='공유한 질문')
    def shared_question(self, obj):
        return '질문 비공유' if obj.helpful else obj.question

    @admin.display(description='답변 유형')
    def answer_type(self, obj):
        return {'ai':'AI 상담', 'clarify':'추가 질문', 'guide':'사용 가이드',
                'ledger':'정비 기록', 'safety':'안전 안내', 'quote':'견적 안내',
                'offline':'상담 미지원', 'unavailable':'응답 실패', 'limit':'한도 도달'}.get(obj.kind, obj.kind)

    def changelist_view(self, request, extra_context=None):
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        data = self.get_queryset(request).aggregate(
            pending=Count('pk',filter=models.Q(helpful=False,done=False)),
            reviewed=Count('pk',filter=models.Q(helpful=False,done=True)),
            solved=Count('pk',filter=models.Q(helpful=True)))
        return super().changelist_view(request, {**(extra_context or {}), **data,
            'title':'미니박사 미해결 신고와 답변 평가'})

    def get_urls(self):
        return [path('check/', self.admin_site.admin_view(self.check_flow),
                     name='core_doctorreview_check')] + super().get_urls()

    def check_flow(self, request):
        from django.views.decorators.http import require_POST
        from .doctor_check import run_check
        if not request.user.is_superuser:
            raise PermissionDenied

        @require_POST
        def check(req):
            try:
                rows = run_check(req, self)
            except ValueError:
                messages.error(req, '점검 실패 · 앱 응답이나 접수 내역을 확인하세요. 잠시 후 다시 시도해 주세요.')
            else:
                messages.success(req, '연동 점검 통과 · ' + ' / '.join(rows) +
                                 ' · 중복 접수 없음 · 테스트 기록 0건 유지')
            return HttpResponseRedirect(reverse('admin:core_doctorreview_changelist'))
        return check(request)

from .models import CafeQuestion

@admin.register(CafeQuestion)
class CafeQuestionAdmin(admin.ModelAdmin):
    list_display = ('created','status','error_code','article')
    list_display_links = None
    list_filter = ('status','created')
    fields = readonly_fields = list_display
    def has_add_permission(self, request):
        return False
    def has_change_permission(self, request, obj=None):
        return False
    has_delete_permission = has_change_permission

    def changelist_view(self, request, extra_context=None):
        if not self.has_view_permission(request):
            raise PermissionDenied
        totals = self.get_queryset(request).aggregate(
            started=Count('pk'), posted=Count('pk', filter=models.Q(status='posted')))
        title = '미니박사 카페 질문 · 인증 시작 {started}건 · 게시 완료 {posted}건'.format(**totals)
        return super().changelist_view(request, {**(extra_context or {}), 'title': title})

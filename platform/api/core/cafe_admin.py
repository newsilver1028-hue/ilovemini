from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Case, CharField, F, Value, When
from django.db.models.functions import Coalesce, NullIf, Trim
from django.http import Http404, HttpResponseNotAllowed, HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html

from .cafe_members import STATUS_LABELS, cafe_nickname, cafe_status, lock_member, nickname_key, usable_nickname
from .models import CafeNicknameCheck


class CafeStatusFilter(admin.SimpleListFilter):
    title = "카페 닉네임 확인"
    parameter_name = "cafe_status"

    def lookups(self, request, model_admin):
        return tuple(STATUS_LABELS.items())

    def queryset(self, request, queryset):
        if self.value() not in STATUS_LABELS:
            return queryset
        return queryset.alias(
            _cafe_alias=Coalesce(
                NullIf(Trim("naver_identity__cafe_nickname"), Value("")),
                Trim("apple_identity__cafe_nickname"), Value(""), output_field=CharField(),
            )
        ).alias(
            _cafe_status=Case(
                When(_cafe_alias="", then=Value("empty")),
                When(cafe_nickname_check__nickname=F("_cafe_alias"), then=Value("verified")),
                default=Value("pending"), output_field=CharField(),
            )
        ).filter(_cafe_status=self.value())


class CafeMemberAdminMixin:
    def get_urls(self):
        return [
            path("<int:object_id>/cafe-nickname/", self.admin_site.admin_view(self.cafe_review),
                 name="auth_user_cafe_nickname"),
        ] + super().get_urls()

    @admin.display(description="카페 닉네임", empty_value="—")
    def display_cafe_nickname(self, obj):
        return cafe_nickname(obj) or None

    @admin.display(description="카페 확인 상태")
    def display_cafe_check(self, obj):
        state = cafe_status(obj)
        if state == "empty":
            return STATUS_LABELS[state]
        url = reverse(f"{self.admin_site.name}:auth_user_cafe_nickname", args=[obj.pk])
        return format_html('<a href="{}" title="카페 닉네임 확인 내역">{} ›</a>', url, STATUS_LABELS[state])

    @transaction.atomic
    def cafe_review(self, request, object_id):
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        if request.method == "POST":
            if not self.has_change_permission(request):
                raise PermissionDenied
            try:
                lock_member(object_id)
            except self.model.DoesNotExist as exc:
                raise Http404 from exc
        member = self.get_object(request, str(object_id))
        if not member:
            raise Http404
        if not self.has_view_or_change_permission(request, member):
            raise PermissionDenied
        alias = cafe_nickname(member)
        state = cafe_status(member)
        check = getattr(member, "cafe_nickname_check", None)
        current = state == "verified"
        can_edit = self.has_change_permission(request, member)
        change_url = reverse(f"{self.admin_site.name}:auth_user_change", args=[member.pk])
        review_url = reverse(f"{self.admin_site.name}:auth_user_cafe_nickname", args=[member.pk])
        action = "revoke" if current else "verify"
        revision = str(check.pk) if check else ""
        if request.method == "POST":
            if not can_edit:
                raise PermissionDenied
            if (request.POST.get("nickname") != alias or not alias or request.POST.get("action") != action
                    or request.POST.get("revision") != revision):
                self.message_user(request, "닉네임이나 확인 상태가 바뀌었습니다. 다시 확인해 주세요.", messages.ERROR)
                return HttpResponseRedirect(review_url)
            if current:
                check.delete()
                message = "카페 닉네임 확인을 해제했습니다."
            else:
                if (not usable_nickname(alias) or not member.is_active
                        or request.POST.get("compared") != "yes"):
                    self.message_user(request, "활성 회원의 닉네임을 카페에서 대조한 뒤 확인해 주세요.", messages.ERROR)
                    return HttpResponseRedirect(review_url)
                try:
                    with transaction.atomic():
                        CafeNicknameCheck.objects.filter(user=member).delete()
                        CafeNicknameCheck.objects.create(user=member, nickname=alias,
                            nickname_key=nickname_key(alias), verified_by=request.user)
                except IntegrityError:
                    self.message_user(request, "다른 회원에게 확인된 닉네임입니다. 중복 가입 여부를 확인해 주세요.", messages.ERROR)
                    return HttpResponseRedirect(review_url)
                message = "카페 닉네임을 확인했습니다."
            self.log_change(request, member, message)
            self.message_user(request, message)
            return HttpResponseRedirect(change_url)
        return TemplateResponse(request, "admin/cafe_nickname.html", {
            **self.admin_site.each_context(request),
            "title": "카페 닉네임 확인", "member": member, "opts": self.model._meta,
            "alias": alias, "naver_alias": getattr(getattr(member, "naver_identity", None), "nickname", ""),
            "check": check if current else None, "state_label": STATUS_LABELS[state],
            "action": action, "revision": revision, "change_url": change_url,
            "can_review": can_edit and alias and (current or member.is_active),
        })

"""Checks shared by single and bulk decisions on workshop access requests."""
from django import forms
from django.contrib.auth import get_user_model

from .models import AppReviewAccount, Partner, PartnerAccessRequest, PartnerStaff


def approval_error(application, manage, verify):
    if not (manage or verify):
        return "예약 관리 또는 정비기록 인증 권한을 하나 이상 선택하세요."
    if not Partner.objects.filter(pk=application.partner_id, is_active=True).exists():
        return "비활성 업체의 신청은 승인할 수 없습니다."
    user = get_user_model().objects.select_for_update().get(pk=application.user_id)
    if not user.is_active or user.is_superuser or AppReviewAccount.objects.filter(user=user).exists():
        return "이 계정에는 업체 권한을 부여할 수 없습니다."
    if PartnerStaff.objects.filter(user=user, is_active=True).exclude(partner_id=application.partner_id).exists():
        return "기존에 소속된 업체가 있습니다. 회원 관리에서 소속을 먼저 확인하세요."
    return ""


class AccessDecisionForm(forms.ModelForm):
    class Meta:
        model = PartnerAccessRequest
        fields = ("status", "can_manage_bookings", "can_verify_records")
        help_texts = {
            "status": "승인하려면 담당 업무를 선택하세요. 대기로 저장하면 권한은 변경되지 않습니다.",
        }

    def clean(self):
        data = super().clean()
        status = data.get("status")
        if not self.instance.pk or not status:
            return data
        current = PartnerAccessRequest.objects.select_for_update().get(pk=self.instance.pk)
        if current.updated_at != self.instance.updated_at:
            raise forms.ValidationError("신청이 변경되었습니다. 새로고침 후 확인하세요.")
        if current.status != PartnerAccessRequest.Status.PENDING:
            raise forms.ValidationError("이미 처리된 신청입니다. 기존 권한은 협력업체 담당자에서 변경하세요.")
        if status == PartnerAccessRequest.Status.APPROVED:
            reason = approval_error(current, data.get("can_manage_bookings"), data.get("can_verify_records"))
            if reason:
                self.add_error("status", reason)
        return data

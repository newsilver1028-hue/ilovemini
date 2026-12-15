"""Optional AI consent shared by a member's signed-in devices."""

from django.utils import timezone
from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.views import APIView

from .ai_providers import consent_notice
from .models import MemberConsent


def consent_status(user):
    notice = consent_notice()
    accepted = user.is_authenticated and MemberConsent.objects.filter(
        user=user,
        ai_accepted_at__isnull=False,
        ai_notice_version=notice["consent_version"],
    ).exists()
    return {**notice, "accepted": accepted}


class AssistantConsentView(APIView):
    """Guests can read the disclosure at sign-up, never modify a preference."""

    def get_permissions(self):
        if self.request.method in ("GET", "HEAD"):
            return [permissions.AllowAny()]
        return [permissions.IsAuthenticated()]

    def finalize_response(self, *args, **kwargs):
        response = super().finalize_response(*args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response

    def get(self, request):
        return Response(consent_status(request.user))

    def put(self, request):
        accepted = request.data.get("accepted") if isinstance(request.data, dict) else None
        if type(accepted) is not bool:
            return Response({"detail": "동의 여부를 선택해 주세요."}, status=400)
        notice = consent_notice()
        version = notice["consent_version"]
        if accepted and request.data.get("consent_version") != version:
            return Response(
                {"detail": "AI 상담 안내가 변경됐어요. 새 안내를 확인해 주세요."},
                status=409,
            )
        # Never infer agreement from a previous question or required sign-up terms.
        # A withdrawal must also work after the provider list has changed.
        saved = MemberConsent.objects.filter(user=request.user).update(
            ai_accepted_at=timezone.now() if accepted else None,
            ai_notice_version=version if accepted else None,
        )
        if not saved:
            return Response({"detail": "다시 로그인한 뒤 설정해 주세요."}, status=409)
        return Response({**notice, "accepted": accepted})

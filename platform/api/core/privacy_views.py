import os

from django.shortcuts import render
from django.views.decorators.http import require_GET


def privacy_contact_email():
    return os.getenv("PRIVACY_CONTACT_EMAIL", "bimmerang@naver.com")


@require_GET
def privacy_policy(request):
    return render(
        request,
        "public/privacy_policy.html",
        {
            "controller_name": os.getenv("PRIVACY_SERVICE_NAME", "아이러브미니"),
            "legal_entity_name": os.getenv("PRIVACY_LEGAL_ENTITY_NAME", "유엠(um)"),
            "business_registration_number": os.getenv(
                "PRIVACY_BUSINESS_REGISTRATION_NUMBER", "120-11-92135"
            ),
            "privacy_contact_email": privacy_contact_email(),
            "effective_date": os.getenv(
                "PRIVACY_POLICY_EFFECTIVE_DATE",
                "대표 확정 전 — 시행일을 PRIVACY_POLICY_EFFECTIVE_DATE에 넣어 주세요",
            ),
        },
    )


@require_GET
def terms_of_service(request):
    return render(
        request,
        "public/terms_of_service.html",
        {"privacy_contact_email": privacy_contact_email()},
    )

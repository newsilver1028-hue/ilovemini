"""Synthetic repair sources for the isolated Django tests only."""
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.utils import timezone

from .models import DoctorReview, Partner, PartnerWorkOrder, RepairCase


def repair_case(*, member_report=False, status="approved", **overrides):
    values = dict(manufacturer="현대", model_name="그랜저", vehicle_code="", model_year=None,
                  question="루프랙 고정 소음", outcome="고정부 점검 후 소음이 사라졌습니다.",
                  resolved=True, rights_ref=("direct" if member_report else "partner") + ":ticket-001",
                  allow_ai=True, allow_training=False)
    values.update(overrides)
    users = get_user_model().objects
    if member_report:
        source = DoctorReview.objects.create(
            token=uuid4(), member=users.create_user(str(uuid4())), helpful=False,
            question="원문 루프랙 고정 소음에 대해 질문합니다", kind="ai", done=True,
        )
        case = RepairCase.objects.get(report=source)
    else:
        source = PartnerWorkOrder.objects.create(
            partner=Partner.objects.get_or_create(name="테스트 정비소")[0],
            vehicle_model=f"{values['manufacturer']} {values['model_name']}",
            status="completed", completed_at=timezone.now(), customer_name="고객테스트",
            customer_concern="원문 루프랙 고정 소음", inspection_notes="원문 점검",
            work_notes="원문 작업", internal_note="비공개 메모",
        )
        case = RepairCase.objects.get(work_order=source)
    if status != "pending":
        for key, value in values.items():
            setattr(case, key, value)
        case.status = status
        case.reviewed_by = users.create_superuser(str(uuid4()))
        case.reviewed_at = timezone.now()
        case.save()
    return case

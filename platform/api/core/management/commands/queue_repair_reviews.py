"""Optional backfill of review references. Never approve or copy original text."""
from django.core.management.base import BaseCommand, CommandError

from core.models import DoctorReview, PartnerWorkOrder
from core.repair_knowledge import eligible_source, sync_source


class Command(BaseCommand):
    help = "기존 정비 완료 건과 자발적 공유 질문 중 검토 대기 목록에 추가할 건수를 확인합니다."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="요약과 이용 권한이 비어 있는 대기 건만 추가합니다.")
        parser.add_argument("--limit", type=int, default=100, help="출처별 최대 건수 (기본 100건)")

    def handle(self, *, apply, limit, **options):
        if not 1 <= limit <= 1000:
            raise CommandError("출처별 건수는 1~1000 사이로 지정해 주세요.")
        orders = (PartnerWorkOrder.objects.filter(
            repaircase__isnull=True, status=PartnerWorkOrder.Status.COMPLETED, completed_at__isnull=False,
        ).exclude(customer_concern="").exclude(work_notes="").select_related(
            "booking", "partner_vehicle",
        ).only("status", "completed_at", "partner_id", "customer_concern", "work_notes",
               "booking__customer_id", "booking__partner_id", "partner_vehicle__partner_id"))
        reports = (DoctorReview.objects.filter(repaircase__isnull=True, helpful=False)
                   .exclude(question="").only("helpful", "question"))
        for label, candidates in (("정비 기록", orders), ("회원 공유 질문", reports)):
            count = 0
            for source in candidates.order_by("pk").iterator(chunk_size=100):
                if not eligible_source(source):
                    continue
                if not apply or sync_source(source, missing_only=True):
                    count += 1
                if count >= limit:
                    break
            result = "검토 대기에 추가" if apply else "추가 가능"
            self.stdout.write(f"{label} {count}건 {result}")

"""Export only case summaries explicitly cleared for training, without uploading."""
import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from core import repair_knowledge
from core.doctor_cases import _summary
from core.models import DoctorCase
from .._private_jsonl import private_output


def _training_pairs():
    cafe = (
        DoctorCase.objects.filter(allow_training=True)
        .exclude(post__rights_ref="")
        .order_by("post_id")
        .values_list("question", "outcome", "post__rights_ref")
    )
    for question, outcome, rights in cafe.iterator():
        if rights.strip():
            yield question, outcome

    repairs = repair_knowledge.usable_cases("training").order_by("pk")
    for case in repairs.iterator():
        # Recheck the approval and original source before using each summary.
        if repair_knowledge.is_usable(case, "training"):
            yield case.question, case.outcome


class Command(BaseCommand):
    help = "학습 이용이 승인된 카페·정비·회원 사례의 문답 요약만 로컬 JSONL 파일로 내보냅니다."

    def add_arguments(self, parser):
        parser.add_argument("target", metavar="OUTPUT", type=Path)

    def handle(self, target, **options):
        seen = set()
        with private_output(target) as draft:
            for question, outcome in _training_pairs():
                try:
                    question = _summary(question, 120)
                    outcome = _summary(outcome, 180)
                except ValueError:
                    raise CommandError("문답 요약을 다시 검토해 주세요. 내보내기를 취소했습니다.") from None
                key = (" ".join(question.split()), " ".join(outcome.split()))
                if key in seen:
                    continue
                seen.add(key)
                messages = [
                    {"role": "user", "content": question},
                    {"role": "assistant", "content": outcome},
                ]
                draft.write(json.dumps({"messages": messages}, ensure_ascii=False) + "\n")
            if not seen:
                raise CommandError("학습 이용이 승인된 사례가 없습니다.")
        self.stdout.write(f"학습용 문답 {len(seen)}건을 로컬 파일에 저장했습니다.")

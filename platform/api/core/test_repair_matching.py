from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from .doctor_cases import case_links, matching_cases
from .management.commands.import_mini_doctor import load
from .models import DoctorCase, PartnerWorkOrder
from .repair_fixtures import repair_case
from .test_doctor_cases import ROW


SYMPTOM = "루프랙 고정 소음"


def mini_case(**changes):
    values = dict(manufacturer="MINI", model_name="쿠퍼", vehicle_code="F56", question=f"F56 {SYMPTOM}")
    return repair_case(**{**values, **changes})


@override_settings(MINI_DOCTOR_CASES_ENABLED=True)
class RepairMatchingTests(TestCase):
    def test_non_mini_requires_matching_make_model_and_two_symptom_terms(self):
        case = repair_case(model_year=2022)
        load(ROW)
        self.assertEqual(matching_cases(SYMPTOM, "현대 그랜저 2022년형"), [case])
        self.assertEqual(matching_cases(f"현대 그랜저 {SYMPTOM}", ""), [case])
        self.assertEqual(case_links([case]), [])
        for vehicle, question in (
            ("", SYMPTOM), ("현대", SYMPTOM), ("기아 K5", SYMPTOM),
            ("현대 아반떼", SYMPTOM), ("현대 그랜저 2020년형", SYMPTOM),
            ("현대 그랜저", f"기아 K5 {SYMPTOM}"), ("현대 그랜저", f"아반떼 {SYMPTOM}"),
            ("현대 그랜저", f"F56 {SYMPTOM}"), ("현대 그랜저", f"히터 {SYMPTOM}"),
            ("현대 그랜저", "현대 그랜저 2022년식 소음이 나요"),
        ):
            with self.subTest(vehicle=vehicle, question=question):
                self.assertEqual(matching_cases(question, vehicle), [])

    def test_combined_ranking_deduplication_limit_and_cafe_links(self):
        load(ROW)
        cafe = DoctorCase.objects.get()
        best = mini_case(question=f"F56 {SYMPTOM} 진동")
        mini_case(outcome=cafe.outcome.rstrip("."))
        mini_case(question="F56 루프랙 소음", outcome="루프랙 위치 점검 후 소음이 사라졌습니다.")
        results = matching_cases(f"{SYMPTOM} 진동", "MINI 쿠퍼 F56")
        self.assertEqual(results, [best, cafe])
        self.assertEqual(case_links(results), [{
            "role": "case", "title": "미니박사 해결 사례 1",
            "url": f"https://m.cafe.naver.com/minilover/{cafe.post_id}",
        }])

    def test_mini_chassis_year_and_generation_must_not_conflict(self):
        case = mini_case(question=f"F56 3세대 {SYMPTOM}", model_year=2022)
        self.assertEqual(matching_cases(f"F56 {SYMPTOM}", ""), [case])
        for vehicle in ("MINI 쿠퍼", "MINI 쿠퍼 R56", "MINI 쿠퍼 F56 2세대", "MINI 쿠퍼 F56 2021년형"):
            with self.subTest(vehicle=vehicle):
                self.assertEqual(matching_cases(SYMPTOM, vehicle), [])
        self.assertEqual(matching_cases(f"R56 {SYMPTOM}", "MINI 쿠퍼 F56"), [])

    def test_permissions_and_current_source_are_required_even_with_an_index(self):
        case = repair_case()
        repair_case(allow_ai=False, allow_training=True, outcome="추가 점검으로 소음이 사라졌습니다.")
        self.assertEqual(matching_cases(SYMPTOM, "현대 그랜저"), [case])
        # Simulate an origin changing outside the normal reindex hooks.
        PartnerWorkOrder.objects.filter(pk=case.work_order_id).update(work_notes="검토 뒤 변경된 정비 내역")
        self.assertEqual(matching_cases(SYMPTOM, "현대 그랜저"), [])

    def test_aggregate_only_summary_terms_and_check_sources_in_bulk(self):
        repair_case()
        repair_case(member_report=True, outcome="부품 재조립 후 소음이 사라졌습니다.")
        with CaptureQueriesContext(connection) as queries:
            matches = matching_cases(SYMPTOM, "현대 그랜저")
        self.assertEqual(len(matches), 2)
        self.assertEqual(len(queries), 2)
        aggregate = queries[0]["sql"].lower()
        self.assertIn("core_repaircaseterm", aggregate)
        self.assertNotIn("work_notes", aggregate)
        self.assertNotIn("customer_concern", aggregate)
        self.assertNotIn("core_doctorreview", aggregate)

    def test_conflicting_model_and_generation_in_summary_are_not_evidence(self):
        repair_case(question=f"현대 아반떼 {SYMPTOM}")
        repair_case(question=f"7세대 {SYMPTOM}")
        self.assertEqual(matching_cases(f"6세대 {SYMPTOM}", "현대 그랜저"), [])
        mini_case()
        self.assertEqual(matching_cases(SYMPTOM, "MINI 컨버터블 F56"), [])

    def test_member_report_is_not_a_cafe_post_and_switch_disables_all_queries(self):
        case = repair_case(member_report=True)
        results = matching_cases(SYMPTOM, "현대 그랜저")
        self.assertEqual(results, [case])
        self.assertEqual(case_links(results), [])
        with override_settings(MINI_DOCTOR_CASES_ENABLED=False), self.assertNumQueries(0):
            self.assertEqual(matching_cases(SYMPTOM, "현대 그랜저"), [])
            self.assertEqual(matching_cases(SYMPTOM, "MINI 쿠퍼 F56"), [])

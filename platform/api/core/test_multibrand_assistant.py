import json
from datetime import date
from importlib import import_module
from unittest.mock import patch
from uuid import uuid4

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from .assistant import safe_car
from .models import Vehicle, VehicleOwnership
from .test_assistant import URL, ai_result
from .vehicle_brands import vehicle_catalog


class VehicleMigrationTests(TestCase):
    def test_correct_only_explicit_legacy_makes(self):
        migration = import_module("core.migrations.0072_vehicle_manufacturer")
        self.assertEqual(set(migration.MAKES), set(vehicle_catalog) - {"MINI"})
        rows = [
            ("MINI", "BMW 5시리즈", "BMW"),
            ("MINI", "현대 그랜저", "현대"),
            ("MINI", "기아 카니발", "기아"),
            ("MINI", "BMW MINI 쿠퍼", "MINI"),
            ("MINI", "BMW 미니 컨버터블", "MINI"),
            ("MINI", "로드스터", "MINI"),
            ("MINI", "MINI 3도어", "MINI"),
            ("테슬라", "로드스터", "테슬라"),
        ]
        Vehicle.objects.bulk_create([Vehicle(manufacturer=b, model_name=m) for b, m, _ in rows])
        editor = connection.schema_editor()
        for _ in range(2):
            migration.correct_legacy_makes(apps, editor)
            self.assertEqual(list(Vehicle.objects.order_by("pk").values_list("manufacturer", flat=True)),
                             [target for _, _, target in rows])

    def test_all_catalog_models_are_safe_labels(self):
        for brand, names in vehicle_catalog.items():
            for model in names:
                name = f"{brand} {model}"
                self.assertEqual(safe_car(Vehicle(manufacturer="MINI", model_name=name)), name)
        self.assertEqual(safe_car(Vehicle(manufacturer="현대", model_name="현대 홍길동 123가4567")), "현대")
        self.assertEqual(safe_car(Vehicle(manufacturer="MINI", model_name="아무 차종")), "")


@override_settings(MINI_DOCTOR_CASES_ENABLED=True)
class MultiBrandAssistantTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = get_user_model().objects.create_user("my-two-cars")
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        self.mini = Vehicle.objects.create(model_name="MINI 쿠퍼", generation="F56")
        self.car = Vehicle.objects.create(
            model_name="기아 카니발", manufacturer="MINI", nickname="가족차",
            plate_number="23가4567", model_year=2022, generation="F56",
        )
        for car in (self.mini, self.car):
            VehicleOwnership.objects.create(vehicle=car, user=self.user)

    def ask(self, q, **data):
        data.setdefault("vehicle_id", self.car.pk)
        return self.api.post(URL, dict(question=q, request_id=str(uuid4()), **data), format="json")

    @patch("core.assistant.complete", return_value=ai_result())
    @patch("core.assistant.settle")
    @patch("core.assistant.reserve", return_value=(object(), None))
    @patch("core.assistant.enabled", return_value=True)
    @patch("core.assistant.matching_cases", return_value=[])
    def test_prompt_and_context_exclude_other_car(self, cases, enabled, reserve, settle, complete):
        reply = self.ask("루프랙 고정 방법이 궁금해요", consent=True)
        self.assertEqual(reply.json()["kind"], "ai")
        messages = complete.call_args.args[0]
        self.assertEqual(json.loads(messages[1]["content"])["vehicle"], "기아 카니발 2022년형")
        for word in ("4567", "가족차", "F56", "쿠퍼"):
            self.assertNotIn(word, str(messages))
        cases.assert_called_once_with("루프랙 고정 방법이 궁금해요", "기아 카니발 2022년형")
        changed = self.ask("이어갈게요", vehicle_id=self.mini.pk, context=reply.json()["context"])
        self.assertEqual(changed.status_code, 409)
        complete.assert_called_once()

    def test_no_mini_specific_manual_when_switching_to_other_car(self):
        for question in ("컨버터블 지붕이 열리다 멈췄어요", "사이드미러 후진", "엔진오일 교환주기", "첫차 구매"):
            result = self.ask(question, guide_only=True).json()
            self.assertIn(result["kind"], ("clarify", "guide"))
            self.assertNotIn("MINI", result["answer"])
            self.assertNotIn("CBS", result["answer"])
            self.assertNotIn("miniusa.com", str(result))
        self.assertEqual(self.ask("브레이크 밀려요", guide_only=True).json()["kind"], "safety")

    @patch("core.assistant_quotes.timezone.localdate", return_value=date(2026, 12, 15))
    def test_no_price_by_wheel_diameter_only(self, clock):
        result = self.ask("타이어 17인치 교체 비용", guide_only=True).json()
        self.assertIn("전체 규격", result["answer"])
        self.assertNotIn("참고가", result["answer"])
        self.assertEqual(result["choices"], [])
        exact = self.ask("205/45R17", guide_only=True, context=result["context"]).json()
        self.assertIn("205/45R17", exact["answer"])
        self.assertIn("참고가", exact["answer"])
        self.assertFalse(exact["charged"])

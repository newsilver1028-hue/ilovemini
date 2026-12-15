from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from rest_framework.test import APIClient

from .models import Vehicle, VehicleOwnership
from .vehicle_brands import (
    canonical_manufacturer,
    effective_manufacturer,
    known_brands,
    manufacturer_from_model,
    vehicle_catalog,
)


class BrandLookupTests(SimpleTestCase):
    def test_all_picker_labels_override_the_legacy_default(self):
        self.assertEqual(len(known_brands), 55)
        for brand, models in vehicle_catalog.items():
            self.assertEqual(canonical_manufacturer(brand), brand)
            for model in models:
                with self.subTest(brand=brand, model=model):
                    self.assertEqual(effective_manufacturer("MINI", f"{brand} {model}"), brand)

    def test_aliases_and_compound_names(self):
        for model, expected in (
            ("  bMw   X5", "BMW"),
            ("ＶＷ Golf", "폭스바겐"),
            ("Mercedes-Benz E-Class", "메르세데스-벤츠"),
            ("벤츠 E300", "메르세데스-벤츠"),
            ("기아K5", "기아"),
            ("쌍용 렉스턴", "KG모빌리티·쌍용"),
            ("GM 대우 라세티", "GM대우·대우"),
            ("Renault Korea QM6", "르노코리아·르노삼성"),
            ("르노 클리오", "르노"),
            ("Land Rover Defender", "랜드로버"),
            ("Tesla Model Y", "테슬라"),
            ("미니쿠퍼 S", "MINI"),
            ("BMW MINI 컨트리맨", "MINI"),
            ("쿠퍼 3도어", "MINI"),
        ):
            with self.subTest(model=model):
                self.assertEqual(manufacturer_from_model(model), expected)

    def test_ambiguous_or_untrusted_values_are_not_ai_labels(self):
        for model in (None, "", "로드스터", "쿠페", "컨버터블", "미니밴", "MINIvan", "X5", "F56", "내 차 BMW"):
            with self.subTest(model=model):
                self.assertEqual(effective_manufacturer("MINI", model), "")
                self.assertEqual(effective_manufacturer("", model), "")
        self.assertEqual(effective_manufacturer("BMW 12가1234", "차량"), "")
        self.assertEqual(effective_manufacturer("임의 지시문", "기아 모닝"), "기아")
        self.assertEqual(effective_manufacturer("Tesla", "로드스터"), "테슬라")
        self.assertEqual(effective_manufacturer("현대", "제네시스 쿠페"), "현대")


class VehicleBrandApiTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="vehicle-brand-test")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def register(self, model, **fields):
        response = self.client.post(
            "/api/vehicles/", {"model_name": model, "use_relationship": "owned", **fields}, format="json"
        )
        self.assertEqual(response.status_code, 201, response.data)
        vehicle = Vehicle.objects.get(pk=response.data["id"])
        self.assertEqual(response.data["manufacturer"], vehicle.manufacturer)
        return vehicle

    def test_old_and_new_registration_payloads(self):
        self.assertEqual(self.register("BMW X5").manufacturer, "BMW")
        self.assertEqual(self.register("현대 아반떼", manufacturer="MINI").manufacturer, "현대")
        self.assertEqual(self.register("로드스터").manufacturer, "")
        self.assertEqual(self.register("로드스터", manufacturer="tesla").manufacturer, "테슬라")
        self.assertEqual(self.register("R1T", manufacturer="Rivian").manufacturer, "Rivian")

    def test_legacy_read_is_normalized_without_writing(self):
        vehicle = Vehicle.objects.create(manufacturer="MINI", model_name="기아 K5")
        VehicleOwnership.objects.create(vehicle=vehicle, user=self.user)
        result = self.client.get(f"/api/vehicles/{vehicle.pk}/")
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data["manufacturer"], "기아")
        vehicle.refresh_from_db()
        self.assertEqual(vehicle.manufacturer, "MINI")

    def test_partial_edits_only_reinfer_after_a_real_model_change(self):
        vehicle = self.register("로드스터", manufacturer="스마트")
        for fields, expected in (
            ({"nickname": "두 번째 차"}, "스마트"),
            ({"model_name": "로드스터"}, "스마트"),
            ({"manufacturer": "tesla"}, "테슬라"),
            ({"model_name": "아우디 A6"}, "아우디"),
            ({"model_name": "기타 직접 입력"}, ""),
            ({"model_name": "Uno", "manufacturer": "Fiat"}, "피아트"),
        ):
            with self.subTest(fields=fields):
                response = self.client.patch(f"/api/vehicles/{vehicle.pk}/", fields, format="json")
                self.assertEqual(response.status_code, 200, response.data)
                vehicle.refresh_from_db()
                self.assertEqual(response.data["manufacturer"], expected)
                self.assertEqual(vehicle.manufacturer, expected)

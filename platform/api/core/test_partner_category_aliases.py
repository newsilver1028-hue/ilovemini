from django.test import TestCase

from .models import Partner, PartnerServiceCategoryOption
from .serializers import PartnerSerializer


class PartnerCategoryAliasTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        PartnerServiceCategoryOption.objects.all().update(is_active=False)
        for index, name in enumerate(["경정비", "휠.타이어", "신차패키지"]):
            PartnerServiceCategoryOption.objects.update_or_create(
                name=name, defaults={"is_active": True, "display_order": index}
            )

    def catalog(self):
        response = self.client.get("/api/partners/")
        self.assertEqual(response.status_code, 200)
        rows = response.data
        if isinstance(rows, dict):
            rows = rows["results"]
        return {row["name"]: row["service_categories"] for row in rows}

    def test_list_groups_only_otherwise_unassigned_shops_and_keeps_detail_and_db_intact(self):
        fixtures = {
            "포텐타이어": ["타이어", "휠"],
            "티스테이션": ["타이어"],
            "힐링타이어": ["휠 복원"],
            "인치업매니아 송파점": ["휠", "타이어"],
        }
        for name, services in fixtures.items():
            Partner.objects.create(name=name, is_active=True, service_categories=services)
        rows = self.catalog()
        for partner in Partner.objects.all():
            original = fixtures[partner.name]
            self.assertEqual(rows[partner.name], [*original, "휠·타이어"])
            self.assertEqual(partner.service_categories, original)
            detail = self.client.get(f"/api/partners/{partner.pk}/")
            self.assertEqual(detail.data["service_categories"], original)

    def test_existing_groups_duplicates_and_unrelated_services_are_unchanged(self):
        fixtures = {
            "대한민국대표 금호타이어": ["신차패키지", "타이어"],
            "정비점": ["수입차 정비", "휠"],
            "기존 분류": ["휠", "휠.타이어"],
            "통합 분류": ["타이어", "휠·타이어"],
            "기타": ["스티어링 휠"],
        }
        for name, services in fixtures.items():
            Partner.objects.create(name=name, is_active=True, service_categories=services)
        self.assertEqual(self.catalog(), fixtures)

    def test_sync_normalizes_once_in_order_and_respects_disabled_options(self):
        Partner.objects.create(name="포텐타이어", is_active=True, service_categories=["타이어"])
        PartnerServiceCategoryOption.objects.create(name="휠·타이어", display_order=4)
        sync = self.client.get("/api/app/sync/").data
        self.assertEqual(sync["service_categories"], ["경정비", "휠·타이어", "신차패키지"])
        self.assertEqual(self.catalog()["포텐타이어"], ["타이어", "휠·타이어"])
        # Bypass save signals to check that the public revision covers displayed categories.
        PartnerServiceCategoryOption.objects.filter(name__in=["휠.타이어", "휠·타이어"]).update(is_active=False)
        disabled = self.client.get("/api/app/sync/").data
        self.assertNotEqual(sync["public_revision"], disabled["public_revision"])
        self.assertEqual(disabled["service_categories"], ["경정비", "신차패키지"])
        self.assertEqual(self.catalog()["포텐타이어"], ["타이어"])

    def test_category_query_is_shared_by_all_rows_and_scoped_to_one_serialization(self):
        for index in range(5):
            Partner.objects.create(name=f"업체 {index}", is_active=True, service_categories=["타이어"])
        shops = list(Partner.objects.prefetch_related("introduction_images"))
        with self.assertNumQueries(1):
            rows = PartnerSerializer(shops, many=True).data
        self.assertTrue(all(row["service_categories"] == ["타이어", "휠·타이어"] for row in rows))
        PartnerServiceCategoryOption.objects.create(name="타이어")
        self.assertEqual(PartnerSerializer(shops, many=True).data[0]["service_categories"], ["타이어"])

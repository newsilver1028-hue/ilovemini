from io import BytesIO
from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse
from PIL import Image

from .models import AppRuntimeSettings, Partner


def logo(color="red", fmt="PNG"):
    output = BytesIO()
    image = Image.new("RGBA" if fmt == "PNG" else "RGB", (640, 224), color)
    image.save(output, format=fmt)
    return SimpleUploadedFile(f"shop.{fmt.lower()}", output.getvalue(), f"image/{fmt.lower()}")


class PartnerLogoTests(TestCase):
    def setUp(self):
        AppRuntimeSettings.objects.get_or_create(pk=1)
        self.shop = Partner.objects.create(name="로고 테스트", is_active=True,
            service_categories=["썬팅"], storefront_photo_data=b"existing", storefront_photo_content_type="image/png")
        self.client.force_login(get_user_model().objects.create_superuser("operator"))
        self.admin_url = reverse("admin:core_partner_change", args=[self.shop.pk])
        self.data = {
            "name": self.shop.name, "is_active": "on", "display_order": "100",
            "service_categories": ["썬팅"], "_save": "저장",
            "offers-TOTAL_FORMS": "0", "offers-INITIAL_FORMS": "0",
            "introduction_images-TOTAL_FORMS": "0", "introduction_images-INITIAL_FORMS": "0",
        }
        self.app = Client()

    def public_logo(self):
        rows = self.app.get("/api/partners/").data
        if isinstance(rows, dict):
            rows = rows["results"]
        row = next(row for row in rows if row["id"] == self.shop.pk)
        self.assertNotIn("logo_data", row)
        self.assertEqual(row["logo_url"], self.app.get(f"/api/partners/{self.shop.pk}/").data["logo_url"])
        return row["logo_url"]

    def save(self, **kwargs):
        previous = self.app.get("/api/app/sync/").data["public_revision"]
        with self.captureOnCommitCallbacks(execute=True):
            result = self.client.post(self.admin_url, {**self.data, **kwargs})
        self.assertEqual(result.status_code, 302, getattr(result.context, "errors", None))
        self.shop.refresh_from_db()
        self.assertEqual(bytes(self.shop.storefront_photo_data), b"existing")
        self.assertEqual(self.shop.service_categories, ["썬팅"])
        self.assertNotEqual(previous, self.app.get("/api/app/sync/").data["public_revision"])

    def test_admin_save_replace_clear_and_app_refresh(self):
        form = self.client.get(self.admin_url)
        for text in ["업체 로고 파일", "partner_logo.js", "기본 아이콘", "로고 미리보기"]:
            self.assertContains(form, text)
        self.assertEqual(self.public_logo(), "")
        self.save(logo_upload=logo((30, 40, 50, 190)))
        first = self.public_logo()
        self.assertIn(f"/api/media/partners/{self.shop.pk}/logo/?v=", first)
        response = self.app.get(first)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        with Image.open(BytesIO(response.content)) as image:
            self.assertEqual(image.size, (256, 90))
            self.assertEqual(image.getpixel((0, 0))[3], 190)
        self.assertContains(self.client.get(self.admin_url), "data:image/png;base64,")
        self.save(hours="월~토")
        self.assertEqual(first, self.public_logo())
        self.save(logo_upload=logo("blue"))
        second = self.public_logo()
        self.assertEqual(urlsplit(first).path, urlsplit(second).path)
        self.assertNotEqual(first, second)
        self.assertNotEqual(response.content, self.app.get(second).content)
        self.save(clear_logo="on")
        self.assertEqual(self.public_logo(), "")
        self.assertIsNone(self.shop.logo_data)
        self.assertEqual(self.app.get(second).status_code, 404)

    def test_invalid_and_conflicting_edits_preserve_existing_logo(self):
        self.save(logo_upload=logo())
        first = self.public_logo()
        for extra, message in [
            ({"logo_upload": SimpleUploadedFile("fake.png", b"\x89PNG\r\n\x1a\nbad")}, "로고를 읽을 수 없습니다"),
            ({"logo_upload": SimpleUploadedFile("huge.jpg", b"x" * (5 * 1024 * 1024 + 1))}, "로고는 5MB 이하"),
            ({"logo_upload": logo("green"), "clear_logo": "on"}, "교체와 삭제 중 하나만"),
        ]:
            self.assertContains(self.client.post(self.admin_url, {**self.data, **extra}), message)
            self.assertEqual(first, self.public_logo())

    def test_admin_only_writes_and_inactive_logos_are_private(self):
        self.assertEqual(self.app.post(self.admin_url, {**self.data, "logo_upload": logo()}).status_code, 302)
        self.assertEqual(self.public_logo(), "")
        for fmt in ("JPEG", "WEBP"):
            self.save(logo_upload=logo("green", fmt))
            url = self.public_logo()
            self.assertEqual(self.app.get(url)["Content-Type"], "image/png")
        self.save(is_active="")
        self.assertEqual(self.app.get(url).status_code, 404)
        self.assertContains(self.client.get(self.admin_url), "data:image/png;base64,")

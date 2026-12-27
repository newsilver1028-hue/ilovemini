from datetime import timedelta
from io import BytesIO

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from .admin import AppContentAdminForm, SeasonBannerAdminForm
from .models import SeasonBanner


def picture(size, color="red", fmt="PNG"):
    stream = BytesIO()
    with Image.new("RGB", size, color) as image:
        image.save(stream, format=fmt)
    return stream.getvalue()


def upload(data):
    return SimpleUploadedFile("launch.png", data, content_type="image/png")


class LaunchArtworkTests(TestCase):
    def setUp(self):
        SeasonBanner.objects.all().delete()
        self.ad = SeasonBanner.objects.create(title="12월 시승", is_active=True)
        self.site = admin.site._registry[SeasonBanner]
        self.form_data = {
            "title": self.ad.title, "is_active": "on",
            "starts_at": "2026-01-01 00:00:00", "duration_seconds": 3, "priority": 100,
        }

    def save(self, **files):
        form = SeasonBannerAdminForm(data=self.form_data, instance=self.ad, files=files)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.ad.refresh_from_db()

    def get_banner(self):
        response = self.client.get(reverse("season_banner"))
        self.assertEqual(response.status_code, 200)
        return response.json()["banner"]

    def test_admin_hints_and_scoped_preview(self):
        self.client.force_login(get_user_model().objects.create_superuser(
            "banner_test", "owner@example.test", None,
        ))
        for url, args in [("admin:core_seasonbanner_add", []), ("admin:core_seasonbanner_change", [self.ad.pk])]:
            page = self.client.get(reverse(url, args=args))
            self.assertContains(page, "1320×2868px")
            self.assertContains(page, "2868×1434px")
            self.assertContains(page, "위 15%")
            self.assertContains(page, "중앙 가로 18%")
            self.assertContains(page, "season_banner.js")
            self.assertContains(page, "season_banner.css")
            self.assertNotContains(page, "1080×1920")
        form = AppContentAdminForm()
        self.assertIn("1200×1200px", form.fields["image_upload"].help_text)
        self.assertNotIn("data-launch-width", form.fields["image_upload"].widget.attrs)

    def test_retired_banners_unavailable_in_both_admin_forms(self):
        self.client.force_login(get_user_model().objects.create_superuser(
            "retired_banner_test", "test@example.test", None,
        ))
        for route in ("admin:core_seasonbanner_add", "admin:core_appcontent_add"):
            page = self.client.get(reverse(route))
            self.assertNotContains(page, "partner-deutsch")
            self.assertNotContains(page, "mini-october")
        self.assertNotIn("asset_key", SeasonBannerAdminForm().fields)
        asset = AppContentAdminForm().fields["asset_key"]
        for retired in ("partner-deutsch", "mini-october"):
            with self.assertRaises(ValidationError):
                asset.clean(retired)
        for allowed in ("", "partner-printtrap", "partner-kumho", "phone-holder",
                        "grille-parts", "shift-knob"):
            self.assertEqual(asset.clean(allowed), allowed)

    def test_both_files_round_trip_with_separate_versioned_urls(self):
        mobile = picture((1320, 2868), fmt="WEBP")
        wide = picture((2868, 1434), fmt="WEBP")
        self.save(image_upload=upload(mobile), wide_image_upload=upload(wide))
        self.assertIn("권장 규격과 일치", self.site.uploaded_image_status(self.ad))
        self.assertIn("권장 규격과 일치", self.site.wide_image_status(self.ad))
        banner = self.get_banner()
        self.assertEqual(banner["duration_seconds"], 3)
        form = SeasonBannerAdminForm(instance=self.ad)
        for key, field, content in [
            ("image_url", "image_upload", mobile), ("wide_image_url", "wide_image_upload", wide),
        ]:
            url = banner[key]
            self.assertIn("?v=", url)
            self.assertTrue(url.endswith(form.fields[field].widget.attrs["data-launch-current"]))
            result = self.client.get(url)
            self.assertEqual(result["Content-Type"], "image/webp")
            self.assertEqual(result.content, content)
        self.save(wide_image_upload=upload(picture((400, 200), "blue")))
        updated = self.get_banner()
        self.assertEqual(updated["image_url"], banner["image_url"])
        self.assertNotEqual(updated["wide_image_url"], banner["wide_image_url"])
        self.form_data["clear_wide_image_upload"] = "on"
        self.save()
        self.assertFalse(self.ad.wide_image_data)
        self.assertTrue(self.ad.image_data)
        self.assertEqual(self.get_banner()["wide_image_url"], "")

    def test_panoramic_only_exposes_a_compatible_phone_url(self):
        image = picture((200, 100))
        self.save(wide_image_upload=upload(image))
        banner = self.get_banner()
        self.assertEqual(banner["image_url"], banner["wide_image_url"])
        self.assertEqual(self.client.get(banner["image_url"]).content, image)

    def test_existing_portrait_reports_dimensions_and_works_without_wide(self):
        self.save(image_upload=upload(picture((1080, 1920))))
        info = self.site.uploaded_image_status(self.ad)
        self.assertIn("1080×1920px", info)
        self.assertIn("1320×2868px", info)
        self.assertEqual(self.get_banner()["wide_image_url"], "")
        self.assertIn("크기를 읽을 수 없습니다", self.site.uploaded_image_status(SeasonBanner(image_data=b"bad")))

    def test_wide_media_obeys_schedule_and_preview_cannot_expose_unpublished_file(self):
        self.save(wide_image_upload=upload(picture((200, 100))))
        url = self.get_banner()["wide_image_url"]
        for change in [{"is_active": False}, {"ends_at": timezone.now() - timedelta(seconds=1)},
                       {"starts_at": timezone.now() + timedelta(days=1)}]:
            self.ad.refresh_from_db()
            self.ad.is_active = True
            self.ad.ends_at = None
            for name, value in change.items():
                setattr(self.ad, name, value)
            self.ad.save()
            self.assertEqual(self.client.get(url).status_code, 404)
            self.assertIsNone(self.get_banner())
            self.assertNotIn("data-launch-current", SeasonBannerAdminForm(
                instance=self.ad).fields["wide_image_upload"].widget.attrs)

    def test_bad_data_size_and_conflicting_clear(self):
        for payload in (b"bad", b"RIFFxxxxWEBP", b"x" * (5 * 1024 * 1024 + 1)):
            form = SeasonBannerAdminForm(
                data=self.form_data, instance=self.ad, files={"wide_image_upload": upload(payload)})
            self.assertIn("wide_image_upload", form.errors)
        self.form_data["clear_wide_image_upload"] = "on"
        form = SeasonBannerAdminForm(
            data=self.form_data, instance=self.ad,
            files={"wide_image_upload": upload(picture((200, 100)))})
        self.assertIn("clear_wide_image_upload", form.errors)

from io import BytesIO

from django.contrib.auth import get_user_model
from django.template.loader import render_to_string
from django.test import TestCase
from django.urls import reverse
from PIL import Image

from .auth_views import partner_naver_handoff
from .cafe_question import cafe_callback
from .models import Partner, PartnerStaff


class BrandIconTests(TestCase):
    def assert_icons(self, html):
        head = html.split("</head>", 1)[0]
        self.assertEqual(head.count('rel="icon"'), 1)
        self.assertEqual(head.count('rel="apple-touch-icon"'), 1)
        self.assertNotIn('rel="shortcut icon"', head)
        self.assertIn(render_to_string("brand_icons.html").strip(), head)

    def test_public_images_are_served_without_login(self):
        for name, size in [("favicon-96x96.png", 96), ("apple-touch-icon.png", 180), ("favicon.ico", 48)]:
            with self.subTest(name=name):
                response = self.client.get("/" + name, secure=True)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response["Content-Type"].startswith("image/"))
                with Image.open(BytesIO(b"".join(response.streaming_content))) as icon:
                    self.assertEqual(icon.size, (size, size))
                    if name.endswith(".ico"):
                        self.assertEqual(icon.ico.sizes(), {(16, 16), (32, 32), (48, 48)})

    def test_login_policy_and_html_api_pages(self):
        for route in ["admin:login", "partner_admin:login", "privacy_policy", "terms_of_service", "health"]:
            with self.subTest(route=route):
                response = self.client.get(reverse(route), secure=True, HTTP_ACCEPT="text/html")
                self.assertEqual(response.status_code, 200)
                self.assert_icons(response.content.decode())
        self.assertTrue(self.client.get(reverse("health"), secure=True).headers["Content-Type"].startswith("application/json"))

    def test_authenticated_pages_include_icons_once(self):
        users = get_user_model().objects
        self.client.force_login(users.create_superuser("icon-admin"))
        for route in ["admin:index", "admin:core_partner_changelist", "admin:core_partner_add"]:
            with self.subTest(route=route):
                self.assert_icons(self.client.get(reverse(route), secure=True).content.decode())
        manager = users.create_user("icon-staff")
        PartnerStaff.objects.create(
            user=manager, partner=Partner.objects.create(name="아이콘 테스트", is_active=True),
            can_manage_bookings=True, can_verify_records=True, is_active=True,
        )
        self.client.force_login(manager)
        for route in ["partner_admin:index", "partner_admin:core_partnerbooking_changelist",
                      "partner_admin:core_serviceestimate_add"]:
            with self.subTest(route=route):
                response = self.client.get(reverse(route), secure=True)
                self.assertEqual(response.status_code, 200)
                self.assert_icons(response.content.decode())

    def test_standalone_documents_and_sign_in_handoffs(self):
        for name in ["core/partner_quote_print.html", "core/oil_pay.html"]:
            with self.subTest(name=name):
                self.assert_icons(render_to_string(name, {"public_share": True}))
        for response in [partner_naver_handoff("test-ticket"), cafe_callback("test-state", "")]:
            self.assert_icons(response.content.decode())
            self.assertEqual(response["Referrer-Policy"], "no-referrer")
            self.assertIn("no-store", response["Cache-Control"])

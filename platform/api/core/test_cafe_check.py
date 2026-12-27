from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from .models import AppleIdentity, CafeNicknameCheck, NaverIdentity, NaverOAuthAttempt
from .naver_auth import digest, user_for_profile


User = get_user_model()
OVERVIEW = "/api/me/overview/"


class CafeAliasTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.operator = User.objects.create_superuser("cafe-staff", "staff@example.org", "not-for-login")
        cls.member = user_for_profile({"id": "member", "nickname": "네이버 별명", "name": "실명"})
        cls.apple = User.objects.create_user("apple_member", email="private@example.org")
        AppleIdentity.objects.create(user=cls.apple, subject="apple-member")
        cls.url = reverse("admin:auth_user_cafe_nickname", args=[cls.member.pk])
        cls.list_url = reverse("admin:auth_user_changelist")

    def setUp(self):
        self.client.force_login(self.operator)
        self.app = APIClient()
        self.app.force_authenticate(self.member)

    def patch(self, nickname, **extra):
        return self.app.patch(OVERVIEW, {"cafe_nickname": nickname, **extra}, format="json")

    def verify(self, nickname, **extra):
        return self.client.post(self.url, {"nickname": nickname, "compared": "yes",
            "action": "verify", "revision": "", **extra}, follow=True)

    def complete(self, number, nickname):
        ticket = f"cafe test ticket for login {number}"
        NaverOAuthAttempt.objects.create(
            state_digest=digest(str(number)), provider_subject="member",
            ticket_digest=digest(ticket), nickname=nickname, consumed_at=timezone.now(),
            expires_at=timezone.now() + timedelta(minutes=2),
        )
        return APIClient().post("/api/auth/naver/complete/", {
            "ticket": ticket, "terms_accepted": True, "privacy_accepted": True,
        }, format="json").json()

    def test_prompt_once_without_registering_or_suggesting_an_account_alias_then_keep_verified_alias(self):
        data = self.complete(1, "미니날개")
        self.assertIs(data["cafe_nickname_prompt"], True)
        self.assertNotIn("미니날개", str(data))
        overview = self.app.get(OVERVIEW).json()
        self.assertEqual(overview["cafe_nickname"], "")
        self.assertEqual(overview["cafe_nickname_status"], "empty")
        self.assertNotIn("naver_nickname_suggestion", overview)
        self.assertNotIn("cafe_nickname_prompt", self.complete(2, "미니날개"))
        self.assertEqual(self.patch("희망", cafe_nickname_status="verified").json()["cafe_nickname_status"], "pending")
        self.verify("희망")
        self.assertNotIn("cafe_nickname_prompt", self.complete(3, "새 네이버 별명"))
        data = self.app.get(OVERVIEW).json()
        self.assertEqual(data["cafe_nickname"], "희망")
        self.assertNotIn("naver_nickname_suggestion", data)
        self.assertEqual(data["cafe_nickname_status"], "verified")
        self.assertEqual(NaverIdentity.objects.get(user=self.member).nickname, "새 네이버 별명")

    def test_never_use_name_email_or_an_invalid_naver_name_as_suggestion(self):
        for value in ["", "가" * 41, "\u202e가짜"]:
            NaverIdentity.objects.filter(user=self.member).update(nickname=value)
            self.assertNotIn("naver_nickname_suggestion", self.app.get(OVERVIEW).json())
        self.app.force_authenticate(self.apple)
        self.assertNotIn("naver_nickname_suggestion", self.app.get(OVERVIEW).json())
        for name in ["가\n나", "aa\u200baa", "\u202e가짜", ["foo"], None]:
            self.assertEqual(self.patch(name).status_code, 400)
        self.app.force_authenticate(None)
        self.assertIn(self.patch("가짜").status_code, (401, 403))

    def test_existing_members_can_match_their_cafe_alias_without_affecting_login_or_grade(self):
        user = self.member
        before = self.app.get(OVERVIEW).json()
        self.assertEqual(self.patch("카페 닉네임").status_code, 200)
        self.assertEqual(self.patch("새별명", previous_cafe_nickname="카페 닉네임").status_code, 200)
        after = self.app.get(OVERVIEW).json()
        self.assertEqual(after["nickname"], "새별명")
        self.assertEqual(after["cafe_nickname"], "새별명")
        self.assertEqual(after["cafe_nickname_status"], "pending")
        self.assertEqual(after["grade"], before["grade"])
        self.assertEqual(NaverIdentity.objects.get(user=user).nickname, "네이버 별명")

    def test_staff_check_requires_comparison_and_applies_only_to_exact_current_value(self):
        self.patch("겨울")
        self.assertContains(self.client.get(self.url), "아이러브미니 카페 열기")
        self.verify("겨울", compared="")
        self.verify("카페에 없음")
        self.assertFalse(CafeNicknameCheck.objects.exists())
        self.verify("겨울")
        self.assertEqual(CafeNicknameCheck.objects.get().verified_by, self.operator)
        self.assertEqual(self.patch(" 겨울 ").json()["cafe_nickname_status"], "verified")
        self.assertEqual(self.patch("봄", previous_cafe_nickname="").status_code, 409)
        self.assertEqual(self.patch("봄", previous_cafe_nickname="겨울").json()["cafe_nickname_status"], "pending")
        self.verify("겨울")
        self.assertFalse(CafeNicknameCheck.objects.exists())
        self.assertEqual(self.patch("겨울").json()["cafe_nickname_status"], "pending")

    def test_revoke_and_prevent_stale_revoke(self):
        self.patch("기차")
        self.verify("기차")
        action = dict(action="revoke", nickname="기차", revision=str(CafeNicknameCheck.objects.get().pk))
        self.client.post(self.url, action)
        self.assertEqual(self.app.get(OVERVIEW).json()["cafe_nickname_status"], "pending")
        self.verify("기차")
        self.client.post(self.url, action)
        self.assertEqual(self.app.get(OVERVIEW).json()["cafe_nickname_status"], "verified")

    def test_no_duplicate_verification_across_providers(self):
        self.patch("MiNi")
        self.app.force_authenticate(self.apple)
        self.patch("ＭＩＮＩ")
        self.verify("MiNi")
        apple_url = reverse("admin:auth_user_cafe_nickname", args=[self.apple.pk])
        response = self.client.post(apple_url, dict(nickname="ＭＩＮＩ", action="verify", compared="yes", revision=""), follow=True)
        self.assertContains(response, "다른 회원에게 확인된")
        self.assertEqual(CafeNicknameCheck.objects.count(), 1)
        self.assertEqual(self.patch("mini").status_code, 409)

    def test_list_filter_and_csv_for_both_providers(self):
        self.patch("=1+2")
        self.app.force_authenticate(self.apple)
        self.patch("은색차")
        self.verify("=1+2")
        for state, expected in [("verified", self.member), ("pending", self.apple), ("empty", self.operator)]:
            response = self.client.get(self.list_url, {"cafe_status": state})
            self.assertEqual(list(response.context["cl"].result_list), [expected])
        response = self.client.get(self.list_url, {"q": "은색차"})
        self.assertContains(response, "카페 닉네임")
        self.assertEqual(list(response.context["cl"].result_list), [self.apple])
        response = self.client.post(self.list_url, {"action": "export_members_csv", "_selected_action": [self.member.pk]})
        csv = response.content.decode("utf-8-sig")
        self.assertIn("카페 닉네임,카페 확인 상태", csv)
        self.assertIn("'=1+2,관리자 확인", csv)

    def test_viewer_cannot_check_and_alias_is_html_escaped(self):
        self.patch("<img src=x>")
        viewer = User.objects.create_user("viewer", is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename="view_user"))
        page = self.client.get(self.url)
        self.assertContains(page, "&lt;img src=x&gt;")
        self.assertNotContains(page, "<img src=x>")
        self.assertContains(page, "관리자 확인 저장")
        self.client.force_login(viewer)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.verify("<img src=x>").status_code, 403)
        self.assertFalse(CafeNicknameCheck.objects.exists())

    def test_deleted_account_releases_check(self):
        self.patch("출발")
        self.verify("출발")
        self.assertTrue(CafeNicknameCheck.objects.exists())
        self.assertEqual(self.app.delete("/api/me/account/").status_code, 204)
        self.assertFalse(CafeNicknameCheck.objects.exists())

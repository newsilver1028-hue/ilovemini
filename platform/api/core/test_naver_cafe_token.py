import json
import urllib.error
import urllib.parse
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from .cafe_question import URL
from .doctor_notes import ticket
from .models import NaverIdentity
from .naver_auth import open_grant, save_identity_grant

TOKEN_URL = "https://nid.naver.com/oauth2.0/token"
SETTINGS = dict(
    NAVER_CLIENT_ID="cafe-client",
    NAVER_CLIENT_SECRET="cafe-secret",
    NAVER_REDIRECT_URI="https://api.example.test/api/auth/naver/callback/",
    ALLOWED_HOSTS=["testserver"],
    MOBILE_AUTH_REDIRECT_URI="ilovemini://auth",
)


class TokenBody:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode()

    def read(self):
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def cafe_response(status, payload):
    from unittest.mock import Mock
    response = Mock()
    response.status_code = status
    response.json.return_value = payload
    return response


def posted(article=32):
    return cafe_response(200, {"message": {"status": "200", "result": {"articleId": article}}})


def rejected():
    return cafe_response(401, {"message": {"error": {"code": "024", "message": "Authentication failed"}}})


@override_settings(**SETTINGS)
class NaverCafeTokenTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = get_user_model().objects.create_user(username="cafe-token")
        self.identity = NaverIdentity.objects.create(user=self.user, subject="cafe-subject")
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        self.note = ticket(self.user, None, "와이퍼", {"kind": "guide", "answer": "test"})["note_token"]
        self.cafe = patch("core.cafe_question.requests.post")
        self.http = self.cafe.start()
        self.addCleanup(self.cafe.stop)
        self.http.side_effect = AssertionError("cafe write was not expected")
        self.token_calls = []

    def publish(self, **extra):
        payload = dict(action="publish", ticket=self.note, title="와이퍼 질문", body="소음 확인 부탁드립니다.", confirm=True)
        payload.update(extra)
        return self.api.post("/api/v2/mini-assistant/cafe/", payload, format="multipart")

    def store(self, access, refresh, *, expired=False):
        when = timezone.now() + (timedelta(minutes=-5) if expired else timedelta(hours=1))
        save_identity_grant(self.identity, {
            "access_token": access,
            "refresh_token": refresh,
            "expires_at": when.isoformat(),
        })
        self.identity.refresh_from_db()

    def fake_token(self, payload):
        def urlopen(request, timeout=8):
            url = request.full_url
            if "/v1/cafe/" in url or "cafe.naver.com" in url:
                raise AssertionError(url)
            self.assertEqual(url, TOKEN_URL)
            self.assertEqual(request.get_method(), "POST")
            body = urllib.parse.parse_qs(request.data.decode())
            self.token_calls.append(body)
            self.assertEqual(body["client_id"], ["cafe-client"])
            self.assertEqual(body["client_secret"], ["cafe-secret"])
            if isinstance(payload, Exception):
                raise payload
            return TokenBody(payload)
        return urlopen

    def assert_bearer(self, response_call, token):
        self.assertEqual(response_call.args[0], URL)
        self.assertEqual(response_call.kwargs["headers"]["Authorization"], "Bearer " + token)
        self.assertFalse(response_call.kwargs["allow_redirects"])

    def test_login_deep_link_stores_naver_token_used_for_cafe_write(self):
        client = APIClient()
        start = client.post("/api/auth/naver/start/")
        state = parse_qs(urlparse(start.data["authorization_url"]).query)["state"][0]

        def urlopen(request, timeout=8):
            url = request.full_url
            if "/v1/cafe/" in url or "cafe.naver.com" in url:
                raise AssertionError(url)
            if url == TOKEN_URL:
                body = urllib.parse.parse_qs(request.data.decode())
                self.assertEqual(body["grant_type"], ["authorization_code"])
                self.assertEqual(body["client_id"], ["cafe-client"])
                self.assertEqual(body["state"], [state])
                return TokenBody({
                    "access_token": "login-access-token",
                    "refresh_token": "login-refresh-token",
                    "token_type": "bearer",
                    "expires_in": "3600",
                })
            self.assertEqual(url, "https://openapi.naver.com/v1/nid/me")
            self.assertEqual(request.get_header("Authorization"), "Bearer login-access-token")
            return TokenBody({"resultcode": "00", "response": {"id": "deep-link-user", "nickname": "미니"}})

        with patch("core.naver_auth.urllib.request.urlopen", side_effect=urlopen):
            callback = client.get("/api/auth/naver/callback/", {"state": state, "code": "oauth-code"})
        self.assertEqual(callback.status_code, 302)
        location = urlparse(callback["Location"])
        self.assertEqual(location.scheme, "ilovemini")
        self.assertEqual(location.netloc, "auth")
        ticket_value = parse_qs(location.query)["ticket"][0]
        completed = client.post("/api/auth/naver/complete/", {
            "ticket": ticket_value, "terms_accepted": True, "privacy_accepted": True,
        }, format="json")
        self.assertEqual(completed.status_code, 200)
        self.assertNotEqual(completed.data["access"], "login-access-token")
        identity = NaverIdentity.objects.get(subject="deep-link-user")
        self.assertNotIn("login-access-token", identity.oauth_grant)
        self.assertNotIn("login-refresh-token", identity.oauth_grant)
        saved = open_grant(identity.oauth_grant)
        self.assertEqual(saved["access_token"], "login-access-token")
        self.assertEqual(saved["refresh_token"], "login-refresh-token")
        self.api.force_authenticate(identity.user)
        self.note = ticket(identity.user, None, "와이퍼", {"kind": "guide", "answer": "test"})["note_token"]
        self.http.side_effect = None
        self.http.return_value = posted(44)
        result = self.publish()
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.json()["article"], "44")
        self.assert_bearer(self.http.call_args, "login-access-token")
        self.http.assert_called_once()

    def test_expired_access_token_is_refreshed_before_cafe_write(self):
        self.store("expired-access-token", "refresh-token-value", expired=True)
        self.http.side_effect = None
        self.http.return_value = posted(45)
        with patch("core.naver_auth.urllib.request.urlopen", side_effect=self.fake_token({
            "access_token": "refreshed-access-token", "token_type": "bearer", "expires_in": 3600,
        })):
            result = self.publish()
        self.assertEqual(result.json()["status"], "posted", result.json())
        self.assertEqual(result.json()["article"], "45")
        self.assertEqual(self.token_calls[0]["grant_type"], ["refresh_token"])
        self.assertEqual(self.token_calls[0]["refresh_token"], ["refresh-token-value"])
        self.assert_bearer(self.http.call_args, "refreshed-access-token")
        self.http.assert_called_once()
        saved = open_grant(NaverIdentity.objects.get(pk=self.identity.pk).oauth_grant)
        self.assertEqual(saved["access_token"], "refreshed-access-token")
        self.assertEqual(saved["refresh_token"], "refresh-token-value")
        self.assertNotIn("expired-access-token", self.http.call_args.kwargs["headers"]["Authorization"])

    def test_024_refreshes_once_and_posts_with_the_new_token(self):
        self.store("stale-access-token", "refresh-token-value")
        self.http.side_effect = [rejected(), posted(46)]
        with patch("core.naver_auth.urllib.request.urlopen", side_effect=self.fake_token({
            "access_token": "renewed-access-token", "expires_in": "3600",
        })):
            result = self.publish()
        self.assertEqual(result.json()["article"], "46", result.json())
        self.assertEqual(self.http.call_count, 2)
        self.assert_bearer(self.http.call_args_list[0], "stale-access-token")
        self.assert_bearer(self.http.call_args_list[1], "renewed-access-token")
        self.assertEqual(len(self.token_calls), 1)
        self.assertEqual(self.token_calls[0]["grant_type"], ["refresh_token"])

    def test_refresh_rejection_asks_to_reconnect_and_does_not_write(self):
        self.store("expired-access-token", "refresh-token-value", expired=True)
        with patch("core.naver_auth.urllib.request.urlopen", side_effect=self.fake_token({
            "error": "invalid_grant", "error_description": "invalid refresh token",
        })):
            result = self.publish()
        self.assertEqual(result.json()["status"], "failed")
        self.assertIn("다시 연결해 주세요.", result.json()["detail"])
        self.assertIn("(401/024)", result.json()["detail"])
        self.http.assert_not_called()

    def test_024_after_a_successful_refresh_does_not_ask_to_reconnect(self):
        self.store("stale-access-token", "refresh-token-value")
        self.http.side_effect = [rejected(), rejected()]
        with patch("core.naver_auth.urllib.request.urlopen", side_effect=self.fake_token({
            "access_token": "renewed-access-token", "expires_in": "3600",
        })):
            result = self.publish()
        self.assertEqual(result.json()["status"], "failed")
        self.assertNotIn("다시 연결", result.json()["detail"])
        self.assertIn("카페 글쓰기 API", result.json()["detail"])
        self.assertIn("(401/024)", result.json()["detail"])
        self.assertEqual(self.http.call_count, 2)

    def test_token_endpoint_outage_does_not_ask_to_reconnect(self):
        self.store("stale-access-token", "refresh-token-value")
        self.http.side_effect = [rejected()]
        with patch("core.naver_auth.urllib.request.urlopen", side_effect=self.fake_token(
            urllib.error.URLError("timed out"),
        )):
            result = self.publish()
        self.assertEqual(result.json()["status"], "failed")
        self.assertNotIn("다시 연결", result.json()["detail"])
        self.assertIn("네이버 인증 서버에 연결하지 못했습니다.", result.json()["detail"])
        self.http.assert_called_once()

    def test_reconnect_after_024_asks_naver_for_consent_again(self):
        self.store("expired-access-token", "refresh-token-value", expired=True)
        with patch("core.naver_auth.urllib.request.urlopen", side_effect=self.fake_token({"error": "invalid_grant"})):
            failed = self.publish()
        self.assertIn("401/024", failed.json()["detail"])
        first = self.api.post("/api/v2/mini-assistant/cafe/", {"action": "start", "ticket": self.note}, format="multipart")
        self.assertEqual(first.status_code, 200, first.data)
        query = parse_qs(urlparse(first.json()["url"]).query)
        self.assertEqual(query["client_id"], ["cafe-client"])
        self.assertEqual(query["auth_type"], ["reprompt"])
        self.http.assert_not_called()

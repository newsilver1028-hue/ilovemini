"""Provider fallback with mocked HTTP. No live provider calls."""

import json
from unittest.mock import patch
from uuid import uuid4

import httpx
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from openai import OpenAI
from rest_framework.test import APIClient

from .ai_providers import (
    Provider,
    client_for,
    complete,
    consent_notice,
    normalize_text,
    request_timeout,
)
from .assistant import UNAVAILABLE
from .assistant_budget import CYCLE_CAP, cycle_start, reservation, reserve, settle, token_cost
from .models import AssistantCall, AssistantMonth

URL = "/api/v2/mini-assistant/turn/"
QUESTION = "UNIQUE-QUESTION-7741"
KEYS = {
    "GEMINI_API_KEY": "gemini-secret-KEY-991",
    "OPENROUTER_API_KEY": "openrouter-secret-KEY-992",
    "GROQ_API_KEY": "groq-secret-KEY-993",
    "OPENAI_API_KEY": "openai-secret-KEY-994",
    "MINI_ASSISTANT_OPENAI_KEY": "",
    "AI_PROVIDER_ORDER": "gemini,openrouter,groq,openai",
    "AI_PROVIDER_TIMEOUT_SECONDS": "10",
    "GEMINI_MODEL": "",
    "GEMINI_BASE_URL": "",
    "OPENAI_BASE_URL": "",
    "OPENAI_MODEL": "",
    "OPENAI_INPUT_USD_PER_MILLION": "",
    "OPENAI_OUTPUT_USD_PER_MILLION": "",
}
PLAIN = "차량별로 달라요."
FENCED = '```json\n{"answer": "차량별로 달라요."}\n```'


def chat_body(text, prompt_tokens=1500, completion_tokens=300, finish_reason="stop"):
    return {
        "id": "cmpl",
        "object": "chat.completion",
        "created": 1,
        "model": "m",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": finish_reason,
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


def responses_body(text, input_tokens=1500, output_tokens=300, status="completed"):
    return {
        "id": "resp_test",
        "object": "response",
        "created_at": 1,
        "model": "gpt-4o-mini",
        "status": status,
        "error": None,
        "incomplete_details": (
            {"reason": "max_output_tokens"} if status == "incomplete" else None
        ),
        "output": [
            {
                "type": "message",
                "id": "msg_test",
                "role": "assistant",
                "status": status,
                "content": [{"type": "output_text", "annotations": [], "text": text}],
            }
        ],
        "usage": {
            "input_tokens": input_tokens,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": output_tokens,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": input_tokens + output_tokens,
        },
    }


def messages():
    return [
        {"role": "system", "content": "안내"},
        {"role": "user", "content": QUESTION},
    ]


class RouterTests(SimpleTestCase):
    def setUp(self):
        self.calls = []
        self.timeouts = []
        env = patch.dict("os.environ", KEYS)
        env.start()
        self.addCleanup(env.stop)

    def route(self, handler, **env):
        def factory(provider, timeout):
            self.timeouts.append((provider.name, timeout))
            self.calls.append(provider.name)
            return OpenAI(
                api_key=provider.api_key,
                base_url=provider.base_url,
                timeout=timeout,
                max_retries=0,
                http_client=httpx.Client(transport=httpx.MockTransport(handler)),
            )

        with patch.dict("os.environ", env), patch(
            "core.ai_providers.client_for", side_effect=factory
        ):
            return complete(messages(), max_tokens=500)

    def assert_clean(self, captured):
        text = "\n".join(captured.output)
        self.assertNotIn(QUESTION, text)
        for secret in KEYS.values():
            if secret and "secret" in secret:
                self.assertNotIn(secret, text)
        return text

    def test_timeout_is_bounded_and_retries_are_off(self):
        self.assertEqual(request_timeout(), 10)
        with patch.dict("os.environ", {"AI_PROVIDER_TIMEOUT_SECONDS": "4"}):
            self.assertEqual(request_timeout(), 4)
        with patch.dict("os.environ", {"AI_PROVIDER_TIMEOUT_SECONDS": "nope"}):
            self.assertEqual(request_timeout(), 10)
        provider = Provider(
            "openai", "sk-test", "https://api.openai.com/v1", "gpt-4o-mini", True, 4
        )
        self.assertNotIn("sk-test", repr(provider))
        client = client_for(provider, 10)
        self.addCleanup(client.close)
        self.assertEqual(client.max_retries, 0)

    def test_normalize_plain_and_fenced_json_match(self):
        self.assertEqual(normalize_text(PLAIN), PLAIN)
        self.assertEqual(normalize_text(FENCED), PLAIN)
        self.assertEqual(normalize_text("```\n차량별로 달라요.\n```"), PLAIN)

    def test_notice_discloses_only_routable_processors(self):
        with patch.dict("os.environ", OPENROUTER_API_KEY="", GROQ_API_KEY=""):
            notice = consent_notice()
            for key in ("answer", "consent_details"):
                self.assertIn("Google(Gemini)", notice[key])
                self.assertIn("OpenAI", notice[key])
                self.assertNotIn("OpenRouter", notice[key])
                self.assertNotIn("Groq", notice[key])
            self.assertNotIn("secret-KEY", str(notice))
            self.assertNotIn("https://", str(notice))
            self.assertRegex(notice["consent_version"], r"^[0-9a-f]{64}$")
            for change in (
                {"AI_PROVIDER_ORDER": "openai,gemini"},
                {"GEMINI_MODEL": "updated-model"},
                {"GEMINI_BASE_URL": "https://other.example.test"},
            ):
                with self.subTest(change=change), patch.dict("os.environ", change):
                    self.assertNotEqual(consent_notice()["consent_version"], notice["consent_version"])
            with patch.dict("os.environ", GEMINI_API_KEY="rotated"):
                self.assertEqual(consent_notice(), notice)
            with patch.dict("os.environ", OPENAI_MODEL="unpriced"):
                self.assertNotIn("OpenAI", str(consent_notice()))
                with patch.dict("os.environ", GEMINI_API_KEY=""):
                    empty = consent_notice()
                    self.assertNotIn("()", empty["answer"])
                    self.assertNotIn("Google", str(empty))

    def test_rate_limit_then_next_provider_answers(self):
        def handler(request):
            self.assertNotIn(QUESTION, str(request.url))
            self.assertTrue(str(request.url).endswith("/chat/completions"))
            if "generativelanguage" in request.url.host:
                return httpx.Response(429, json={"error": {"message": QUESTION}})
            if "openrouter" in request.url.host:
                body = json.loads(request.content)
                self.assertNotIn("store", body)
                return httpx.Response(200, json=chat_body(PLAIN))
            return httpx.Response(500, json={"error": {"message": "later"}})

        with self.assertLogs("core.ai_providers", level="INFO") as captured:
            done = self.route(handler)
        self.assertEqual(done.text, PLAIN)
        self.assertEqual(done.provider, "openrouter")
        self.assertEqual(done.usage, {"input_tokens": 1500, "output_tokens": 300})
        self.assertEqual(self.calls, ["gemini", "openrouter"])
        text = self.assert_clean(captured)
        self.assertIn("provider=openrouter", text)
        self.assertIn("gemini:http_429", text)

    def test_server_error_then_next_provider(self):
        def handler(request):
            if "generativelanguage" in request.url.host:
                return httpx.Response(503, json={"error": {"message": "down"}})
            return httpx.Response(200, json=chat_body(PLAIN))

        done = self.route(handler)
        self.assertEqual(done.provider, "openrouter")
        self.assertEqual(done.text, PLAIN)
        self.assertEqual(self.calls, ["gemini", "openrouter"])

    def test_timeout_then_next_provider(self):
        def handler(request):
            if "generativelanguage" in request.url.host:
                raise httpx.ReadTimeout("slow", request=request)
            return httpx.Response(200, json=chat_body(FENCED))

        with self.assertLogs("core.ai_providers", level="INFO") as captured:
            done = self.route(handler)
        self.assertEqual(done.text, PLAIN)
        self.assertEqual(done.provider, "openrouter")
        self.assertEqual(self.calls, ["gemini", "openrouter"])
        text = self.assert_clean(captured)
        self.assertIn("gemini:timeout", text)
        self.assertEqual(self.timeouts[0][1], 10)

    def test_missing_key_is_skipped_without_a_request(self):
        def handler(request):
            self.assertNotIn("generativelanguage", request.url.host)
            self.assertNotIn("groq", request.url.host)
            return httpx.Response(200, json=chat_body(PLAIN))

        with self.assertLogs("core.ai_providers", level="INFO") as captured:
            done = self.route(
                handler,
                GEMINI_API_KEY="",
                GROQ_API_KEY="",
            )
        self.assertEqual(done.provider, "openrouter")
        self.assertEqual(self.calls, ["openrouter"])
        text = self.assert_clean(captured)
        self.assertIn("gemini:no_key", text)
        self.assertNotIn("reason=no_key", text)

    def test_bad_request_stops_without_trying_later_providers(self):
        def handler(request):
            return httpx.Response(
                400,
                json={"error": {"message": QUESTION + " " + KEYS["GEMINI_API_KEY"]}},
            )

        with self.assertLogs("core.ai_providers", level="INFO") as captured:
            done = self.route(handler)
        self.assertEqual(done.text, "")
        self.assertFalse(done.paid_attempted)
        self.assertEqual(self.calls, ["gemini"])
        text = self.assert_clean(captured)
        self.assertIn("reason=http_400", text)
        self.assertIn("provider=gemini", text)

    def test_auth_error_is_logged_and_skipped(self):
        def handler(request):
            if "generativelanguage" in request.url.host:
                return httpx.Response(401, json={"error": {"message": KEYS["GEMINI_API_KEY"]}})
            return httpx.Response(200, json=chat_body(PLAIN))

        with self.assertLogs("core.ai_providers", level="INFO") as captured:
            done = self.route(handler)
        self.assertEqual(done.provider, "openrouter")
        text = self.assert_clean(captured)
        self.assertIn("provider=gemini", text)
        self.assertIn("reason=http_401", text)

    def test_all_providers_fail(self):
        def handler(request):
            return httpx.Response(502, json={"error": {"message": QUESTION}})

        with self.assertLogs("core.ai_providers", level="INFO") as captured:
            done = self.route(handler)
        self.assertEqual(done.text, "")
        self.assertTrue(done.paid_attempted)
        self.assertEqual(self.calls, ["gemini", "openrouter", "groq", "openai"])
        text = self.assert_clean(captured)
        self.assertIn("ai chat failed", text)
        self.assertIn("openai:http_502", text)

    def test_fenced_and_plain_answers_normalize_identically(self):
        def plain(request):
            return httpx.Response(200, json=chat_body(PLAIN))

        def fenced(request):
            return httpx.Response(200, json=chat_body(FENCED))

        self.assertEqual(self.route(plain).text, self.route(fenced).text)

    def test_openai_only_matches_single_provider_and_sets_store_false(self):
        def handler(request):
            self.assertEqual(request.url.host, "api.openai.com")
            self.assertEqual(request.url.path, "/v1/responses")
            self.assertNotIn(QUESTION, str(request.url))
            body = json.loads(request.content)
            self.assertEqual(body["model"], "gpt-4o-mini")
            self.assertEqual(body["input"], messages())
            self.assertEqual(body["max_output_tokens"], 500)
            self.assertNotIn("messages", body)
            self.assertNotIn("max_tokens", body)
            self.assertIs(body["store"], False)
            self.assertNotIn(KEYS["OPENAI_API_KEY"], str(request.url))
            return httpx.Response(200, json=responses_body(PLAIN))

        done = self.route(
            handler,
            GEMINI_API_KEY="",
            OPENROUTER_API_KEY="",
            GROQ_API_KEY="",
            OPENAI_API_KEY="openai-secret-KEY-994",
            MINI_ASSISTANT_OPENAI_KEY="",
        )
        self.assertEqual(done.provider, "openai")
        self.assertEqual(done.text, PLAIN)
        self.assertEqual(done.usage, {"input_tokens": 1500, "output_tokens": 300})
        self.assertEqual(self.calls, ["openai"])

    def test_custom_openai_base_keeps_chat_completions(self):
        def handler(request):
            self.assertEqual(
                str(request.url), "https://compat.example.test/v1/chat/completions"
            )
            body = json.loads(request.content)
            self.assertEqual(body["messages"], messages())
            self.assertEqual(body["max_tokens"], 500)
            self.assertIs(body["store"], False)
            return httpx.Response(200, json=chat_body(PLAIN))

        done = self.route(
            handler,
            AI_PROVIDER_ORDER="openai",
            OPENAI_BASE_URL="https://compat.example.test/v1/",
        )
        self.assertEqual(done.text, PLAIN)
        self.assertEqual(done.paid_usage, {"input_tokens": 1500, "output_tokens": 300})
        self.assertEqual(self.calls, ["openai"])

    def test_legacy_openai_key_still_selects_openai(self):
        def handler(request):
            self.assertEqual(request.url.host, "api.openai.com")
            return httpx.Response(200, json=responses_body(PLAIN))

        done = self.route(
            handler,
            GEMINI_API_KEY="",
            OPENROUTER_API_KEY="",
            GROQ_API_KEY="",
            OPENAI_API_KEY="",
            MINI_ASSISTANT_OPENAI_KEY="legacy-secret-KEY-995",
        )
        self.assertEqual(done.provider, "openai")
        self.assertEqual(self.calls, ["openai"])

    def test_order_and_model_are_configurable(self):
        def handler(request):
            body = json.loads(request.content)
            self.assertEqual(request.url.host, "api.groq.com")
            self.assertEqual(body["model"], "custom-groq-model")
            return httpx.Response(200, json=chat_body(PLAIN))

        done = self.route(
            handler,
            AI_PROVIDER_ORDER="groq,gemini",
            GROQ_MODEL="custom-groq-model",
            AI_PROVIDER_TIMEOUT_SECONDS="6",
        )
        self.assertEqual(done.provider, "groq")
        self.assertEqual(self.calls, ["groq"])
        self.assertEqual(self.timeouts[0], ("groq", 6))

    def test_truncated_answer_is_rejected_for_the_next_provider(self):
        def handler(request):
            if "generativelanguage" in request.url.host:
                return httpx.Response(
                    200, json=chat_body("잘린 문장", finish_reason="length")
                )
            return httpx.Response(200, json=chat_body(PLAIN))

        with self.assertLogs("core.ai_providers", level="INFO") as captured:
            done = self.route(handler)
        self.assertEqual(done.text, PLAIN)
        self.assertEqual(done.provider, "openrouter")
        self.assertEqual(self.calls, ["gemini", "openrouter"])
        self.assertIn("reason=length", "\n".join(captured.output))
        self.assertNotIn("잘린", "\n".join(captured.output))

    def test_content_filter_finish_also_moves_on(self):
        seen = []

        def handler(request):
            seen.append(request.url.host)
            if len(seen) == 1:
                return httpx.Response(
                    200, json=chat_body("거절", finish_reason="content_filter")
                )
            return httpx.Response(200, json=chat_body(PLAIN))

        done = self.route(handler)
        self.assertEqual(done.text, PLAIN)
        self.assertEqual(len(seen), 2)

    def test_unknown_model_without_rates_is_not_billed_as_mini(self):
        def handler(request):
            self.assertNotEqual(request.url.host, "api.openai.com")
            return httpx.Response(200, json=chat_body(PLAIN))

        with self.assertLogs("core.ai_providers", level="ERROR") as captured:
            done = self.route(
                handler,
                AI_PROVIDER_ORDER="openai,gemini",
                OPENAI_MODEL="gpt-4.1",
                OPENAI_INPUT_USD_PER_MILLION="",
                OPENAI_OUTPUT_USD_PER_MILLION="",
            )
        self.assertEqual(done.provider, "gemini")
        self.assertFalse(done.paid_attempted)
        self.assertEqual(self.calls, ["gemini"])
        self.assertIn("reason=no_price", "\n".join(captured.output))
        with patch.dict(
            "os.environ",
            {
                "OPENAI_MODEL": "gpt-4.1",
                "OPENAI_INPUT_USD_PER_MILLION": "",
                "OPENAI_OUTPUT_USD_PER_MILLION": "",
            },
        ):
            self.assertIsNone(token_cost({"input_tokens": 3000, "output_tokens": 500}))

    def test_env_rates_cannot_undercut_a_known_model(self):
        with patch.dict(
            "os.environ",
            {
                "OPENAI_MODEL": "gpt-4o-mini",
                "OPENAI_INPUT_USD_PER_MILLION": "0.01",
                "OPENAI_OUTPUT_USD_PER_MILLION": "0.01",
            },
        ):
            self.assertEqual(token_cost({"input_tokens": 1500, "output_tokens": 300}), 405)
            self.assertEqual(reservation(), 750)
        with patch.dict(
            "os.environ",
            {
                "OPENAI_MODEL": "gpt-4o-mini",
                "OPENAI_INPUT_USD_PER_MILLION": "1",
                "OPENAI_OUTPUT_USD_PER_MILLION": "2",
            },
        ):
            self.assertEqual(token_cost({"input_tokens": 3000, "output_tokens": 500}), 4000)
        with patch.dict(
            "os.environ",
            {
                "OPENAI_MODEL": "gpt-4.1",
                "OPENAI_INPUT_USD_PER_MILLION": "2.50",
                "OPENAI_OUTPUT_USD_PER_MILLION": "10",
            },
        ):
            self.assertEqual(token_cost({"input_tokens": 3000, "output_tokens": 500}), 12500)


class AssistantFallbackTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = get_user_model().objects.create_user(username="router-member")
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        env = patch.dict(
            "os.environ",
            {
                **KEYS,
                # Preserve coverage for explicitly pinned models and gateways.
                "OPENAI_MODEL": "gpt-4o-mini",
                "MINI_ASSISTANT_ENABLED": "1",
                "MINI_ASSISTANT_PILOT_IDS": str(self.user.pk),
                "MINI_ASSISTANT_PUBLIC": "0",
                "MINI_ASSISTANT_KRW_PER_USD": "1400",
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def ask(self, request_id=None):
        return self.api.post(
            URL,
            {
                "request_id": str(request_id or uuid4()),
                "question": "미니 루프랙을 선택하려면?",
                "consent": True,
            },
            format="json",
        )

    def http(self, handler):
        def factory(provider, timeout):
            return OpenAI(
                api_key=provider.api_key,
                base_url=provider.base_url,
                timeout=timeout,
                max_retries=0,
                http_client=httpx.Client(transport=httpx.MockTransport(handler)),
            )

        return patch("core.ai_providers.client_for", side_effect=factory)

    def test_first_provider_answer_is_free_and_hides_the_provider(self):
        def handler(request):
            if "generativelanguage" in request.url.host:
                return httpx.Response(200, json=chat_body(PLAIN))
            return httpx.Response(500, json={"error": {"message": "unused"}})

        with self.http(handler):
            response = self.ask()
        data = response.json()
        self.assertEqual(data["kind"], "ai")
        self.assertEqual(data["answer"], PLAIN)
        self.assertTrue(data["charged"])
        self.assertNotIn("provider", data)
        blob = json.dumps(data, ensure_ascii=False)
        self.assertNotIn("gemini", blob)
        self.assertNotIn("Gemini", blob)
        self.assertNotIn("secret-KEY", blob)
        call = AssistantCall.objects.get()
        self.assertEqual(call.provider, "gemini")
        self.assertEqual(call.status, "settled")
        self.assertEqual(call.micro_usd, 0)
        self.assertEqual(call.input_tokens, 1500)
        self.assertEqual(AssistantMonth.objects.get().micro_usd, 0)

    def test_all_fail_keeps_the_existing_error_and_openai_hold(self):
        paid_paths = []

        def handler(request):
            if request.url.host == "api.openai.com":
                paid_paths.append(request.url.path)
                return httpx.Response(502, json={"error": {"message": "bad gateway"}})
            return httpx.Response(503, json={"error": {"message": "down"}})

        with self.http(handler):
            data = self.ask().json()
        self.assertEqual(paid_paths, ["/v1/responses"])
        self.assertEqual(data["kind"], "unavailable")
        self.assertEqual(data["answer"], UNAVAILABLE)
        self.assertNotIn("provider", data)
        self.assertNotIn("gemini", data["answer"])
        call = AssistantCall.objects.get()
        self.assertEqual(call.status, "uncertain")
        self.assertEqual(call.provider, "")
        self.assertEqual(call.micro_usd, 750)
        self.assertEqual(AssistantMonth.objects.get().micro_usd, 750)

    def test_bad_request_does_not_spend_the_paid_hold(self):
        hosts = []

        def handler(request):
            hosts.append(request.url.host)
            return httpx.Response(400, json={"error": {"message": "bad payload"}})

        with self.http(handler):
            data = self.ask().json()
        self.assertEqual(data["kind"], "unavailable")
        self.assertEqual(data["answer"], UNAVAILABLE)
        self.assertEqual(hosts, ["generativelanguage.googleapis.com"])
        call = AssistantCall.objects.get()
        self.assertEqual(call.status, "released")
        self.assertEqual(call.micro_usd, 0)
        self.assertEqual(AssistantMonth.objects.get().micro_usd, 0)

    def test_openai_only_still_bills_tokens(self):
        def handler(request):
            self.assertEqual(request.url.host, "api.openai.com")
            return httpx.Response(200, json=responses_body(PLAIN))

        with patch.dict(
            "os.environ",
            {
                "GEMINI_API_KEY": "",
                "OPENROUTER_API_KEY": "",
                "GROQ_API_KEY": "",
                "OPENAI_API_KEY": "openai-secret-KEY-994",
            },
        ), self.http(handler):
            data = self.ask().json()
        self.assertEqual(data["kind"], "ai")
        self.assertEqual(data["answer"], PLAIN)
        call = AssistantCall.objects.get()
        self.assertEqual(call.provider, "openai")
        self.assertEqual(call.micro_usd, 405)
        self.assertEqual(AssistantMonth.objects.get().micro_usd, 405)

    def test_gemini_404_falls_back_to_one_openai_call_even_on_resubmission(self):
        requests = []

        def handler(request):
            requests.append((str(request.url), json.loads(request.content)["model"]))
            if request.url.host == "generativelanguage.googleapis.com":
                return httpx.Response(404, json={"error": {"message": "model not found"}})
            return httpx.Response(200, json=responses_body(PLAIN))

        request_id = uuid4()
        with patch.dict("os.environ", {"AI_PROVIDER_ORDER": "gemini,openai"}), self.http(handler):
            data = self.ask(request_id).json()
            duplicate = self.ask(request_id).json()
        self.assertEqual(data["kind"], "ai")
        self.assertEqual(data["answer"], PLAIN)
        self.assertEqual(duplicate["kind"], "duplicate")
        self.assertFalse(duplicate["charged"])
        self.assertEqual(
            requests,
            [
                (
                    "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                    "gemini-3.1-flash-lite",
                ),
                ("https://api.openai.com/v1/responses", "gpt-4o-mini"),
            ],
        )
        call = AssistantCall.objects.get()
        self.assertEqual(call.provider, "openai")
        self.assertEqual(call.status, "settled")
        self.assertEqual((call.input_tokens, call.output_tokens), (1500, 300))
        self.assertEqual(AssistantMonth.objects.get().micro_usd, 405)

    def test_incomplete_openai_output_is_billed_once_and_never_shown(self):
        paths = []

        def handler(request):
            paths.append(request.url.path)
            return httpx.Response(200, json=responses_body("잘림", 100, 20, "incomplete"))

        with patch.dict("os.environ", {"AI_PROVIDER_ORDER": "openai"}), self.http(handler):
            data = self.ask().json()
        self.assertEqual(paths, ["/v1/responses"])
        self.assertEqual(data["kind"], "unavailable")
        self.assertEqual(data["answer"], UNAVAILABLE)
        self.assertEqual(AssistantCall.objects.get().micro_usd, 27)
        self.assertEqual(AssistantMonth.objects.get().micro_usd, 27)

    def test_paid_attempt_is_charged_when_a_later_provider_answers(self):
        def handler(request):
            if request.url.host == "api.openai.com":
                return httpx.Response(
                    200,
                    json=responses_body("잘림", 100, 20, "incomplete"),
                )
            return httpx.Response(200, json=chat_body(PLAIN, prompt_tokens=10, completion_tokens=4))

        with patch.dict("os.environ", {"AI_PROVIDER_ORDER": "openai,gemini"}), self.http(handler):
            data = self.ask().json()
        self.assertEqual(data["answer"], PLAIN)
        self.assertNotIn("openai", data["answer"].lower())
        call = AssistantCall.objects.get()
        self.assertEqual(call.provider, "gemini")
        self.assertEqual(call.status, "settled")
        self.assertEqual(token_cost({"input_tokens": 100, "output_tokens": 20}), 27)
        self.assertEqual(call.micro_usd, 27)
        self.assertEqual(call.input_tokens, 100)
        self.assertEqual(AssistantMonth.objects.get().micro_usd, 27)

    def test_unknown_paid_usage_keeps_the_hold_after_a_later_answer(self):
        def handler(request):
            if request.url.host == "api.openai.com":
                raise httpx.ReadTimeout("slow", request=request)
            return httpx.Response(200, json=chat_body(PLAIN))

        with patch.dict("os.environ", {"AI_PROVIDER_ORDER": "openai,gemini"}), self.http(handler):
            data = self.ask().json()
        self.assertEqual(data["kind"], "ai")
        self.assertEqual(data["answer"], PLAIN)
        call = AssistantCall.objects.get()
        self.assertEqual(call.provider, "gemini")
        self.assertEqual(call.status, "uncertain")
        self.assertEqual(call.micro_usd, reservation())
        self.assertEqual(AssistantMonth.objects.get().micro_usd, reservation())

    def test_full_bound_call_cannot_cross_the_monthly_cap(self):
        from django.utils import timezone

        hold = reservation()
        self.assertEqual(hold, 750)
        self.assertEqual(token_cost({"input_tokens": 3000, "output_tokens": 500}), hold)
        room = CYCLE_CAP
        AssistantMonth.objects.create(
            month=cycle_start(timezone.localdate()), micro_usd=room - hold
        )
        call, err = reserve(self.user, uuid4())
        self.assertIsNone(err)
        settle(call, {"input_tokens": 3000, "output_tokens": 500})
        month = AssistantMonth.objects.get()
        self.assertEqual(month.micro_usd, room)
        self.assertLessEqual(month.micro_usd, CYCLE_CAP)
        self.assertEqual(reserve(self.user, uuid4())[1], "limit")
        with patch("core.ai_providers.client_for") as client:
            self.assertEqual(self.ask().json()["kind"], "limit")
            client.assert_not_called()

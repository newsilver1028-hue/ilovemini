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
    normalize_text,
    request_timeout,
)
from .assistant import UNAVAILABLE
from .assistant_budget import reservation, reserve, settle, token_cost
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
    "OPENAI_MODEL": "",
    "OPENAI_INPUT_USD_PER_MILLION": "",
    "OPENAI_OUTPUT_USD_PER_MILLION": "",
    "EXAONE_API_KEY": "",
    "EXAONE_MAX_TOKENS": "",
}
PLAIN = "차량별로 달라요."
FENCED = '```json\n{"answer": "차량별로 달라요."}\n```'


def chat_body(text, prompt_tokens=1500, completion_tokens=300, finish_reason="stop", reasoning=None):
    message = {"role": "assistant", "content": text}
    if reasoning is not None:
        message["reasoning_content"] = reasoning
    return {
        "id": "cmpl",
        "object": "chat.completion",
        "created": 1,
        "model": "m",
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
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
            self.assertNotIn(QUESTION, str(request.url))
            body = json.loads(request.content)
            self.assertEqual(body["model"], "gpt-4o-mini")
            self.assertIs(body["store"], False)
            self.assertNotIn(KEYS["OPENAI_API_KEY"], str(request.url))
            return httpx.Response(200, json=chat_body(PLAIN))

        done = self.route(
            handler,
            GEMINI_API_KEY="",
            OPENROUTER_API_KEY="",
            GROQ_API_KEY="",
            OPENAI_API_KEY="openai-secret-KEY-994",
            MINI_ASSISTANT_OPENAI_KEY="",
        )
        self.assertEqual(done.provider, "openai")
        self.assertEqual(self.calls, ["openai"])

    def test_legacy_openai_key_still_selects_openai(self):
        def handler(request):
            self.assertEqual(request.url.host, "api.openai.com")
            return httpx.Response(200, json=chat_body(PLAIN))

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

    def test_default_order_places_exaone_after_gemini(self):
        from .ai_providers import iter_providers

        with patch.dict("os.environ", {"AI_PROVIDER_ORDER": "", "EXAONE_API_KEY": "set"}):
            self.assertEqual(
                [p.name for p in iter_providers()],
                ["gemini", "exaone", "openrouter", "groq", "openai"],
            )

    def test_empty_exaone_key_is_skipped(self):
        def handler(request):
            self.assertNotIn("exaone.ai", request.url.host)
            if "generativelanguage" in request.url.host:
                return httpx.Response(429, json={"error": {"message": "rate"}})
            return httpx.Response(200, json=chat_body(PLAIN))

        with self.assertLogs("core.ai_providers", level="INFO") as captured:
            done = self.route(handler, AI_PROVIDER_ORDER="", EXAONE_API_KEY="")
        self.assertEqual(done.provider, "openrouter")
        self.assertEqual(self.calls, ["gemini", "openrouter"])
        self.assertIn("exaone:no_key", "\n".join(captured.output))

    def test_exaone_ignores_reasoning_and_uses_only_content(self):
        reasoning = "THINK-TRACE-991"

        def handler(request):
            body = json.loads(request.content)
            if "generativelanguage" in request.url.host:
                return httpx.Response(429, json={"error": {"message": "rate"}})
            if "exaone.ai" in request.url.host:
                self.assertEqual(body["max_tokens"], 4096)
                self.assertEqual(body["reasoning_effort"], "low")
                self.assertEqual(body["model"], "k-exaone")
                self.assertNotIn("store", body)
                return httpx.Response(
                    200, json=chat_body("\n\n" + PLAIN, reasoning=reasoning)
                )
            self.assertNotIn("reasoning_effort", body)
            self.assertEqual(body["max_tokens"], 500)
            return httpx.Response(500, json={"error": {"message": "unused"}})

        with self.assertLogs("core.ai_providers", level="INFO") as captured:
            done = self.route(
                handler, AI_PROVIDER_ORDER="", EXAONE_API_KEY="exaone-secret-KEY-990"
            )
        self.assertEqual(done.text, PLAIN)
        self.assertEqual(done.provider, "exaone")
        self.assertNotIn(reasoning, done.text)
        self.assertNotIn(reasoning, "\n".join(captured.output))
        self.assertNotIn("exaone-secret-KEY-990", "\n".join(captured.output))

    def test_exaone_empty_content_falls_through(self):
        def handler(request):
            if "exaone.ai" in request.url.host:
                return httpx.Response(
                    200, json=chat_body("", reasoning="THINK-TRACE-992")
                )
            return httpx.Response(200, json=chat_body(PLAIN))

        with self.assertLogs("core.ai_providers", level="INFO") as captured:
            done = self.route(
                handler,
                AI_PROVIDER_ORDER="exaone,openrouter",
                EXAONE_API_KEY="exaone-secret-KEY-990",
            )
        self.assertEqual(done.text, PLAIN)
        self.assertEqual(done.provider, "openrouter")
        self.assertEqual(self.calls, ["exaone", "openrouter"])
        self.assertNotIn("THINK-TRACE-992", "\n".join(captured.output))

    def test_exaone_length_falls_through_and_max_tokens_is_overridable(self):
        def handler(request):
            body = json.loads(request.content)
            if "exaone.ai" in request.url.host:
                self.assertEqual(body["max_tokens"], 2048)
                self.assertEqual(body["reasoning_effort"], "low")
                return httpx.Response(
                    200,
                    json=chat_body(
                        "잘린답", finish_reason="length", reasoning="THINK-TRACE-993"
                    ),
                )
            self.assertNotIn("reasoning_effort", body)
            return httpx.Response(200, json=chat_body(PLAIN))

        with self.assertLogs("core.ai_providers", level="INFO") as captured:
            done = self.route(
                handler,
                AI_PROVIDER_ORDER="exaone,groq",
                EXAONE_API_KEY="exaone-secret-KEY-990",
                EXAONE_MAX_TOKENS="2048",
            )
        self.assertEqual(done.text, PLAIN)
        self.assertEqual(done.provider, "groq")
        text = "\n".join(captured.output)
        self.assertIn("reason=length", text)
        self.assertNotIn("잘린답", text)
        self.assertNotIn("THINK-TRACE-993", text)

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
                "MINI_ASSISTANT_ENABLED": "1",
                "MINI_ASSISTANT_PILOT_IDS": str(self.user.pk),
                "MINI_ASSISTANT_PUBLIC": "0",
                "MINI_ASSISTANT_KRW_PER_USD": "1400",
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def ask(self):
        return self.api.post(
            URL,
            {"request_id": str(uuid4()), "question": "미니 루프랙을 선택하려면?", "consent": True},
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
        def handler(request):
            return httpx.Response(503, json={"error": {"message": "down"}})

        with self.http(handler):
            data = self.ask().json()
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
            return httpx.Response(200, json=chat_body(PLAIN))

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

    def test_paid_attempt_is_charged_when_a_later_provider_answers(self):
        def handler(request):
            if request.url.host == "api.openai.com":
                return httpx.Response(
                    200,
                    json=chat_body("잘림", prompt_tokens=100, completion_tokens=20, finish_reason="length"),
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
        cap = 25000 * 10**6
        room = cap // 1400
        AssistantMonth.objects.create(
            month=timezone.localdate().replace(day=1), micro_usd=room - hold
        )
        call, err = reserve(self.user, uuid4())
        self.assertIsNone(err)
        settle(call, {"input_tokens": 3000, "output_tokens": 500})
        month = AssistantMonth.objects.get()
        self.assertEqual(month.micro_usd, room)
        self.assertLessEqual(month.micro_usd * 1400, cap)
        self.assertEqual(reserve(self.user, uuid4())[1], "limit")

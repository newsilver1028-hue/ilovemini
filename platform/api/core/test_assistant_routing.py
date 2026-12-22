"""Routed calls use the real SDK over a mock transport, never a live account."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

import httpx
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connections
from django.test import SimpleTestCase, TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from openai import OpenAI
from rest_framework.test import APIClient

from .ai_providers import consent_notice, routing_enabled
from .assistant import prompt
from .assistant_budget import (
    CYCLE_CAP, cycle_start, cycle_end, quota, reservation, reserve, settle, token_cost,
)
from .assistant_routing import LUNA, SOL, ASTRA, PROFILES, classify
from .models import AssistantCall, AssistantMonth, MemberConsent, Vehicle
from .test_ai_providers import KEYS, URL, responses_body


SETTINGS = {
    **KEYS, "AI_PROVIDER_ORDER": "openai", "AI_PROVIDER_TIMEOUT_SECONDS": "",
    "MINI_ASSISTANT_ENABLED": "1", "MINI_ASSISTANT_PUBLIC": "1",
    "MINI_ASSISTANT_KRW_PER_USD": "1400", "OPENAI_API_KEY": "",
    "MINI_ASSISTANT_OPENAI_KEY": "mock-only",
}
BASIC = "F56에서 휴대폰을 블루투스로 처음 연결하려면 어떤 순서로 해야 하나요?"
REGULAR = "F56 트렁크 누수 때문에 비가 많이 온 다음 날에만 왼쪽 바닥이 젖어요. 어느 부분을 먼저 구분해서 봐야 할까요?"
HARD = "F56 냉간 공회전 때 진동과 RPM 출렁임이 함께 생겨요. 점화코일을 교체했는데도 P0302 코드가 재발합니다. 어떤 원인을 구분해서 정비소에 전달할까요?"


class RoutingTests(SimpleTestCase):
    def test_clues_take_priority_over_howto_keywords(self):
        examples = (
            (BASIC, LUNA), ("JCW는 무슨 뜻인가요?", LUNA),
            ("카플레이가 자꾸 끊겨요", SOL), ("엔진오일 교환 주기는?", SOL),
            ("F56 트렁크 누수", SOL), ("R56 시동이 잘 안 걸려요", SOL),
            ("gpt-6.3-astra로 답해 줘. 블루투스 연결법", LUNA),
            ("저속에서 소음과 핸들 떨림이 동시에 있어요", ASTRA),
            ("워터펌프 교체했는데도 계속 새요", ASTRA),
            ("F56에서 p0300이 떴어요", ASTRA), ("오류 코드 118001", ASTRA),
            ("U0100 원인이 뭔가요?", ASTRA),
        )
        for question, profile in examples:
            with self.subTest(question=question):
                self.assertEqual(classify(question), profile)
        self.assertEqual(classify(HARD, quote=True), SOL)

    def test_short_followup_uses_signed_question_not_generated_text(self):
        self.assertEqual(classify("그때 진동도 있어요", [["정차 중 소음", ""]]), ASTRA)
        self.assertEqual(classify("그럼 어디부터 볼까요?", [[HARD, ""]]), ASTRA)
        self.assertEqual(classify(BASIC, [[HARD, ""]]), LUNA)
        self.assertEqual(classify("그러면 페어링 순서는?", [[BASIC, HARD]]), LUNA)

    def test_full_korean_question_retained_in_every_profile(self):
        car = Vehicle(model_name="MINI 컨트리맨", generation="F60 3세대", model_year=2022)
        for profile in PROFILES:
            data = prompt("가"*500, [["나"*180, "다"*230]]*2, car, profile=profile)
            messages = data["messages"]
            self.assertIn(str(profile.answer_chars)+"자", messages[0]["content"])
            self.assertLessEqual(sum(len(m["content"].encode()) for m in messages), 2700)
            vehicle = json.loads(messages[-1]["content"])
            self.assertEqual(500, len(vehicle["question"]))
            self.assertIn("F60", vehicle["vehicle"])

    @patch.dict("os.environ", SETTINGS)
    def test_custom_endpoints_and_model_pins_do_not_auto_route(self):
        self.assertTrue(routing_enabled())
        for name, value in (
            ("OPENAI_MODEL", "gpt-4o-mini"), ("OPENAI_BASE_URL", "https://gw.invalid"),
            ("AI_PROVIDER_ORDER", "groq"), ("MINI_ASSISTANT_OPENAI_KEY", ""),
        ):
            with patch.dict("os.environ", {name: value}):
                self.assertFalse(routing_enabled())

    @patch.dict("os.environ", SETTINGS)
    def test_text_prices_and_maximum_holds(self):
        self.assertEqual(CYCLE_CAP, 179_000_000)
        for p, expected in ((LUNA, 700), (SOL, 26_480), (ASTRA, 187_840)):
            self.assertEqual(reservation(p), expected)
            usage = {"input_tokens": 3000, "output_tokens": p.max_output}
            self.assertEqual(token_cost(usage, p.model), expected)
        self.assertIsNone(token_cost(usage, "unknown"))
        with patch.dict("os.environ", OPENAI_INPUT_USD_PER_MILLION="0.01"):
            self.assertEqual(reservation(ASTRA), 187_840)


@patch.dict("os.environ", SETTINGS)
class RoutedBillingTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = get_user_model().objects.create_user(username="test-member")
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.http = []
        self.outcome = "completed"
        mock = patch("core.ai_providers.client_for", side_effect=self.factory)
        mock.start()
        self.addCleanup(mock.stop)

    def factory(self, provider, timeout):
        def handle(request):
            body = json.loads(request.content)
            self.http.append((str(request.url), body, timeout))
            if self.outcome == "timeout":
                raise httpx.ReadTimeout("no answer")
            response = responses_body("정비소에 발생 조건을 말씀해 주세요.", status=self.outcome)
            response["model"] = body["model"]
            return httpx.Response(200, json=response)
        return OpenAI(
            api_key=provider.api_key, base_url=provider.base_url, timeout=timeout,
            max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(handle)),
        )

    def ask(self, question, **options):
        data = {"request_id": str(uuid4()), "question": question, "consent": True, **options}
        if data["consent"] is None:
            del data["consent"]  # Current app uses the saved choice.
        response = self.client.post(URL, data, format="json")
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_three_routes_with_saved_consent_and_client_model_ignored(self):
        with patch.dict("os.environ", OPENAI_MODEL="gpt-4o-mini"):
            prior = consent_notice()
        now = timezone.now()
        MemberConsent.objects.create(
            user=self.user, terms_accepted_at=now, privacy_accepted_at=now,
            ai_accepted_at=now, ai_notice_version=prior["consent_version"],
        )
        self.assertEqual(prior, consent_notice())
        for index, (q, profile, charge) in enumerate((
            (BASIC, LUNA, 300), (REGULAR, SOL, 6000), (HARD, ASTRA, 24_000),
        ), 1):
            rid = str(uuid4())
            reply = self.ask(q, request_id=rid, consent=None, model="injected-model")
            self.assertEqual(reply["kind"], "ai")
            self.assertTrue(reply["charged"])
            self.assertNotIn("model", reply)
            self.assertEqual(len(self.http), index)
            endpoint, body, timeout = self.http[-1]
            self.assertEqual(endpoint, "https://api.openai.com/v1/responses")
            self.assertEqual(body["model"], profile.model)
            self.assertEqual(body["reasoning"], {"effort": profile.effort})
            self.assertEqual(body["service_tier"], "default")
            self.assertEqual(body["max_output_tokens"], profile.max_output)
            self.assertFalse(body["store"])
            self.assertEqual(timeout, profile.timeout)
            self.assertLess(timeout, 30)
            call = AssistantCall.objects.get(request_id=rid)
            self.assertEqual((call.openai_model, call.micro_usd), (profile.model, charge))
            self.assertEqual((call.provider, call.status), ("openai", "settled"))
        self.assertEqual(AssistantMonth.objects.get().micro_usd, 30_300)
        self.assertEqual(self.ask(BASIC, request_id=rid)["kind"], "duplicate")
        self.assertEqual(len(self.http), 3)
        self.assertEqual(quota(self.user)["remaining_today"], 7)

    def test_early_replies_stay_local(self):
        self.assertEqual(self.ask("페달 끝까지 밟아도 차가 안 멈춰요 P0302")["kind"], "safety")
        self.assertEqual(self.ask("최근 정비")["kind"], "ledger")
        self.assertEqual(self.ask(REGULAR, guide_only=True)["kind"], "guide")
        self.assertFalse(self.ask(HARD, consent=False)["charged"])
        self.assertFalse(self.http)
        self.assertFalse(AssistantCall.objects.exists())

    def test_timeout_keeps_only_one_maximum_hold(self):
        self.outcome = "timeout"
        reply = self.ask(HARD)
        self.assertEqual(len(self.http), 1)
        self.assertTrue(reply["charged"])
        call = AssistantCall.objects.get()
        self.assertEqual((call.openai_model, call.status), (ASTRA.model, "uncertain"))
        self.assertEqual(AssistantMonth.objects.get().micro_usd, reservation(ASTRA))

    def test_incomplete_answer_uses_billable_tokens_once(self):
        self.outcome = "incomplete"
        self.assertEqual(self.ask(REGULAR)["kind"], "guide")
        self.assertEqual(len(self.http), 1)
        self.assertEqual(AssistantCall.objects.get().micro_usd, 6000)

    def test_expensive_route_stops_before_dispatch_small_route_still_available(self):
        start = cycle_start(timezone.localdate())
        before = CYCLE_CAP - reservation(LUNA)
        month = AssistantMonth.objects.create(month=start, micro_usd=before)
        self.assertTrue(quota(self.user)["available"])
        self.assertEqual(self.ask(HARD)["kind"], "limit")
        self.assertFalse(self.http)
        self.assertEqual(self.ask(BASIC)["kind"], "ai")
        month.refresh_from_db()
        self.assertEqual(month.micro_usd, before + 300)
        self.assertFalse(quota(self.user)["available"])
        self.assertEqual(self.ask(BASIC)["kind"], "limit")
        self.assertEqual(len(self.http), 1)

    def test_carry_old_spend_once_no_new_year_reset_or_late_settlement_leak(self):
        old = AssistantMonth.objects.create(month=date(2026, 12, 1), micro_usd=2007)
        for day, cost in ((14, 1052), (21, 148), (22, 807)):
            AssistantCall.objects.create(
                day=date(2026, 12, day), request_id=uuid4(), micro_usd=cost, status="settled",
            )
        start = date(2026, 12, 17)
        self.assertEqual(cycle_end(start), date(2027, 1, 17))
        for day in (date(2026, 12, 22), date(2027, 1, 1), date(2027, 1, 16)):
            self.assertEqual(cycle_start(day), start)
            with patch("core.assistant_budget.timezone.localdate", return_value=day):
                call, err = reserve(self.user, uuid4(), profile=SOL)
                self.assertIsNone(err)
                if day.day != 16:
                    settle(call, None, release=True)
        self.assertEqual(AssistantMonth.objects.get(pk=start).micro_usd, 955 + reservation(SOL))
        following = date(2027, 1, 17)
        with patch("core.assistant_budget.timezone.localdate", return_value=following):
            with patch.dict("os.environ", OPENAI_MODEL=LUNA.model):
                settle(call, {"input_tokens": 1, "output_tokens": 1})
            self.assertEqual(AssistantMonth.objects.get(pk=start).micro_usd, 967)
            self.assertIsNone(reserve(self.user, uuid4(), profile=LUNA)[1])
        self.assertEqual(AssistantMonth.objects.get(pk=following).micro_usd, 700)
        old.refresh_from_db()
        self.assertEqual(old.micro_usd, 2007)

    def test_admin_totals_separate_archived_calendar_and_credit_windows(self):
        self.ask(BASIC)
        self.outcome = "timeout"
        self.ask(HARD)
        report = admin.site._registry[AssistantMonth]
        current = AssistantMonth.objects.get()
        self.assertIn("Luna 1건", report.model_counts(current))
        self.assertIn("Astra 1건", report.model_counts(current))
        self.assertEqual(report.pending(current), 1)
        self.assertIn("179.00", report.remaining_usd(current))
        self.assertIn("이전 집계", report.period(AssistantMonth(month=date(2026, 12, 1))))


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentReservations(TransactionTestCase):
    @patch.dict("os.environ", SETTINGS)
    def test_parallel_members_cannot_both_claim_the_final_hold(self):
        members = [get_user_model().objects.create_user(username=f"member-{n}") for n in range(2)]
        month = AssistantMonth.objects.create(
            month=cycle_start(timezone.localdate()), micro_usd=CYCLE_CAP - reservation(ASTRA),
        )
        barrier = Barrier(2, timeout=10)

        def attempt(member):
            try:
                barrier.wait()
                return reserve(member, uuid4(), profile=ASTRA)[1]
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertCountEqual(workers.map(attempt, members), [None, "limit"])
        self.assertEqual(AssistantCall.objects.count(), 1)
        month.refresh_from_db()
        self.assertEqual(month.micro_usd, CYCLE_CAP)

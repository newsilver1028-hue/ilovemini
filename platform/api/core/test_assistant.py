from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4
import json
import io

from django.test import TestCase
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient

from .assistant_budget import reserve, settle, quota
from .models import (
    AssistantCall,
    AssistantMonth,
    Vehicle,
    VehicleOwnership,
    LedgerEntry,
)

URL = "/api/v2/mini-assistant/turn/"


class AssistantTest(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = get_user_model().objects.create_user(username="assistant-member")
        self.other = get_user_model().objects.create_user(username="another-member")
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        self.month = timezone.localdate().replace(day=1)
        env = patch.dict(
            "os.environ",
            MINI_ASSISTANT_OPENAI_KEY="test-only",
            MINI_ASSISTANT_ENABLED="1",
            MINI_ASSISTANT_PILOT_IDS=str(self.user.pk),
            MINI_ASSISTANT_PUBLIC="0",
            MINI_ASSISTANT_KRW_PER_USD="1400",
        )
        env.start()
        self.addCleanup(env.stop)
        endpoint = patch("core.assistant.urlopen")
        self.remote = endpoint.start()
        self.addCleanup(endpoint.stop)
        self.remote.return_value = io.BytesIO(
            json.dumps(
                {
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "content": [
                                {"type": "output_text", "text": "차량별로 달라요."}
                            ],
                        }
                    ],
                    "usage": {"input_tokens": 1500, "output_tokens": 300},
                }
            ).encode()
        )

    def ask(self, q="미니 루프랙을 선택하려면?", **extra):
        return self.api.post(
            URL,
            dict({"request_id": str(uuid4()), "question": q, "consent": True}, **extra),
            format="json",
        )

    def test_public(self):
        self.assertEqual(APIClient().post(URL, {}, format="json").status_code, 401)
        reply = APIClient().post(
            URL.replace("turn", "guide"),
            {"question": "F56 사이드미러 후진"},
            format="json",
        )
        self.assertIn("조수석", reply.json()["answer"])
        self.remote.assert_not_called()

    def test_no_key_no_consent(self):
        self.assertEqual(self.ask(consent=False).json()["kind"], "consent")
        with patch.dict("os.environ", MINI_ASSISTANT_OPENAI_KEY=""):
            self.assertEqual(self.ask().json()["kind"], "offline")
        self.api.force_authenticate(self.other)
        self.assertEqual(self.ask().json()["kind"], "offline")
        self.remote.assert_not_called()

    def test_context(self):
        first = self.ask("사이드미러").json()
        self.assertIn("후진 연동", first["choices"])
        second = self.ask("후진 연동", context=first["context"]).json()
        self.assertIn("조수석", second["answer"])
        self.assertEqual(
            self.ask("그럼 얼마야", context=second["context"]).json()["kind"], "quote"
        )
        self.api.force_authenticate(self.other)
        self.assertEqual(self.ask(context=first["context"]).status_code, 409)
        self.remote.assert_not_called()

    def test_owner(self):
        car = Vehicle.objects.create(
            model_name="MINI", generation="F56", plate_number="12가3456"
        )
        VehicleOwnership.objects.create(vehicle=car, user=self.user)
        LedgerEntry.objects.create(vehicle=car, kind="service", amount_krw=10000)
        self.assertIn(
            "10,000", self.ask("최근 정비", vehicle_id=car.id).json()["answer"]
        )
        self.ask(vehicle_id=car.id)
        body = json.loads(self.remote.call_args.args[0].data)
        self.assertIn("F56", body["input"])
        self.assertNotIn("3456", body["input"])
        self.assertFalse(body["store"])
        self.api.force_authenticate(self.other)
        self.assertEqual(self.ask(vehicle_id=car.id).status_code, 403)

    def test_charge_and_duplicate(self):
        rid = str(uuid4())
        response = self.ask(request_id=rid).json()
        self.assertEqual((response["kind"], response["remaining_today"]), ("ai", 9))
        self.assertEqual(self.ask(request_id=rid).json()["kind"], "duplicate")
        self.assertEqual(AssistantMonth.objects.get().micro_usd, 300)
        self.remote.assert_called_once()

    def test_safety(self):
        self.assertEqual(self.ask("010-1234-5678").status_code, 400)
        self.assertEqual(self.ask("주행해도 되나요").json()["kind"], "safety")
        self.remote.assert_not_called()

    def test_timeout(self):
        self.remote.side_effect = TimeoutError()
        self.assertEqual(self.ask().json()["kind"], "unavailable")
        self.assertEqual(AssistantMonth.objects.get().micro_usd, 550)
        self.assertEqual(AssistantCall.objects.get().status, "uncertain")

    def test_budget(self):
        month = AssistantMonth.objects.create(month=self.month, micro_usd=16_100_000)
        self.assertEqual(quota(self.user)["remaining_today"], 3)
        month.micro_usd = 17_857_142 - 549
        month.save()
        self.assertEqual(self.ask().json()["kind"], "limit")
        self.remote.assert_not_called()

    def test_daily_and_inflight(self):
        for i in range(10):
            call, err = reserve(self.user, uuid4())
            self.assertIsNone(err)
            if not i:
                self.assertEqual(reserve(self.user, uuid4())[1], "busy")
            settle(call, {"input_tokens": 1, "output_tokens": 1})
            settle(call, {"input_tokens": 100, "output_tokens": 100})
        self.assertEqual(AssistantMonth.objects.get().micro_usd, 10)
        self.assertEqual(reserve(self.user, uuid4())[1], "limit")
        with patch(
            "core.assistant_budget.timezone.localdate",
            return_value=timezone.localdate() + timedelta(days=1),
        ):
            self.assertEqual(quota(self.user)["remaining_today"], 10)

    def test_roof_without_ai(self):
        q = "미니쿠퍼 컨버터블 열리다가 안열려"
        with patch.dict("os.environ", MINI_ASSISTANT_OPENAI_KEY=""):
            r = self.ask(q).json()
            self.assertIn("운행하지", r["answer"])
            self.assertFalse(r["charged"])
            for choice, term in zip(r["choices"], ["칸막이", "전압"]):
                self.assertIn(term, self.ask(q + " " + choice).json()["answer"])
            self.assertEqual(len(r["choices"]), 2)
            self.assertNotIn(
                "지붕", self.ask("컨버터블 트렁크 안열림").json()["answer"]
            )
        self.remote.assert_not_called()

    def test_related_cafe(self):
        q = "미니쿠퍼 3도어와 5도어 중 뒷좌석에 부모님을 자주 태우면 어느 쪽이 편해?"
        data = self.ask(q).json()
        self.assertEqual(data["kind"], "ai")
        self.assertEqual(
            [s["url"].split("/")[-1] for s in data["sources"][:2]],
            ["1082993", "1128742"],
        )
        self.assertIn("mi=81", data["sources"][-1]["url"])
        self.assertNotIn("부모님", self.remote.call_args.args[0].full_url)
        self.remote.assert_called_once()

    def test_guest_cafe(self):
        data = (
            APIClient()
            .post(
                URL.replace("turn", "guide"),
                {"question": "미니쿠퍼 컨버터블 열리다가 안열려"},
                format="json",
            )
            .json()
        )
        self.assertIn("miniusa.com", data["sources"][0]["url"])
        self.assertTrue(data["sources"][1]["url"].endswith("/articles/536751"))
        self.assertFalse(data["charged"])
        self.remote.assert_not_called()

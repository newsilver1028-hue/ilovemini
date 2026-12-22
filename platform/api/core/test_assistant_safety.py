"""Danger symptoms must return safety guidance before every other assistant path."""

import re
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from .ai_providers import Completion
from .assistant_budget import CYCLE_CAP, cycle_start
from .models import AssistantMonth

URL = "/api/v2/mini-assistant/turn/"

# Spacing, particles, and endings vary on purpose. Each one is a driving hazard.
DANGER = [
    "브레이크가 밀리는 느낌이야",
    "브레이크가밀려요",
    "브레이크 밀림",
    "브레이크가 밀린다",
    "브레이크가 안 들어요",
    "브레이크가안먹혀",
    "브레이크가 뻑뻑해",
    "브레이크가 끌리는 느낌",
    "브레이크 페달이 바닥까지 들어가",
    "제동이 안 돼요",
    "제동 불량인 것 같아요",
    "제동이 밀려요",
    "페달 끝까지 밟아도 차가 안 멈춰요",
    "페달을 힘껏 밟아도 멈추질 않아요",
    "차량이 멈추지 않아요",
    "브레이크를 밟아도 속도가 줄지 않아요",
    "엔진 경고등이 들어왔어",
    "엔진경고등 켜졌어",
    "엔진 경고등",
    "냉각수 경고등",
    "냉각수경고등이 떴어",
    "엔진오일 경고등 들어옴",
    "엔진오일경고등",
    "오일 경고등이야",
    "배터리 경고등이 켜졌어",
    "에어백 경고등",
    "ABS 경고등 들어옴",
    "체크엔진 경고등",
    "빨간 경고등이야",
    "경고등이 들어왔어요",
    "타는 냄새가 나요",
    "타는냄새",
    "탄내가 심해",
    "기름 냄새가 나",
    "매캐한 냄새",
    "보닛에서 연기",
    "흰 연기가 나요",
    "검은 연기 나요",
    "화재가 날 것 같아요",
    "오일이 새",
    "오일이 새요",
    "엔진오일이 새는 것 같아",
    "오일 누유",
    "바닥에 오일이 떨어져",
    "오일 압력 경고",
    "냉각수가 새요",
    "냉각수 부족해요",
    "냉각수 온도가 과열",
    "시동이 안 걸려",
    "시동 안 걸려요",
    "시동이안켜져",
    "시동 불량",
    "시동이 꺼졌어",
    "시동 안걸림",
    "과열된 것 같아요",
    "엔진이 과열이야",
    "핸들이 안 돌아가요",
    "핸들이 무거워졌어",
    "운전대가 꼼짝도 안 해요",
    "스티어링 휠이 돌아가지 않아요",
    "운전대가 잠겼는데 수리 비용 얼마야",
    "주행해도 되나요",
    "운전해도 될까요",
    "타이어 펑크 났어",
    "타이어가 터졌어요",
    "공기압이 급격히 빠졌어",
    "바람이 빠졌어요 타이어",
    "타이어 펑크 비용",
    "브레이크가 밀리는느낌이야",
    "엔진  경고등이   들어왔어",
]

ORDINARY = [
    "와이퍼 규격 알려줘",
    "브레이크 교체 비용",
    "브레이크 기록",
    "엔진오일 언제 갈았어?",
    "경고등",
    "냉각수",
    "브레이크",
    "타이어 공기압 알려줘",
    "사이드미러 후진 연동",
    "히터",
    "배터리 교체 비용",
    "엔진오일 새로 갈았어",
    "차 와이퍼가 안 멈춰요",
    "운전대 열선이 안 켜져요",
]


class DangerSymptomTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = get_user_model().objects.create_user(username="safety-member")
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        self.month = cycle_start(timezone.localdate())
        env = patch.dict(
            "os.environ",
            MINI_ASSISTANT_OPENAI_KEY="test-only",
            MINI_ASSISTANT_ENABLED="1",
            MINI_ASSISTANT_PILOT_IDS=str(self.user.pk),
            MINI_ASSISTANT_PUBLIC="0",
            MINI_ASSISTANT_KRW_PER_USD="1400",
            OPENAI_MODEL="",
            OPENAI_INPUT_USD_PER_MILLION="",
            OPENAI_OUTPUT_USD_PER_MILLION="",
        )
        env.start()
        self.addCleanup(env.stop)
        endpoint = patch(
            "core.assistant.complete",
            return_value=Completion(
                text="안내",
                usage={"input_tokens": 1, "output_tokens": 1},
                provider="openai",
                paid_attempted=True,
            ),
        )
        self.remote = endpoint.start()
        self.addCleanup(endpoint.stop)
        throttle = patch(
            "rest_framework.throttling.SimpleRateThrottle.allow_request",
            return_value=True,
        )
        throttle.start()
        self.addCleanup(throttle.stop)

    def ask(self, question, **extra):
        return self.api.post(
            URL,
            dict(request_id=str(uuid4()), question=question, consent=True, **extra),
            format="json",
        )

    def assert_safety(self, data, question):
        self.assertEqual(data["kind"], "safety", question)
        self.assertIn("긴급출동", data["answer"])
        self.assertIn("서비스센터", data["answer"])
        self.assertIn("가까운 업체 찾기", data["choices"])
        self.assertFalse(re.search(r"\d", data["answer"]), question)
        self.assertNotIn("고장났습니다", data["answer"])
        self.assertNotIn("찾지 못했어요", data["answer"])
        self.assertNotIn("지금은 AI 상담", data["answer"])
        self.assertNotIn("한도", data["answer"])

    def test_danger_phrases_win_in_every_state(self):
        self.assertGreaterEqual(len(DANGER), 60)
        guest = APIClient()
        guide = URL.replace("turn", "guide")

        for question in DANGER:
            data = self.ask(question).json()
            self.assert_safety(data, question)
            self.assertFalse(data["charged"], question)
            self.assertEqual(data["remaining_today"], 10, question)
        self.remote.assert_not_called()

        for question in DANGER:
            data = guest.post(guide, {"question": question}, format="json").json()
            self.assert_safety(data, "guest:" + question)
            self.assertFalse(data["charged"], question)

        with patch.dict("os.environ", {"MINI_ASSISTANT_ENABLED": "0"}):
            for question in DANGER:
                data = self.ask(question).json()
                self.assert_safety(data, "offline:" + question)
                self.assertFalse(data["charged"], question)

        AssistantMonth.objects.create(month=self.month, micro_usd=CYCLE_CAP)
        for question in DANGER:
            data = self.ask(question).json()
            self.assert_safety(data, "quota:" + question)
            self.assertNotEqual(data["kind"], "limit", question)
        self.remote.assert_not_called()

    def test_ordinary_questions_are_not_safety(self):
        for question in ORDINARY:
            data = self.ask(question).json()
            self.assertNotEqual(data["kind"], "safety", question)
        guide = URL.replace("turn", "guide")
        for question in ("와이퍼 규격 알려줘", "경고등", "냉각수", "브레이크"):
            data = APIClient().post(guide, {"question": question}, format="json").json()
            self.assertNotEqual(data["kind"], "safety", question)
        shop = self.ask("가까운 업체 찾기").json()
        self.assertEqual(shop["kind"], "guide")
        self.assertIn("업체 탭", shop["answer"])

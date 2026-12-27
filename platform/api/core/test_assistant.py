from datetime import date, timedelta
from unittest.mock import patch
from uuid import uuid4
import json

from django.test import TestCase
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient

from .ai_providers import Completion, consent_notice
from .assistant_routing import SOL
from .assistant_budget import CYCLE_CAP, cycle_start, quota, reservation, reserve, settle, token_cost
from .models import (
    AssistantCall,
    AssistantMonth,
    MemberConsent,
    Vehicle,
    VehicleOwnership,
    LedgerEntry,
)

URL = "/api/v2/mini-assistant/turn/"
NO_PROVIDER_KEYS = {
    "MINI_ASSISTANT_OPENAI_KEY": "",
    "OPENAI_API_KEY": "",
    "GEMINI_API_KEY": "",
    "OPENROUTER_API_KEY": "",
    "GROQ_API_KEY": "",
}


def ai_result(text="차량별로 달라요.", usage=None):
    return Completion(
        text=text,
        usage=usage or {"input_tokens": 1500, "output_tokens": 300},
        provider="openai",
        paid_attempted=True,
    )


class AssistantTest(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = get_user_model().objects.create_user(username="assistant-member")
        self.other = get_user_model().objects.create_user(username="another-member")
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
        endpoint = patch("core.assistant.complete", return_value=ai_result())
        self.remote = endpoint.start()
        self.addCleanup(endpoint.stop)

    def ask(self, q="미니 루프랙을 선택하려면?", **extra):
        body = {"request_id": str(uuid4()), "question": q, "consent": True, **extra}
        if body["consent"] is None:  # Omitted on normal turns in the current app.
            del body["consent"]
        response = self.api.post(URL, body, format="json")
        if response.status_code == 200:
            turn = response.json()
            self.assertNotEqual(turn["kind"], "consent")
            for key in ("accepted", "consent_details", "consent_version", "preview"):
                self.assertNotIn(key, turn)
        return response

    def assert_ai_off(self, turn):
        self.assertEqual(turn["kind"], "offline")
        self.assertEqual(turn["answer"], "AI 상담이 꺼져 있어요. MY에서 켤 수 있어요.")
        self.assertFalse(turn["charged"])

    def test_optional_consent_across_devices_and_withdrawal(self):
        url = URL.replace("turn", "consent")
        public = APIClient()
        disclosure = public.get(url)
        self.assertEqual(disclosure.status_code, 200)
        self.assertIn("no-store", disclosure["Cache-Control"])
        self.assertFalse(disclosure.json()["accepted"])
        version = disclosure.json()["consent_version"]
        body = {"accepted": True, "consent_version": version}
        self.assertIn(public.put(url, body, format="json").status_code, (401, 403))
        now = timezone.now()
        record = MemberConsent.objects.create(
            user=self.user, terms_accepted_at=now, privacy_accepted_at=now
        )
        self.assertFalse(self.api.get(url).json()["accepted"])
        for invalid in ({"accepted": "true"}, {}, {"accepted": 1}):
            self.assertEqual(self.api.put(url, invalid, format="json").status_code, 400)
        self.assertEqual(self.api.put(url, {"accepted": True}, format="json").status_code, 409)
        self.assert_ai_off(self.ask(consent=None).json())
        self.assertFalse(AssistantCall.objects.exists())
        self.remote.assert_not_called()
        self.assertTrue(self.api.put(url, body, format="json").json()["accepted"])
        record.refresh_from_db()
        self.assertIsNotNone(record.ai_accepted_at)
        device = APIClient()
        device.force_authenticate(self.user)
        self.assertTrue(device.get(url).json()["accepted"])
        self.assertEqual(self.ask(consent=None).json()["kind"], "ai")
        self.assertEqual(self.ask(consent=None).json()["kind"], "ai")
        self.assertEqual(self.remote.call_count, 2)
        with patch.dict("os.environ", OPENAI_MODEL="changed"):
            self.assertFalse(device.get(url).json()["accepted"])
            self.assertEqual(device.put(url, body, format="json").status_code, 409)
            self.assertFalse(device.put(url, {"accepted": False}, format="json").json()["accepted"])
        self.assertFalse(self.api.get(url).json()["accepted"])
        self.assert_ai_off(self.ask(consent=None).json())
        self.assertEqual(self.remote.call_count, 2)
        record.refresh_from_db()
        self.assertIsNone(record.ai_notice_version)
        self.assertIsNone(record.ai_accepted_at)

    def test_one_turn_consent_never_changes_membership(self):
        now = timezone.now()
        record = MemberConsent.objects.create(
            user=self.user, terms_accepted_at=now, privacy_accepted_at=now
        )
        notice = self.api.get(URL.replace("turn", "consent")).json()
        self.assertFalse(notice["accepted"])
        self.assertEqual(notice["consent_version"], consent_notice()["consent_version"])
        self.assertIn("국외 이전", notice["answer"])
        self.assertIn("OpenAI", notice["consent_details"])
        self.assertEqual(self.ask(consent=True).json()["kind"], "ai")
        record.refresh_from_db()
        self.assertIsNone(record.ai_accepted_at)
        self.assertIsNone(record.ai_notice_version)
        self.assert_ai_off(self.ask(consent=None).json())
        self.remote.assert_called_once()

    def test_member_consent_respects_explicit_refusal_and_changed_route(self):
        now = timezone.now()
        version = consent_notice()["consent_version"]
        MemberConsent.objects.create(
            user=self.user, terms_accepted_at=now, privacy_accepted_at=now,
            ai_accepted_at=now, ai_notice_version=version,
        )
        self.assertEqual(self.ask(consent=None).json()["kind"], "ai")
        self.assert_ai_off(self.ask(consent=False).json())
        with patch.dict("os.environ", OPENAI_BASE_URL="https://new.example.test/v1"):
            notice = self.api.get(URL.replace("turn", "consent")).json()
            self.assert_ai_off(self.ask(consent=None).json())
            quote = self.ask("타이어 교체 비용", consent=None).json()
        self.assertNotEqual(notice["consent_version"], version)
        self.assertFalse(notice["accepted"])
        self.assertEqual(quote["kind"], "quote")
        self.assertFalse(quote["charged"])
        self.assertFalse(quote.get("ai_used"))
        with patch.dict("os.environ", MINI_ASSISTANT_PUBLIC="1"):
            self.api.force_authenticate(self.other)
            self.assert_ai_off(self.ask(consent=None).json())
        self.assertEqual(AssistantCall.objects.count(), 1)
        self.remote.assert_called_once()

    def test_guide_only_cannot_call_ai_even_with_one_turn_consent(self):
        reply = self.ask(consent=True, guide_only=True).json()
        self.assertFalse(reply["charged"])
        quote = self.ask("타이어 교체 비용", guide_only=True).json()
        self.assertEqual(quote["kind"], "quote")
        self.assertFalse(quote["charged"])
        self.assertFalse(AssistantCall.objects.exists())
        self.remote.assert_not_called()

    def test_notes_and_feedback(self):
        from .models import DoctorReview, DoctorNote

        url = URL.replace("turn", "notes")
        data = self.ask("와이퍼").json()
        token = data["note_token"]
        self.assertFalse(DoctorNote.objects.exists())
        for action in ("save", "save", "solved", "report"):
            self.assertEqual(
                self.api.post(url, dict(token=token, action=action)).status_code, 200
            )
            if action == "solved":
                self.assertEqual(DoctorReview.objects.get().question, "")
        self.assertEqual(DoctorReview.objects.get().question, "와이퍼")
        self.assertEqual(DoctorNote.objects.count(), 1)
        saved = self.api.get(url).json()["notes"][0]
        self.api.force_authenticate(self.other)
        self.assertEqual(self.api.get(url).json()["notes"], [])
        self.assertEqual(
            self.api.post(url, dict(token=token, action="save")).status_code, 403
        )
        self.api.delete(url + "?token=" + saved["token"])
        self.assertTrue(DoctorNote.objects.exists())
        self.api.force_authenticate(self.user)
        self.api.delete(url + "?token=" + saved["token"])
        self.assertFalse(DoctorNote.objects.exists())

    def test_part_lookup(self):
        car = Vehicle.objects.create(
            model_name="MINI",
            generation="F56",
            plate_number="12가3456",
            current_odometer_km=24000,
        )
        VehicleOwnership.objects.create(vehicle=car, user=self.user)
        LedgerEntry.objects.create(
            vehicle=car,
            kind="service",
            line_items=[{"name": "엔진 오일"}],
            odometer_km=21000,
        )
        LedgerEntry.objects.create(
            vehicle=car, kind="service", description="와이퍼", odometer_km=23000
        )
        d = self.ask("엔진오일 언제 갈았어?", vehicle_id=car.pk).json()
        self.assertIn("3,000km", d["answer"])
        self.assertIn("F56", d["answer"])
        self.assertIn(
            "없어요", self.ask("배터리 기록", vehicle_id=car.pk).json()["answer"]
        )
        self.assertEqual(self.ask("경고등", consent=None).json()["kind"], "clarify")
        self.remote.assert_not_called()

    def test_tire_prompt_and_choices(self):
        self.api.force_authenticate(self.other)
        first = self.ask("타이어").json()
        self.assertEqual(first["kind"], "clarify")
        self.assertIn("권장 공기압", first["answer"])
        self.assertEqual(
            self.ask("교체 시기", context=first["context"]).json()["kind"], "guide"
        )
        url = URL.replace("turn", "guide")
        for choice in first["choices"]:
            data = (
                APIClient()
                .post(url, {"question": "타이어 " + choice}, format="json")
                .json()
            )
            # A flat tyre is a stop-driving case. The other tyre chips stay guides.
            self.assertEqual(data["kind"], "safety" if choice == "펑크" else "guide", choice)
            self.assertFalse(data["charged"])
        self.remote.assert_not_called()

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
        self.assert_ai_off(self.ask(consent=False).json())
        with patch.dict("os.environ", NO_PROVIDER_KEYS):
            self.assertEqual(self.ask().json()["kind"], "offline")
        self.api.force_authenticate(self.other)
        self.assertEqual(self.ask().json()["kind"], "offline")
        self.remote.assert_not_called()

    def test_context(self):
        first = self.ask("사이드미러", consent=None).json()
        self.assertIn("후진 연동", first["choices"])
        second = self.ask("후진 연동", context=first["context"], consent=None).json()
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
        body = json.dumps(self.remote.call_args.args[0], ensure_ascii=False)
        self.assertIn("F56", body)
        self.assertNotIn("3456", body)
        self.api.force_authenticate(self.other)
        self.assertEqual(self.ask(vehicle_id=car.id).status_code, 403)

    def test_charge_and_duplicate(self):
        rid = str(uuid4())
        response = self.ask(request_id=rid).json()
        self.assertEqual((response["kind"], response["remaining_today"]), ("ai", 9))
        self.assertEqual(self.ask(request_id=rid).json()["kind"], "duplicate")
        self.assertEqual(token_cost({"input_tokens": 1500, "output_tokens": 300}, SOL.model), 6000)
        self.assertEqual(AssistantMonth.objects.get().micro_usd, 6000)
        self.remote.assert_called_once()

    def test_safety(self):
        self.assertEqual(self.ask("010-1234-5678").status_code, 400)
        self.assertEqual(self.ask("주행해도 되나요").json()["kind"], "safety")
        self.remote.assert_not_called()

    def test_timeout(self):
        self.remote.side_effect = TimeoutError()
        self.assertEqual(self.ask().json()["kind"], "unavailable")
        self.assertEqual(reservation(SOL), 26_480)
        self.assertEqual(AssistantMonth.objects.get().micro_usd, 26_480)
        self.assertEqual(AssistantCall.objects.get().status, "uncertain")

    def test_budget(self):
        month = AssistantMonth.objects.create(month=self.month, micro_usd=CYCLE_CAP * 9 // 10)
        self.assertEqual(quota(self.user)["remaining_today"], 3)
        month.micro_usd = CYCLE_CAP - (reservation(SOL) - 1)
        month.save()
        response = self.ask().json()
        self.assertEqual(response["kind"], "limit")
        self.assertNotIn("내일", response["answer"])
        self.remote.assert_not_called()

    def test_daily_and_inflight(self):
        for i in range(10):
            call, err = reserve(self.user, uuid4())
            self.assertIsNone(err)
            if not i:
                self.assertEqual(reserve(self.user, uuid4())[1], "busy")
            settle(call, {"input_tokens": 1, "output_tokens": 1})
            settle(call, {"input_tokens": 100, "output_tokens": 100})
        response = self.ask().json()
        self.assertEqual(response["kind"], "limit")
        self.assertEqual(response["answer"], "오늘의 AI 정밀 상담이 모두 완료되었습니다.\n내일 다시 상담을 시작하실 수 있습니다.\n\n기본 차량 관리에 관한 사항은 아이러브미니 카페의 미니박사에서 언제든 문의하실 수 있습니다.")
        self.remote.assert_not_called()
        self.assertEqual(AssistantMonth.objects.get().micro_usd, 10)
        self.assertEqual(reserve(self.user, uuid4())[1], "limit")
        with patch(
            "core.assistant_budget.timezone.localdate",
            return_value=timezone.localdate() + timedelta(days=1),
        ):
            self.assertEqual(quota(self.user)["remaining_today"], 10)

    def test_roof_without_ai(self):
        q = "미니쿠퍼 컨버터블 열리다가 안열려"
        with patch.dict("os.environ", NO_PROVIDER_KEYS):
            r = self.ask(q).json()
            self.assertIn("운행하지", r["answer"])
            self.assertFalse(r["charged"])
            self.assertEqual(r["choices"], ["R52", "R57", "F57", "F67"])
            self.assertNotIn("miniusa.com", str(r["sources"]))
            selected = self.ask("F57", context=r["context"]).json()
            self.assertIn("칸막이", selected["answer"])
            self.assertIn("전압", selected["answer"])
            self.assertIn("F57", selected["sources"][0]["title"])
            self.assertNotIn(
                "지붕", self.ask("컨버터블 트렁크 안열림").json()["answer"]
            )
        self.remote.assert_not_called()

    def test_related_cafe(self):
        q = "미니쿠퍼 3도어와 5도어 중 뒷좌석에 부모님을 자주 태우면 어느 쪽이 편해?"
        data = self.ask(q).json()
        self.assertEqual(data["kind"], "ai")
        from urllib.parse import unquote

        urls = [unquote(s["url"]) for s in data["sources"]]
        self.assertIn("search?q=3도어 5도어&mi=81", urls[0])
        self.assertTrue(urls[-1].endswith("/menus/81"))
        self.assertNotIn("부모님", str(urls))
        self.assertNotIn("/articles/", str(urls))
        sent = json.dumps(self.remote.call_args.args[0], ensure_ascii=False)
        self.assertNotIn("://", sent)
        self.remote.assert_called_once()

    def test_guest_cafe(self):
        data = (
            APIClient()
            .post(
                URL.replace("turn", "guide"),
                {"question": "미니쿠퍼 F57 컨버터블 열리다가 안열려"},
                format="json",
            )
            .json()
        )
        self.assertIn("miniusa.com", data["sources"][0]["url"])
        self.assertIn("/search?q=", data["sources"][1]["url"])
        self.assertFalse(data["charged"])
        self.remote.assert_not_called()

    def guest(self, q):
        return (
            APIClient()
            .post(URL.replace("turn", "guide"), {"question": q}, format="json")
            .json()
        )

    def accept_conversation(self):
        now = timezone.now()
        return MemberConsent.objects.create(
            user=self.user, terms_accepted_at=now, privacy_accepted_at=now,
            ai_accepted_at=now, ai_notice_version=consent_notice()["consent_version"],
        )

    def test_app_examples_have_a_guest_path_and_a_real_conversation_path(self):
        self.accept_conversation()
        for q in ("사이드미러를 접을 때 소리가 나요", "와이퍼가 비 올 때만 덜덜거려요",
                  "문을 잠가도 실내등이 안 꺼져요"):
            free = self.guest(q)
            self.assertEqual(free["kind"], "guide")
            self.assertFalse(free["charged"])
            self.assertNotIn("ai_provider", free)
            self.assertEqual(self.ask(q, consent=None).json()["kind"], "ai")
        self.assertEqual(self.remote.call_count, 3)

    def test_saved_consent_opens_short_topics_with_one_call_each(self):
        self.accept_conversation()
        for n, q in enumerate((
            "사이드미러", "히터", "배터리", "와이퍼", "타이어", "경고등",
            "에어컨", "진동·소음", "냉각수", "브레이크",
        ), 1):
            with self.subTest(q=q):
                self.remote.return_value = ai_result("어디가 불편하세요?\n선택지|사용법이 궁금해요|작동하지 않아요")
                d = self.ask(q, consent=None).json()
                self.assertEqual(d["kind"], "ai")
                self.assertEqual(d["ai_provider"], "openai")
                self.assertEqual(d["answer"], "어디가 불편하세요?")
                self.assertEqual(d["suggestions"], ["사용법이 궁금해요", "작동하지 않아요"])
                self.assertFalse(d.get("choices"))
                self.assertTrue(d["charged"])
                self.assertEqual(self.remote.call_count, n)
                self.assertEqual(d["remaining_today"], 10 - n)
                messages = self.remote.call_args.args[0]
                self.assertIn("한 번에 하나", messages[0]["content"])
                self.assertEqual(json.loads(messages[-1]["content"])["question"], q)
        d = self.ask("사이드미러", consent=None).json()
        self.assertFalse(d["charged"])
        self.assertEqual(d["kind"], "clarify")
        self.assertIn("후진 연동", d["choices"])
        self.assertIn("오늘", d["notice"])
        self.assertEqual(self.remote.call_count, 10)

    def test_conversation_uses_only_two_turns_and_keeps_the_last_question(self):
        member = self.accept_conversation()
        car = Vehicle.objects.create(model_name="MINI 쿠퍼", generation="F56", model_year=2022)
        VehicleOwnership.objects.create(vehicle=car, user=self.user)
        context = ""
        questions = ["사이드미러", "접을 때 소리가 나요", "운전석 쪽만요", "비 올 때만 그래요"]
        for index, q in enumerate(questions):
            self.remote.return_value = ai_result("확인했어요. " * 52 + "어느 쪽에서 들리나요?\n선택지|운전석 쪽만요|조수석 쪽만요")
            d = self.ask(q, consent=None, context=context, vehicle_id=car.pk).json()
            self.assertEqual(d["kind"], "ai")
            payload = json.loads(self.remote.call_args.args[0][-1]["content"])
            self.assertIn("F56", payload["vehicle"])
            self.assertEqual(payload["question"], q)
            previous = payload["previous"]
            self.assertEqual([v[0] for v in previous], questions[max(0,index-2):index])
            for _, a in previous:
                self.assertTrue(a.endswith("어느 쪽에서 들리나요?"))
                self.assertNotIn("선택지", a)
            context = d["context"]
        member.ai_accepted_at = None
        member.save()
        free = self.ask("히터", vehicle_id=car.pk, context=context, consent=None).json()
        self.assertEqual(free["kind"], "clarify")
        self.assertFalse(free["charged"])
        self.assertEqual(self.remote.call_count, 4)

    def test_free_first_turn_and_protected_replies_do_not_use_ai(self):
        self.assertFalse(self.ask("사이드미러", consent=None).json()["charged"])
        self.assertFalse(self.guest("사이드미러")["charged"])
        self.accept_conversation()
        for options in ({"guide_only": True}, {"consent": False}):
            r = self.ask("배터리", **options).json()
            self.assertEqual(r["kind"], "clarify")
            self.assertFalse(r["charged"])
        for q, kind in (("부품별 기록", "clarify"), ("최근 정비","ledger"),
                        ("와이퍼 기록", "ledger"), ("빨간 경고등", "safety"),
                        ("가까운 업체 찾기", "guide"), ("공기압 경고등", "guide")):
            d = self.ask(q, consent=None).json()
            self.assertEqual(d["kind"], kind, q)
            self.assertFalse(d["charged"])
        self.remote.assert_not_called()
        self.assertFalse(AssistantCall.objects.exists())

    def test_recent_symptom_is_not_mistaken_for_a_ledger_lookup(self):
        self.accept_conversation()
        for q in ("최근 배터리를 교체했는데 자꾸 방전돼요", "최근 정비 후부터 차가 떨려요"):
            self.assertEqual(self.ask(q, consent=None).json()["kind"], "ai")
        car = Vehicle.objects.create(model_name="MINI 쿠퍼", generation="F56")
        VehicleOwnership.objects.create(vehicle=car, user=self.user)
        for kind in ("wheel_tire", "electrical"):
            LedgerEntry.objects.create(vehicle=car, kind=kind, description="타이어", amount_krw=90000)
            r = self.ask("최근 정비", consent=None, vehicle_id=car.pk).json()
            self.assertEqual(r["kind"], "ledger")
            self.assertIn("90,000", r["answer"])
        self.assertEqual(self.remote.call_count, 2)

    def test_model_options_are_optional_plain_text_and_never_trigger_actions(self):
        from .assistant import split_suggestions
        for raw in ["운전석|운전석", "https://example.org|한쪽", "가|나", "a.co|양쪽",
                    "한쪽|양쪽|둘 다|아니요", "답1|답2|답3", "네네|010-1234-5678"]:
            self.assertEqual(split_suggestions("어느 쪽인가요?\n선택지|"+raw), ("어느 쪽인가요?", []))
        self.assertEqual(split_suggestions("확인해 주세요.\n선택지|한쪽|양쪽"), ("확인해 주세요.", []))
        self.assertEqual(split_suggestions("선택지는 두 가지입니다."), ("선택지는 두 가지입니다.", []))
        self.remote.assert_not_called()

    def test_first_topic_unavailable_does_not_charge_twice(self):
        self.accept_conversation()
        self.remote.side_effect = TimeoutError()
        rid = str(uuid4())
        d = self.ask("히터", request_id=rid, consent=None).json()
        self.assertEqual(d["kind"], "clarify")
        self.assertTrue(d["charged"])
        self.assertTrue(d["notice"])
        self.assertEqual(self.ask("히터", request_id=rid, consent=None).json()["kind"], "duplicate")
        self.remote.assert_called_once()

    def test_ordinary_advice_reaches_ai_with_saved_consent_and_no_cases(self):
        now = timezone.now()
        record = MemberConsent.objects.create(
            user=self.user, terms_accepted_at=now, privacy_accepted_at=now,
            ai_accepted_at=now, ai_notice_version=consent_notice()["consent_version"],
        )
        questions = [
            "F56 트렁크 누수", "F56 비 온 뒤 짐칸 바닥이 젖어요",
            "F56 히터가 고속에서만 따뜻하고 정차하면 찬바람만 나와요",
            "F56 엔진오일 교환주기", "R56 트렁크 누수", "와이퍼 닦임 불량",
            "타이어 교체 시기", "DPF 재생이 뭔가요?",
        ]
        for i, question in enumerate(questions, 1):
            with self.subTest(question=question):
                self.remote.return_value = ai_result(f"질문별 모의 답변 {i}")
                # The app omits the legacy per-turn consent flag.
                reply = self.ask(question, consent=None).json()
                self.assertEqual(reply["kind"], "ai")
                self.assertEqual(reply["answer"], f"질문별 모의 답변 {i}")
                self.assertTrue(reply["charged"])
                self.assertEqual(reply["remaining_today"], 10 - i)
                self.assertEqual(self.remote.call_count, i)
                messages = self.remote.call_args.args[0]
                content = json.loads(messages[-1]["content"])
                self.assertEqual(content["question"], question)
                self.assertNotIn("reviewed_cases", content)
                self.assertFalse(any(s.get("role") == "case" for s in reply["sources"]))
                if "엔진오일" in question:
                    self.assertEqual(reply["sources"][0]["url"], "https://ilovemini.co.kr/maintenance")
        record.ai_accepted_at = None
        record.save()
        free = self.ask(questions[0], consent=None).json()
        self.assertEqual(free["kind"], "guide")
        self.assertFalse(free["charged"])
        self.assertEqual(self.remote.call_count, len(questions))

    def test_full_length_korean_symptom_fits_with_vehicle_after_history(self):
        car = Vehicle.objects.create(
            model_name="MINI 컨트리맨", generation="F60 3세대", model_year=2022,
        )
        VehicleOwnership.objects.create(vehicle=car, user=self.user)
        previous = self.ask("비 온 뒤 바닥이 젖어요", vehicle_id=car.id).json()
        question = ("트렁크누수로왼쪽바닥에물이고여요" * 40)[:500]
        reply = self.ask(question, context=previous["context"], vehicle_id=car.id).json()
        self.assertEqual(reply["kind"], "ai")
        messages = self.remote.call_args.args[0]
        content = json.loads(messages[-1]["content"])
        self.assertEqual(content["question"], question)
        self.assertIn("F60", content["vehicle"])
        self.assertLessEqual(sum(len(m["content"].encode()) for m in messages), 2700)

    def test_followup_uses_previous_question_and_real_member_vehicle_only(self):
        car = Vehicle.objects.create(
            model_name="MINI 쿠퍼", generation="F56", model_year=2022,
            plate_number="12가3456", nickname="내 비공개 차량",
        )
        VehicleOwnership.objects.create(vehicle=car, user=self.user)
        start = self.ask("히터", vehicle_id=car.id, guide_only=True).json()
        self.assertEqual(start["kind"], "clarify")
        self.remote.assert_not_called()
        answer = self.ask(
            start["choices"][0], context=start["context"], vehicle_id=car.id,
        ).json()
        self.assertEqual(answer["kind"], "ai")
        self.remote.assert_called_once()
        messages = self.remote.call_args.args[0]
        data = json.loads(messages[-1]["content"])
        self.assertEqual(data["question"], start["choices"][0])
        self.assertIn("F56", data["vehicle"])
        self.assertIn("2022", data["vehicle"])
        self.assertEqual(data["previous"][0][0], "히터")
        for value in (car.plate_number, car.nickname, self.user.username):
            self.assertNotIn(value, str(messages))

    def test_article_without_ai_is_available_and_no_personal_query_leaks(self):
        question = "F56 트렁크 누수"
        guest = self.guest(question)
        with patch("core.assistant.matching_cases") as lookup:
            for options in ({"consent": False}, {"consent": None}, {"guide_only": True}):
                reply = self.ask(question, **options).json()
                self.assertEqual(reply["answer"], guest["answer"])
                self.assertFalse(reply["charged"])
            with patch.dict("os.environ", NO_PROVIDER_KEYS):
                self.assertEqual(self.ask(question).json()["answer"], guest["answer"])
            self.assertEqual(self.ask(question + " 010-1234-5678").status_code, 400)
            lookup.assert_not_called()
        self.remote.assert_not_called()
        self.assertFalse(AssistantCall.objects.exists())

    def test_matched_article_falls_back_on_limit_without_spending(self):
        question = "F56 트렁크 누수"
        AssistantMonth.objects.create(month=self.month, micro_usd=CYCLE_CAP)
        reply = self.ask(question).json()
        self.assertEqual(reply["kind"], "guide")
        self.assertEqual(reply["answer"], self.guest(question)["answer"])
        self.assertIn("한도", reply["notice"])
        self.assertFalse(reply["charged"])
        self.remote.assert_not_called()
        self.assertFalse(AssistantCall.objects.exists())

    def test_matched_article_fallback_does_not_retry_or_hide_duplicate(self):
        question = "F56 트렁크 누수"
        rid = str(uuid4())
        self.remote.side_effect = TimeoutError()
        reply = self.ask(question, request_id=rid).json()
        self.assertEqual(reply["kind"], "guide")
        self.assertEqual(reply["answer"], self.guest(question)["answer"])
        self.assertIn("재시도", reply["notice"])
        self.assertTrue(reply["charged"])
        self.assertEqual(AssistantCall.objects.get().status, "uncertain")
        self.assertEqual(self.ask(question, request_id=rid).json()["kind"], "duplicate")
        self.remote.assert_called_once()

    def test_tyre_alerts_keep_immediate_guidance(self):
        for q in ("공기압 경고등", "타이어 옆에 혹이 생겼어", "타이어 바람빠짐"):
            reply = self.ask(q).json()
            self.assertIn("긴급출동", reply["answer"])
            self.assertFalse(reply["charged"])
        self.remote.assert_not_called()

    def test_free_heater_choices_and_text(self):
        start = self.ask("히터", consent=None).json()
        self.assertEqual(len(start["choices"]), 3)
        for q, expected in zip(start["choices"], ["온풍", "좌우", "풍량"]):
            for d in [
                self.ask(q, context=start["context"], guide_only=True).json(),
                self.guest("히터 " + q),
                self.guest(q),
            ]:
                self.assertIn(expected, d["answer"])
                self.assertFalse(d["charged"])
                self.assertIn("히터", str(d["sources"]))
        self.assertEqual(self.ask("히터 찬바람 과열 경고").json()["kind"], "safety")
        self.remote.assert_not_called()

    def test_roof_manual_scope(self):
        for code, part in [
            ("R52", "2006_Owners"),
            ("R57", "r575859"),
            ("F57", "F57_SOP"),
            ("F67", "MY25_MINI_F67"),
        ]:
            for q in [
                code + " 컨버터블 앞부분만 열렸어요",
                "컨버터블 열리다가 안열려 " + code,
                code.lower() + " 소프트탑이 반쯤 멈췄어요",
            ]:
                d = self.guest(q)
                self.assertIn(part, d["sources"][0]["url"])
                self.assertIn(code, d["answer"])
                if code != "F57":
                    self.assertNotIn("536751", str(d))
        self.assertIn("R57", self.guest("2세대 컨버터블 열리다 멈춤")["answer"])
        for q in [
            "2018년식 F57 컨버터블 안열려",
            "R57 F67 소프트탑 멈춤",
            "R56 사이드미러 후진",
            "F67 DPF",
            "F57 사이드미러 후진",
            "2세대 사이드미러 각도",
            "F56 2017년식 사이드미러 후진",
        ]:
            self.assertNotIn("miniusa.com", str(self.guest(q)), q)
        self.remote.assert_not_called()

    def test_selected_generation(self):
        car = Vehicle.objects.create(
            model_name="MINI 컨버터블", generation="R57", plate_number="12가3456"
        )
        VehicleOwnership.objects.create(vehicle=car, user=self.user)
        first = self.ask("컨버터블 안열려", vehicle_id=car.id).json()
        self.assertIn("R57", first["answer"])
        second = self.ask(
            "지붕 전체가 접히다 멈췄어요", vehicle_id=car.id, context=first["context"]
        ).json()
        self.assertIn("R57", second["answer"])
        conflict = self.ask("F57 컨버터블 안열려", vehicle_id=car.id).json()
        self.assertNotIn("miniusa.com", str(conflict))
        self.remote.assert_not_called()
        heater = "히터 한쪽만 따뜻해요"
        free = self.ask(heater, vehicle_id=car.id, context=second["context"], consent=False).json()
        self.assertIn("좌우", free["answer"])
        self.remote.assert_not_called()
        paid = self.ask(heater, vehicle_id=car.id, context=second["context"]).json()
        self.assertEqual(paid["kind"], "ai")
        self.remote.assert_called_once()
        payload = json.loads(self.remote.call_args.args[0][-1]["content"])
        self.assertIn("R57", payload["vehicle"])
        self.assertEqual(payload["question"], heater)

    def test_mirror_followup_requires_matching_vehicle(self):
        r = self.ask("사이드미러 후진 연동", consent=None).json()
        self.assertNotIn("miniusa.com", str(r))
        a = self.ask("F56 2022년식", context=r["context"], consent=None).json()
        self.assertIn("F55_F56", str(a["sources"]))
        self.assertNotIn(
            "miniusa.com", str(self.ask("R57", context=r["context"], consent=None).json())
        )
        self.remote.assert_not_called()

    def test_registered_year_prevents_wrong_manual(self):
        car = Vehicle.objects.create(
            model_name="MINI",
            generation="F57",
            model_year=2018,
            plate_number="12가3456",
        )
        VehicleOwnership.objects.create(vehicle=car, user=self.user)
        d = self.ask("컨버터블 열리다 멈췄어요", vehicle_id=car.id).json()
        self.assertNotIn("miniusa.com", str(d))
        self.assertIn("연식", d["answer"])
        self.remote.assert_not_called()

    @patch("core.assistant_quotes.timezone.localdate", return_value=date(2026, 12, 14))
    def test_member_quote(self, _clock):
        self.api.force_authenticate(self.other)
        car = Vehicle.objects.create(
            model_name="MINI 로드스터",
            generation="R59",
            model_year=2014,
            plate_number="12가3456",
        )
        VehicleOwnership.objects.create(vehicle=car, user=self.other)
        with patch.dict("os.environ", MINI_ASSISTANT_PUBLIC="1"):

            def turn(q, ctx="", consent=False):
                return self.ask(
                    q, vehicle_id=car.pk, context=ctx, consent=consent
                ).json()

            q = "타이어 교체 비용 얼마야?"
            free_quote = turn(q)
            self.assertEqual(free_quote["kind"], "quote")
            self.assertIn("17인치", free_quote["choices"])
            self.assertFalse(free_quote["charged"])
            self.assertIn("런플랫", turn("17인치", free_quote["context"])["choices"])
            self.assertEqual(turn("최근 정비 기록")["kind"], "ledger")
            self.assertEqual(turn("와이퍼 규격")["kind"], "guide")
            self.remote.assert_not_called()
            first = turn(q, consent=True)
            self.assertTrue(first["charged"] and first["ai_used"])
            self.assertIn("로드스터", first["answer"])
            self.assertNotIn(
                "12가3456",
                json.dumps(self.remote.call_args.args[0], ensure_ascii=False),
            )
            self.assertIn("17인치", first["choices"])
            size = turn("17인치", first["context"])
            self.assertIn("런플랫", size["choices"])
            tire = turn("런플랫", size["context"])
            self.assertIn("2짝", tire["choices"])
            total = turn("2짝", tire["context"])
            self.assertIn("503,720원", total["answer"])
            self.assertIn("17인치", total["booking_question"])
            self.assertFalse(total["charged"])
            self.assertEqual(turn("히터", total["context"])["kind"], "clarify")
            self.remote.assert_called_once()

    def test_quote_guardrails(self):
        for q in ("타이어 235/55R17 가격", "타이어 16인치 런플랫 비용"):
            reply = self.ask(q, guide_only=True).json()
            self.assertIn("판매가가 없어요", reply["answer"])
        self.assertEqual(
            self.ask("브레이크가 안 들어요 수리비").json()["kind"], "safety"
        )
        self.assertEqual(self.ask("타이어 펑크 비용").json()["kind"], "safety")
        self.remote.assert_not_called()

    @patch("core.assistant_quotes.timezone.localdate", return_value=date(2026, 12, 14))
    def test_guest_quote(self, _clock):
        reply = (
            APIClient()
            .post(
                URL.replace("turn", "guide"),
                {"question": "타이어 교체 비용 17인치 일반 타이어 2짝"},
                format="json",
            )
            .json()
        )
        self.assertIn("137,580원", reply["answer"])
        self.assertFalse(reply["charged"])
        self.remote.assert_not_called()

    def test_no_paid_call_for_app_followups(self):
        for suffix in ("17인치", "17인치 · 런플랫", "17인치 · 런플랫 · 2짝"):
            reply = self.ask("타이어 교체 비용 · " + suffix, consent=False).json()
            self.assertEqual(reply["kind"], "quote")
            self.assertFalse(reply["charged"])
        self.remote.assert_not_called()

    def test_unverified_ai_price(self):
        self.remote.return_value = ai_result(
            "123456원", {"input_tokens": 100, "output_tokens": 20}
        )
        reply = self.ask("타이어 교체 비용").json()
        self.assertNotIn("123456", reply["answer"])
        self.assertIn("notice", reply)

    def test_expired_examples(self):
        with patch(
            "core.assistant_quotes.timezone.localdate", return_value=date(2027, 4, 1)
        ):
            r = self.ask("타이어 비용 17인치", guide_only=True).json()
            self.assertIn("판매가가 없어요", r["answer"])
            self.assertFalse(r["charged"])

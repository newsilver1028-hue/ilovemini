"""Non-streaming provider fallback for the mini assistant.

All providers receive the same system instructions and user JSON. The official
OpenAI endpoint uses Responses with storage off. Other providers and custom
OpenAI-compatible gateways use Chat Completions.

Order, models, base URLs, and the per-provider timeout come from the
environment (mirrored onto Django settings at process start). A blank API key
is skipped with no user-facing error and no warning of its own. The success
log names the provider that answered and why earlier ones were skipped.
Logs contain provider names, ranks, and reason codes only — never API keys,
prompts, answers, or other personal data.

Failure policy for one provider:
- 429, 408, any 5xx, timeout, or a network error: try the next provider.
- 401, 403, 404, and 402: skip to the next provider and log at error level
  (bad key, forbidden, missing model, or payment required). The response body
  is not logged, because vendors sometimes echo the prompt.
- 400, 413, and 422: stop. The payload was rejected. The same body is not sent
  to later providers, so a request we built incorrectly does not fan out.
  A content filter that surfaces as 400 also stops the chain.
- 200 with no usable text: unwrap one surrounding code fence, and a JSON
  object that only wraps the prose, then let the caller accept or reject it.
  A rejection tries the next provider.

Only the OpenAI provider is billed. Callers settle other providers at zero.
"""

import json
import logging
import os
import re
from dataclasses import dataclass, field, replace

import httpx
from django.conf import settings
from django.utils.crypto import salted_hmac
from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI

LOG = logging.getLogger(__name__)

DEFAULT_ORDER = ("gemini", "openrouter", "groq", "openai")
SPECS = {
    "gemini": {
        "env": "GEMINI_API_KEY",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "model": "gemini-3.1-flash-lite",
        "paid": False,
    },
    "openrouter": {
        "env": "OPENROUTER_API_KEY",
        "base_url": "https://openrouter.ai/api/v1",
        "model": "openrouter/free",
        "paid": False,
    },
    "groq": {
        "env": "GROQ_API_KEY",
        "base_url": "https://api.groq.com/openai/v1",
        "model": "llama-3.3-70b-versatile",
        "paid": False,
    },
    "openai": {
        "env": "OPENAI_API_KEY",
        "alt_env": "MINI_ASSISTANT_OPENAI_KEY",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "paid": True,
    },
}
NOTICE_REVISION = "2026-12-15.1"
PROCESSORS = {
    "gemini": (
        "Google(Gemini)",
        "미국 및 Google 시설 운영 국가. 무료 등급에서는 질문과 답변을 보관하고 "
        "제품 개선에 사용할 수 있어요. 유료 등급은 약관과 계정 설정에 따라 달라요.",
    ),
    "openrouter": (
        "OpenRouter 및 상위 모델 제공자",
        "미국 및 상위 제공자의 처리 국가. 무료 모델은 질문과 답변을 보관하고 "
        "서비스 개선에 사용할 수 있으며 상위 제공자의 정책도 적용돼요.",
    ),
    "groq": (
        "Groq",
        "미국. 무료 등급에서는 질문과 답변을 보관하고 서비스 운영·보안·품질 개선에 사용할 수 있어요.",
    ),
    "openai": (
        "OpenAI",
        "미국. 남용 모니터링 기록에 질문과 답변을 최대 30일 보관할 수 있어요. "
        "법령이나 피해 방지를 위해 더 오래 보관할 수 있어요.",
    ),
}
_FENCE = re.compile(
    r"^```(?:json|markdown|md|text|txt)?[^\n]*\n?(.*?)\n?```$",
    re.IGNORECASE | re.DOTALL,
)
_TEXT_KEYS = ("answer", "text", "content", "message")
_STOP_STATUS = {400, 413, 422}
_INCOMPLETE = {"length", "content_filter", "tool_calls", "function_call"}


class _Skip(Exception):
    def __init__(self, reason, loud=False):
        self.reason = reason
        self.loud = loud


class _Stop(Exception):
    def __init__(self, reason):
        self.reason = reason


@dataclass(frozen=True)
class Provider:
    name: str
    api_key: str = field(repr=False)
    base_url: str
    model: str
    paid: bool
    rank: int


@dataclass
class Completion:
    text: str = ""
    usage: dict | None = None
    provider: str = ""
    paid_attempted: bool = False
    paid_usage: dict | None = None


def _config(name, default):
    raw = os.environ[name] if name in os.environ else str(getattr(settings, name, ""))
    value = raw.strip()
    return value or default


def _secret(*names):
    for name in names:
        raw = os.environ[name] if name in os.environ else str(getattr(settings, name, ""))
        value = raw.strip()
        if value:
            return value
    return ""


def request_timeout():
    raw = _config("AI_PROVIDER_TIMEOUT_SECONDS", "10")
    try:
        value = float(raw)
    except ValueError:
        return 10.0
    if value < 1 or value > 120:
        return 10.0
    return value


def iter_providers():
    raw = _config("AI_PROVIDER_ORDER", ",".join(DEFAULT_ORDER))
    names = []
    for part in raw.split(","):
        name = part.strip().lower()
        if name in SPECS and name not in names:
            names.append(name)
    if not names:
        names = list(DEFAULT_ORDER)
    providers = []
    for rank, name in enumerate(names, start=1):
        spec = SPECS[name]
        prefix = name.upper()
        keys = [spec["env"]]
        if spec.get("alt_env"):
            keys.append(spec["alt_env"])
        providers.append(
            Provider(
                name=name,
                api_key=_secret(*keys),
                base_url=_config(f"{prefix}_BASE_URL", spec["base_url"]),
                model=_config(f"{prefix}_MODEL", spec["model"]),
                paid=spec["paid"],
                rank=rank,
            )
        )
    return providers


def routing_enabled():
    """An explicit model pin or custom gateway keeps the existing fixed path."""
    if os.getenv("OPENAI_MODEL", "").strip():
        return False
    return any(
        p.name == "openai" and p.api_key
        and p.base_url.rstrip("/") == SPECS["openai"]["base_url"]
        and p.model == SPECS["openai"]["model"]
        for p in iter_providers()
    )


def consent_notice() -> dict:
    """Version the configured processors and disclosure before classifying.

    Per-turn choices within the same OpenAI service never change recipients,
    data, purpose or retention. An endpoint, pinned model or processor change
    still goes through this version check.
    """
    from .assistant_budget import openai_priced

    routes = [
        (p.name, p.model, p.base_url)
        for p in iter_providers()
        if p.api_key and (not p.paid or openai_priced())
    ]
    processors = [PROCESSORS[name] for name, _, _ in routes]
    if processors:
        names = ", ".join(name for name, _ in processors)
        answer = (
            f"미니박사가 질문과 차종, 최근 대화 일부를 외부 AI 업체인 {names}에 보내도 될까요? "
            "국외 이전에 동의하지 않아도 무료 안내를 이용할 수 있어요."
        )
        details = (
            "AI 상담을 요청하면 답변 생성을 위해 질문 원문, 차종·세대·연식, "
            "최근 대화 최대 2회분을 암호화해 국외로 전송해요."
        )
        if len(processors) > 1:
            details += " 응답이 없으면 다음 업체에 같은 내용을 보낼 수 있어요."
        details += "\n\n" + "\n".join(f"• {name} — {note}" for name, note in processors)
        details += (
            "\n\n동의를 거부하면 외부 AI 상담만 제한되고 "
            "무료 안내와 차계부 조회는 계속 이용할 수 있어요."
        )
    else:
        answer = "지금은 연결된 외부 AI 업체가 없어요."
        details = "국외 이전 없이 무료 안내와 차계부 조회를 이용할 수 있어요."

    scope = json.dumps([NOTICE_REVISION, routes, answer, details])
    version = salted_hmac("mini.consent.version", scope, algorithm="sha256").hexdigest()
    return {
        "answer": answer,
        "consent_version": version,
        "consent_details": details,
    }


def any_configured():
    return any(provider.api_key for provider in iter_providers())


def client_for(provider, timeout):
    # max_retries=0 keeps the per-provider timeout from being multiplied by the SDK.
    return OpenAI(
        api_key=provider.api_key,
        base_url=provider.base_url,
        timeout=timeout,
        max_retries=0,
    )


def _strip_fence(value):
    match = _FENCE.match(value.strip())
    return match.group(1).strip() if match else value.strip()


def normalize_text(text):
    """Turn provider text into the plain answer the app already renders."""
    if not isinstance(text, str):
        return ""
    value = _strip_fence(text)
    if len(value) >= 2 and value[0] == "{" and value[-1] == "}":
        try:
            data = json.loads(value)
        except json.JSONDecodeError:
            return value
        if isinstance(data, dict):
            for key in _TEXT_KEYS:
                inner = data.get(key)
                if isinstance(inner, str) and inner.strip():
                    return _strip_fence(inner)
    return value


def _message_text(message):
    content = getattr(message, "content", None)
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
            continue
        text = part.get("text") if isinstance(part, dict) else getattr(part, "text", None)
        if isinstance(text, str):
            parts.append(text)
    return "".join(parts)


def _usage(response):
    usage = getattr(response, "usage", None)
    if usage is None:
        return None
    incoming = getattr(usage, "prompt_tokens", None)
    if incoming is None:
        incoming = getattr(usage, "input_tokens", None)
    outgoing = getattr(usage, "completion_tokens", None)
    if outgoing is None:
        outgoing = getattr(usage, "output_tokens", None)
    if type(incoming) is not int or type(outgoing) is not int:
        return None
    return {"input_tokens": incoming, "output_tokens": outgoing}


def _format(skipped):
    if not skipped:
        return "-"
    return ",".join(f"{name}:{reason}" for name, reason in skipped)


def _call(provider, messages, max_tokens, timeout, *, profile=None):
    client = client_for(provider, timeout)
    # The production key permits Responses only. Select the API before sending
    # so even ambiguous errors cannot cause a second paid request.
    use_responses = (
        provider.name == "openai"
        and provider.base_url.rstrip("/") == SPECS["openai"]["base_url"]
    )
    kwargs = {
        "model": provider.model,
        "messages": messages,
        "max_tokens": max_tokens,
    }
    if provider.paid:
        kwargs["store"] = False
    if provider.name == "openrouter":
        kwargs["extra_headers"] = {
            "HTTP-Referer": "https://ilovemini.co.kr",
            "X-Title": "ilovemini",
        }
    try:
        try:
            if use_responses:
                options = {}
                if profile:
                    options = dict(reasoning={"effort": profile.effort}, service_tier="default")
                response = client.responses.create(
                    model=provider.model, input=messages,
                    max_output_tokens=max_tokens, store=False, **options,
                )
            else:
                response = client.chat.completions.create(**kwargs)
        except APITimeoutError:
            raise _Skip("timeout")
        except APIConnectionError:
            raise _Skip("network")
        except APIStatusError as exc:
            code = exc.status_code or 0
            reason = f"http_{code}"
            if code in _STOP_STATUS:
                raise _Stop(reason)
            if code in (408, 429) or code >= 500:
                raise _Skip(reason)
            raise _Skip(reason, loud=True)
        except (TimeoutError, httpx.TimeoutException):
            raise _Skip("timeout")
        except OSError:
            raise _Skip("network")
    finally:
        client.close()
    usage = _usage(response)
    if use_responses:
        if response.status != "completed" or response.error:
            details = response.incomplete_details
            reason = getattr(details, "reason", None)
            return "", usage, "length" if reason == "max_output_tokens" else "incomplete"
        return response.output_text, usage, "stop"
    choice = response.choices[0] if response.choices else None
    if choice is None or choice.message is None:
        return "", usage, ""
    # Only a finished answer is usable. "length" and other non-stop reasons
    # are truncated or incomplete, matching the old Responses status==completed check.
    finish = choice.finish_reason or ""
    if finish != "stop":
        return "", usage, finish
    return _message_text(choice.message), usage, finish


def complete(messages, max_tokens=500, accept=None, *, profile=None):
    skipped = []
    paid_attempted = False
    paid_usage = None
    timeout = request_timeout()
    for provider in iter_providers():
        if not provider.api_key:
            skipped.append((provider.name, "no_key"))
            continue
        if provider.paid:
            from .assistant_budget import openai_priced

            if profile:
                provider = replace(provider, model=profile.model)
            if not openai_priced(provider.model):
                skipped.append((provider.name, "no_price"))
                LOG.error(
                    "ai provider skipped provider=%s rank=%s reason=no_price",
                    provider.name,
                    provider.rank,
                )
                continue
            paid_attempted = True
        try:
            if provider.paid and profile:
                # Leave headroom under the app's 30s deadline. One Responses
                # request, including all reasoning, against the reserved model.
                seconds = profile.timeout
                if os.getenv("AI_PROVIDER_TIMEOUT_SECONDS", "").strip():
                    seconds = min(timeout, seconds)
                raw, usage, finish = _call(
                    provider, messages, profile.max_output, seconds, profile=profile
                )
            else:
                raw, usage, finish = _call(provider, messages, max_tokens, timeout)
        except _Stop as exc:
            LOG.error(
                "ai chat stopped provider=%s rank=%s reason=%s skipped=%s",
                provider.name,
                provider.rank,
                exc.reason,
                _format(skipped + [(provider.name, exc.reason)]),
            )
            return Completion(paid_attempted=paid_attempted, paid_usage=paid_usage)
        except _Skip as exc:
            skipped.append((provider.name, exc.reason))
            log = LOG.error if exc.loud else LOG.info
            log(
                "ai provider skipped provider=%s rank=%s reason=%s",
                provider.name,
                provider.rank,
                exc.reason,
            )
            continue
        if provider.paid and usage is not None:
            paid_usage = usage
        if finish != "stop":
            reason = finish if finish in _INCOMPLETE else "incomplete"
            skipped.append((provider.name, reason))
            LOG.info(
                "ai provider skipped provider=%s rank=%s reason=%s",
                provider.name,
                provider.rank,
                reason,
            )
            continue
        text = normalize_text(raw)
        if not text or (accept is not None and not accept(text)):
            skipped.append((provider.name, "unusable"))
            LOG.info(
                "ai provider skipped provider=%s rank=%s reason=unusable",
                provider.name,
                provider.rank,
            )
            continue
        LOG.info(
            "ai chat answered provider=%s rank=%s skipped=%s",
            provider.name,
            provider.rank,
            _format(skipped),
        )
        return Completion(
            text=text,
            usage=usage,
            provider=provider.name,
            paid_attempted=paid_attempted,
            paid_usage=usage if provider.paid else paid_usage,
        )
    LOG.error("ai chat failed skipped=%s", _format(skipped))
    return Completion(paid_attempted=paid_attempted, paid_usage=paid_usage)

"""Chat-completion fallback for the mini assistant.

The assistant sends one non-streaming chat: system instructions plus the user
JSON. It does not use the Responses API, tools, vision, streaming, or JSON
mode, so every configured provider can receive the same portable payload.
`store=false` is added only on the paid OpenAI call.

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
from dataclasses import dataclass, field

import httpx
from django.conf import settings
from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI

LOG = logging.getLogger(__name__)

DEFAULT_ORDER = ("gemini", "exaone", "openrouter", "groq", "openai")
SPECS = {
    "gemini": {
        "env": "GEMINI_API_KEY",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "model": "gemini-2.5-flash",
        "paid": False,
    },
    "exaone": {
        "env": "EXAONE_API_KEY",
        "base_url": "https://api.exaone.ai/v1",
        "model": "k-exaone",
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


def _output_limit(provider, requested):
    """K-EXAONE counts reasoning tokens inside max_tokens, so it needs more room."""
    if provider.name != "exaone":
        return requested
    raw = _config("EXAONE_MAX_TOKENS", "4096")
    try:
        value = int(raw)
    except ValueError:
        return 4096
    if value < 1 or value > 32768:
        return 4096
    return value


def _message_text(message):
    # Only the visible answer. reasoning_content is the model's scratchpad.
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
        if isinstance(part, dict) and part.get("type") in ("reasoning", "thinking"):
            continue
        kind = getattr(part, "type", None)
        if kind in ("reasoning", "thinking"):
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


def _call(provider, messages, max_tokens, timeout):
    client = client_for(provider, timeout)
    kwargs = {
        "model": provider.model,
        "messages": messages,
        "max_tokens": _output_limit(provider, max_tokens),
    }
    if provider.paid:
        kwargs["store"] = False
    if provider.name == "exaone":
        # Documented field. Low effort stays inside the per-provider timeout.
        # Not sent to other providers: an unknown field there can 400 and stop the chain.
        kwargs["extra_body"] = {"reasoning_effort": "low"}
    if provider.name == "openrouter":
        kwargs["extra_headers"] = {
            "HTTP-Referer": "https://ilovemini.co.kr",
            "X-Title": "ilovemini",
        }
    try:
        try:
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
    choice = response.choices[0] if response.choices else None
    usage = _usage(response)
    if choice is None or choice.message is None:
        return "", usage, ""
    # Only a finished answer is usable. "length" and other non-stop reasons
    # are truncated or incomplete, matching the old Responses status==completed check.
    finish = choice.finish_reason or ""
    if finish != "stop":
        return "", usage, finish
    return _message_text(choice.message), usage, finish


def complete(messages, max_tokens=500, accept=None):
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

            if not openai_priced():
                skipped.append((provider.name, "no_price"))
                LOG.error(
                    "ai provider skipped provider=%s rank=%s reason=no_price",
                    provider.name,
                    provider.rank,
                )
                continue
            paid_attempted = True
        try:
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

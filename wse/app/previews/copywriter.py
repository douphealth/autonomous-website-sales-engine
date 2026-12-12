"""Preview copy: an optional LLM writer with strict validation, and a deterministic fallback.

``generate_copy`` picks the provider from ``settings.llm_provider``:

* ``none``: always the deterministic copy;
* ``anthropic`` / ``openai``: that provider when its key is set, else deterministic;
* ``auto`` (default): Anthropic when ANTHROPIC_API_KEY is set, else OpenAI when OPENAI_API_KEY is
  set, else deterministic.

The model must return JSON matching :data:`COPY_SCHEMA` (structured outputs on both APIs). The
result is then checked by :func:`wse.app.previews.claims.validate_copy`; any unsupported claim,
number, link, unknown service or malformed field rejects the whole output and the deterministic copy
is used instead, with the reasons in ``SiteCopy.rejected``. Errors never raise out of
``generate_copy``: a preview always gets copy.

Requests go through an injectable ``httpx.AsyncClient`` (tests use ``httpx.MockTransport``). Only the
listing facts of the business are sent. API keys are sent as headers and never logged.

The ``anthropic`` and ``openai`` SDKs are not dependencies of the app, so both adapters speak the
documented HTTP APIs directly with httpx:

* Anthropic Messages API, https://platform.claude.com/docs/en/api/messages (``output_config.format``
  structured outputs: https://platform.claude.com/docs/en/build-with-claude/structured-outputs;
  ``fallbacks: "default"`` with the ``server-side-fallback-2026-07-01`` beta:
  https://platform.claude.com/docs/en/build-with-claude/refusals-and-fallback).
* OpenAI Responses API, https://platform.openai.com/docs/api-reference/responses/create
  (``text.format`` json_schema: https://platform.openai.com/docs/guides/structured-outputs).
"""
from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from typing import Any

import httpx

from .. import spend
from ..professions import Profession
from ..settings import Settings
from .claims import LIMITS, MAX_FAQS, validate_copy
from .content import FaqItem, ServiceItem, SiteCopy, deterministic_copy, service_catalog
from .facts import PreviewFacts

log = logging.getLogger("wse.app.previews.copywriter")

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
#: https://platform.claude.com/docs/en/api/versioning
ANTHROPIC_VERSION = "2026-10-21"
DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-5-5"
#: Server-side refusal fallback (beta). Sent only for models that document support for it.
ANTHROPIC_FALLBACK_BETA = "server-side-fallback-2026-07-01"
_ANTHROPIC_FALLBACK_MODELS = frozenset({
    "claude-sonnet-5-5", "claude-opus-5-5", "claude-opus-5", "claude-fable-5-1", "claude-fable-5-2",
})
OPENAI_URL = "https://api.openai.com/v1/responses"
DEFAULT_OPENAI_MODEL = "gpt-6.2-astra"
MAX_OUTPUT_TOKENS = 8000
LLM_TIMEOUT_S = 90.0
#: Reserved per AI copywriting call before it is made (wse.app.spend) and kept as its cost: a ceiling for one
#: call of up to MAX_OUTPUT_TOKENS output tokens, so the daily caps are never under-counted.
LLM_CALL_RESERVE_USD = 0.25

#: Strict JSON schema shared by both providers (objects closed, every property required).
COPY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "headline": {"type": "string"},
        "subheadline": {"type": "string"},
        "about": {"type": "string"},
        "services": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "description": {"type": "string"}},
                "required": ["name", "description"],
                "additionalProperties": False,
            },
        },
        "faqs": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"question": {"type": "string"}, "answer": {"type": "string"}},
                "required": ["question", "answer"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["headline", "subheadline", "about", "services", "faqs"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = f"""You write the copy for a one-page preview website of a small local business.
The JSON you receive holds everything that is known about the business. Use only those facts.

Never state or imply anything the facts do not contain. In particular, do not mention: years in
business or founding dates; reviews, ratings, stars, awards or reputation; licences, insurance,
bonding, certifications or training; guarantees, warranties or promises; prices, fees, rates,
discounts, free or no-cost offers or financing; payment methods; availability or response times
such as 24/7, same-day, emergency, every day, within the hour, weekends or holidays; who owns or runs
the business; staff, crews, technicians, vans, trucks, equipment, team size or customer counts;
quality or superlative claims such as best, trusted, experienced, professional, reliable or friendly;
menu items, dishes, cuisine, ingredients, drinks or meal types; dental treatments other than the
draft categories; whether new patients or walk-ins are accepted; any place other than the city and
region given (no counties, suburbs, nearby towns or service areas).

Numbers: only the phone number, street address and listed hours, copied exactly as given (a listed
time may be written as 8:00 AM instead of 08:00). Mention only days that appear in the listed hours.
No other digits or number words. No URLs. No email address except the one given.

Services: return only categories from "draft_services", with the name copied exactly. Describe each
in one plain sentence about what the service is, not how well it is done. If "draft_services" is
empty, return an empty list.

Style: plain US English, short sentences, third person using the business name, localized with the
city. Calls to action point to the phone number or email given.
Limits: headline up to {LIMITS['headline']} characters, subheadline up to {LIMITS['subheadline']},
about up to {LIMITS['about']}, each service description up to {LIMITS['service_description']},
up to {MAX_FAQS} FAQs with answers up to {LIMITS['answer']} characters.
Reply with JSON only, matching the schema."""

Copywriter = Callable[[PreviewFacts, Profession, Settings], Awaitable[SiteCopy]]


class CopywriterError(Exception):
    """A provider call failed or returned unusable output (message is safe to log)."""


def choose_provider(settings: Settings) -> str | None:
    """"anthropic", "openai" or None (deterministic) for these settings."""
    pref = settings.llm_provider
    if pref == "none":
        return None
    if pref == "anthropic":
        return "anthropic" if settings.anthropic_api_key else None
    if pref == "openai":
        return "openai" if settings.openai_api_key else None
    if settings.anthropic_api_key:
        return "anthropic"
    if settings.openai_api_key:
        return "openai"
    return None


def model_for(provider: str, settings: Settings) -> str:
    if settings.llm_model:
        return settings.llm_model
    return DEFAULT_ANTHROPIC_MODEL if provider == "anthropic" else DEFAULT_OPENAI_MODEL


async def generate_copy(facts: PreviewFacts, profession: Profession, settings: Settings, *,
                        client: httpx.AsyncClient | None = None) -> SiteCopy:
    """Copy for ``facts``: validated LLM copy when a provider is configured, else deterministic.

    Never raises for provider problems; a rejected or failed LLM call yields the deterministic copy
    with ``rejected`` explaining why.
    """
    if facts.profession.key != profession.key:
        facts = replace(facts, profession=profession)
    provider = choose_provider(settings)
    if provider is None:
        return deterministic_copy(facts)
    model = model_for(provider, settings)
    catalog = service_catalog(profession)
    try:
        reservation = await spend.reserve(provider, "copywriting", LLM_CALL_RESERVE_USD)
    except spend.BudgetExceeded as exc:
        log.info("copywriter %s skipped: %s", provider, exc)
        return deterministic_copy(facts, rejected=(f"{provider}: today's paid budget is spent",))
    own_client = client is None
    http = client or httpx.AsyncClient(timeout=max(settings.http_timeout_s, LLM_TIMEOUT_S))
    failure: BaseException | None = None  # how the call ended, for the reservation
    try:
        user = build_user_message(facts, catalog)
        if provider == "anthropic":
            raw = await _call_anthropic(http, settings.anthropic_api_key or "", model, user)
        else:
            raw = await _call_openai(http, settings.openai_api_key or "", model, user)
        copy = parse_copy(raw, source=f"{provider}:{model}")
    except CopywriterError as exc:
        log.info("copywriter %s fell back to template: %s", provider, exc)
        return deterministic_copy(facts, rejected=(f"{provider}: {exc}",))
    except httpx.HTTPError as exc:
        failure = exc
        log.info("copywriter %s fell back to template: %s", provider, type(exc).__name__)
        return deterministic_copy(facts, rejected=(f"{provider}: {type(exc).__name__}",))
    except (TypeError, ValueError, KeyError, AttributeError, IndexError) as exc:
        # A response shape nobody anticipated (proxy, gateway, API change): never fail the build over it.
        log.info("copywriter %s fell back to template: unexpected response (%s)", provider, type(exc).__name__)
        return deterministic_copy(facts, rejected=(f"{provider}: unexpected response ({type(exc).__name__})",))
    except BaseException as exc:  # cancelled mid-call: it may have reached the provider
        failure = exc
        raise
    finally:
        if own_client:
            await http.aclose()
        if reservation is not None:  # an answer, even a useless one, is billed; a request never sent is not
            await reservation.finish_after(failure)
    problems = validate_copy(copy, facts, catalog)
    if problems:
        log.info("copywriter %s output rejected (%d problems)", provider, len(problems))
        return deterministic_copy(facts, rejected=tuple(f"{provider}: {p}" for p in problems[:20]))
    return copy


def build_user_message(facts: PreviewFacts, catalog: tuple[ServiceItem, ...]) -> str:
    data: dict[str, Any] = {
        "business_name": facts.name,
        "profession": facts.profession.label,
        "city": facts.city,
        "region": facts.region,
        "street": facts.street,
        "postcode": facts.postcode,
        "phone": facts.phone_display,
        "email": facts.email,
        "listed_hours": list(facts.hours),
        "draft_services": [{"name": s.name, "description": s.description} for s in catalog],
    }
    return json.dumps({k: v for k, v in data.items() if v not in (None, "")}, ensure_ascii=False, indent=1)


def parse_copy(raw: str, *, source: str) -> SiteCopy:
    """Parse the model's JSON text into :class:`SiteCopy` (shape errors raise CopywriterError)."""
    try:
        data = json.loads(raw)
    except ValueError:
        raise CopywriterError("output is not valid JSON") from None
    if not isinstance(data, dict):
        raise CopywriterError("output is not a JSON object")
    try:
        services = tuple(ServiceItem(_s(i["name"]), _s(i["description"])) for i in _list(data["services"]))
        faqs = tuple(FaqItem(_s(i["question"]), _s(i["answer"])) for i in _list(data["faqs"]))
        return SiteCopy(headline=_s(data["headline"]), subheadline=_s(data["subheadline"]), about=_s(data["about"]),
                        services=services, faqs=faqs, source=source)
    except (KeyError, TypeError) as exc:
        raise CopywriterError(f"output does not match the schema ({type(exc).__name__})") from None


def _s(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("expected a string")
    return " ".join(value.split())


def _list(value: object) -> list[Mapping[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(i, Mapping) for i in value):
        raise TypeError("expected a list of objects")
    return value


async def _call_anthropic(http: httpx.AsyncClient, api_key: str, model: str, user: str) -> str:
    """POST /v1/messages with JSON-schema output; returns the text of the reply."""
    body: dict[str, Any] = {
        "model": model,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "system": SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": user}],
        "output_config": {"format": {"type": "json_schema", "schema": COPY_SCHEMA}},
    }
    headers = {"x-api-key": api_key, "anthropic-version": ANTHROPIC_VERSION, "content-type": "application/json"}
    if model in _ANTHROPIC_FALLBACK_MODELS:
        # Current models: moderate effort for short copy, and server-side fallback on a refusal.
        body["output_config"]["effort"] = "medium"
        body["fallbacks"] = "default"
        headers["anthropic-beta"] = ANTHROPIC_FALLBACK_BETA
    resp = await http.post(ANTHROPIC_URL, json=body, headers=headers, timeout=LLM_TIMEOUT_S)
    if resp.status_code != 200:
        raise CopywriterError(f"HTTP {resp.status_code}{_error_type(resp)}")
    data = _json(resp)
    stop = data.get("stop_reason")
    if stop in ("refusal", "max_tokens"):
        raise CopywriterError(f"stop_reason {stop}")
    blocks = data.get("content")
    if not isinstance(blocks, list):
        raise CopywriterError("response has no content")
    texts = [b.get("text") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
    if not all(isinstance(t, str) for t in texts):
        raise CopywriterError("response has a malformed text block")
    text = "".join(t for t in texts if isinstance(t, str))
    if not text.strip():
        raise CopywriterError("response has no text")
    return text


async def _call_openai(http: httpx.AsyncClient, api_key: str, model: str, user: str) -> str:
    """POST /v1/responses with a strict json_schema text format; returns the output text."""
    body: dict[str, Any] = {
        "model": model,
        "instructions": SYSTEM_PROMPT,
        "input": user,
        "text": {"format": {"type": "json_schema", "name": "site_copy", "schema": COPY_SCHEMA, "strict": True}},
        "max_output_tokens": MAX_OUTPUT_TOKENS,
        "store": False,
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    resp = await http.post(OPENAI_URL, json=body, headers=headers, timeout=LLM_TIMEOUT_S)
    if resp.status_code != 200:
        raise CopywriterError(f"HTTP {resp.status_code}{_error_type(resp)}")
    data = _json(resp)
    if data.get("status") != "completed":
        raise CopywriterError(f"status {data.get('status')!s:.20}")
    parts: list[str] = []
    for item in data.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for content in item.get("content") or []:
            if not isinstance(content, dict):
                continue
            if content.get("type") == "refusal":
                raise CopywriterError("refusal")
            if content.get("type") == "output_text":
                value = content.get("text")
                if not isinstance(value, str):
                    raise CopywriterError("response has a malformed output_text block")
                parts.append(value)
    text = "".join(parts)
    if not text.strip():
        raise CopywriterError("response has no output text")
    return text


def _json(resp: httpx.Response) -> dict[str, Any]:
    try:
        data = resp.json()
    except ValueError:
        raise CopywriterError("response is not JSON") from None
    if not isinstance(data, dict):
        raise CopywriterError("response is not a JSON object")
    return data


def _error_type(resp: httpx.Response) -> str:
    """The provider's error type, if any (never the message body, which may echo input)."""
    try:
        data = resp.json()
    except ValueError:
        return ""
    err = data.get("error") if isinstance(data, dict) else None
    kind = err.get("type") if isinstance(err, dict) else None
    return f" ({kind})" if isinstance(kind, str) and kind.replace("_", "").isalnum() else ""

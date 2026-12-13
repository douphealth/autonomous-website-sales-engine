"""Phase 4: LLM copywriter adapters (Anthropic, OpenAI) with validation and fallback, fully offline."""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import httpx
import pytest

from tests.app.factories import make_campaign, make_lead
from wse.app import professions
from wse.app.previews import (
    PreviewFacts,
    SiteCopy,
    choose_provider,
    deterministic_copy,
    facts_from_lead,
    generate_copy,
    scan_text,
    service_catalog,
    validate_copy,
)
from wse.app.previews.copywriter import (
    ANTHROPIC_FALLBACK_BETA,
    ANTHROPIC_URL,
    ANTHROPIC_VERSION,
    COPY_SCHEMA,
    DEFAULT_ANTHROPIC_MODEL,
    DEFAULT_OPENAI_MODEL,
    OPENAI_URL,
    parse_copy,
)
from wse.app.settings import Settings

#: These call paid providers directly, so they need the spend scope production code always opens.
pytestmark = pytest.mark.usefixtures("paid_scope")

ANTHROPIC_KEY = "sk-ant-test-0000000000"
OPENAI_KEY = "sk-openai-test-0000000000"
Handler = Callable[[httpx.Request], httpx.Response]


def plumber_facts(**over: Any) -> PreviewFacts:
    values: dict[str, Any] = {"name": "Example Plumbing 1", "profession": "plumber",
                              "provenance": {"opening_hours": "Mo-Fr 08:00-17:00"}}
    values.update(over)
    return facts_from_lead(make_lead(make_campaign(), i=1, **values))


def good_copy(facts: PreviewFacts) -> dict[str, Any]:
    catalog = service_catalog(facts.profession)
    return {
        "headline": "Plumbing help in Exampleville, OH",
        "subheadline": f"Call {facts.name} at (614) 555-0101 about drains, water heaters and leaks.",
        "about": f"{facts.name} is a plumber in Exampleville. Describe the job on the phone and arrange a visit.",
        "services": [{"name": catalog[0].name, "description": "Clearing blocked sink, tub and main drains."},
                     {"name": catalog[1].name, "description": "Repair or replacement of water heaters."}],
        # Clock times from the listed hours may be rephrased ("08:00" as "8:00 AM"); bare digits may not.
        "faqs": [{"question": "When is it open?", "answer": "Listed hours are Monday to Friday, 8:00 AM to 5:00 PM."}],
    }


def anthropic_reply(payload: dict[str, Any] | str, *, stop: str = "end_turn") -> dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return {"id": "msg_test", "type": "message", "role": "assistant", "model": DEFAULT_ANTHROPIC_MODEL,
            "content": [{"type": "thinking", "thinking": "", "signature": "x"}, {"type": "text", "text": text}],
            "stop_reason": stop, "usage": {"input_tokens": 10, "output_tokens": 10}}


def openai_reply(payload: dict[str, Any], *, refusal: bool = False) -> dict[str, Any]:
    content = ({"type": "refusal", "refusal": "no"} if refusal
               else {"type": "output_text", "text": json.dumps(payload), "annotations": []})
    return {"id": "resp_test", "object": "response", "status": "completed", "model": DEFAULT_OPENAI_MODEL,
            "output": [{"type": "reasoning", "id": "rs_1", "summary": []},
                       {"type": "message", "id": "msg_1", "status": "completed", "role": "assistant",
                        "content": [content]}]}


class Recorder:
    def __init__(self, respond: Callable[[httpx.Request], httpx.Response]) -> None:
        self.requests: list[httpx.Request] = []
        self._respond = respond

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._respond(request)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


def refuse_network(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"unexpected network call to {request.url}")


@pytest.fixture
def anthropic_settings(settings: Settings) -> Settings:
    return replace(settings, anthropic_api_key=ANTHROPIC_KEY)


@pytest.fixture
def openai_settings(settings: Settings) -> Settings:
    return replace(settings, openai_api_key=OPENAI_KEY)


# ------------------------------------------------------------------------------------ provider choice


def test_provider_choice(settings: Settings) -> None:
    assert choose_provider(settings) is None
    both = replace(settings, anthropic_api_key=ANTHROPIC_KEY, openai_api_key=OPENAI_KEY)
    assert choose_provider(both) == "anthropic"
    assert choose_provider(replace(settings, openai_api_key=OPENAI_KEY)) == "openai"
    assert choose_provider(replace(both, llm_provider="openai")) == "openai"
    assert choose_provider(replace(both, llm_provider="none")) is None
    assert choose_provider(replace(settings, llm_provider="anthropic", openai_api_key=OPENAI_KEY)) is None


async def test_no_key_means_deterministic_copy_and_no_network(settings: Settings) -> None:
    facts = plumber_facts()
    rec = Recorder(refuse_network)
    async with rec.client() as client:
        copy = await generate_copy(facts, facts.profession, settings, client=client)
    assert copy == deterministic_copy(facts)
    assert rec.requests == []


# -------------------------------------------------------------------------------------------- Anthropic


async def test_anthropic_request_shape_and_accepted_output(anthropic_settings: Settings) -> None:
    facts = plumber_facts()
    rec = Recorder(lambda r: httpx.Response(200, json=anthropic_reply(good_copy(facts))))
    async with rec.client() as client:
        copy = await generate_copy(facts, facts.profession, anthropic_settings, client=client)
    assert copy.source == f"anthropic:{DEFAULT_ANTHROPIC_MODEL}" and copy.rejected == ()
    assert copy.headline == "Plumbing help in Exampleville, OH"
    assert [s.name for s in copy.services] == [s.name for s in service_catalog(facts.profession)[:2]]

    (request,) = rec.requests
    assert request.method == "POST" and str(request.url) == ANTHROPIC_URL
    assert request.headers["x-api-key"] == ANTHROPIC_KEY
    assert request.headers["anthropic-version"] == ANTHROPIC_VERSION == "2026-10-21"
    assert request.headers["anthropic-beta"] == ANTHROPIC_FALLBACK_BETA == "server-side-fallback-2026-07-01"
    body = json.loads(request.content)
    assert body["model"] == "claude-sonnet-5-5"
    assert body["output_config"] == {"format": {"type": "json_schema", "schema": COPY_SCHEMA}, "effort": "medium"}
    assert body["fallbacks"] == "default"
    assert body["max_tokens"] >= 4000
    for removed in ("temperature", "top_p", "top_k", "thinking"):
        assert removed not in body
    assert isinstance(body["system"], str) and "Never state or imply" in body["system"]
    (message,) = body["messages"]
    assert message["role"] == "user"
    facts_sent = json.loads(message["content"])
    assert facts_sent["business_name"] == "Example Plumbing 1"
    assert facts_sent["phone"] == "(614) 555-0101"
    assert facts_sent["listed_hours"] == ["Mon–Fri: 08:00 – 17:00"]
    assert [s["name"] for s in facts_sent["draft_services"]] == [s.name for s in service_catalog(facts.profession)]


async def test_llm_model_override_skips_model_specific_options(anthropic_settings: Settings) -> None:
    facts = plumber_facts()
    rec = Recorder(lambda r: httpx.Response(200, json=anthropic_reply(good_copy(facts))))
    s = replace(anthropic_settings, llm_model="claude-haiku-4-5")
    async with rec.client() as client:
        copy = await generate_copy(facts, facts.profession, s, client=client)
    assert copy.source == "anthropic:claude-haiku-4-5"
    body = json.loads(rec.requests[0].content)
    assert body["model"] == "claude-haiku-4-5"
    assert "fallbacks" not in body and "effort" not in body["output_config"]
    assert "anthropic-beta" not in rec.requests[0].headers


@pytest.mark.parametrize("field, value, reason", [
    ("about", "Licensed and insured plumbers serving Exampleville since 1998.", "Licensed"),
    ("headline", "Exampleville's best plumber", "best"),
    ("subheadline", "Over 500 happy customers and 5-star reviews.", "number '500'"),
    ("about", "Free estimates and 24/7 emergency service.", "Free estimates"),
    ("about", "Drain cleaning from $99.", "$9"),
    ("headline", "Family-owned plumbing in Exampleville", "Family-owned"),
    ("about", "Visit www.example-plumbing.invalid for coupons.", "www."),
    ("about", "Twenty years of plumbing in Exampleville.", "Twenty years"),
    ("headline", "Plumbing <script>alert(1)</script>", "markup"),
])
async def test_anthropic_output_with_invented_claim_falls_back(anthropic_settings: Settings, field: str,
                                                               value: str, reason: str) -> None:
    facts = plumber_facts()
    payload = good_copy(facts)
    payload[field] = value
    rec = Recorder(lambda r: httpx.Response(200, json=anthropic_reply(payload)))
    async with rec.client() as client:
        copy = await generate_copy(facts, facts.profession, anthropic_settings, client=client)
    assert copy.source == "template"
    assert copy.headline == deterministic_copy(facts).headline
    assert any(reason in r for r in copy.rejected), copy.rejected
    assert all(r.startswith("anthropic: ") for r in copy.rejected)


async def test_anthropic_invented_service_falls_back(anthropic_settings: Settings) -> None:
    facts = plumber_facts()
    payload = good_copy(facts)
    payload["services"].append({"name": "Gas line installation", "description": "Installing gas lines."})
    rec = Recorder(lambda r: httpx.Response(200, json=anthropic_reply(payload)))
    async with rec.client() as client:
        copy = await generate_copy(facts, facts.profession, anthropic_settings, client=client)
    assert copy.source == "template"
    assert any("service not in the draft list" in r for r in copy.rejected)


@pytest.mark.parametrize("respond, reason", [
    (lambda r: httpx.Response(200, json=anthropic_reply("{}", stop="refusal")), "stop_reason refusal"),
    (lambda r: httpx.Response(200, json=anthropic_reply("{\"headline\": ", stop="max_tokens")),
     "stop_reason max_tokens"),
    (lambda r: httpx.Response(200, json=anthropic_reply("not json")), "not valid JSON"),
    (lambda r: httpx.Response(200, json=anthropic_reply({"headline": "x"})), "does not match the schema"),
    (lambda r: httpx.Response(529, json={"type": "error", "error": {"type": "overloaded_error",
                                                                     "message": "Overloaded"}}),
     "HTTP 529 (overloaded_error)"),
    (lambda r: httpx.Response(401, text="<html>nope</html>"), "HTTP 401"),
])
async def test_anthropic_failures_fall_back(anthropic_settings: Settings, respond: Handler, reason: str) -> None:
    facts = plumber_facts()
    async with Recorder(respond).client() as client:
        copy = await generate_copy(facts, facts.profession, anthropic_settings, client=client)
    assert copy.source == "template"
    assert copy.rejected and reason in copy.rejected[0]


async def test_network_error_falls_back(anthropic_settings: Settings) -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    facts = plumber_facts()
    async with Recorder(broken).client() as client:
        copy = await generate_copy(facts, facts.profession, anthropic_settings, client=client)
    assert copy.source == "template" and copy.rejected == ("anthropic: ConnectError",)


async def test_api_key_never_logged_or_reported(anthropic_settings: Settings, caplog: pytest.LogCaptureFixture) -> None:
    facts = plumber_facts()
    payload = good_copy(facts)
    payload["about"] = f"Insured. {ANTHROPIC_KEY}"
    caplog.set_level(logging.DEBUG)
    async with Recorder(lambda r: httpx.Response(200, json=anthropic_reply(payload))).client() as client:
        copy = await generate_copy(facts, facts.profession, anthropic_settings, client=client)
    assert copy.source == "template"
    assert ANTHROPIC_KEY not in caplog.text
    assert "Example Plumbing" not in caplog.text


# ---------------------------------------------------------------------------------------------- OpenAI


async def test_openai_request_shape_and_accepted_output(openai_settings: Settings) -> None:
    facts = plumber_facts()
    rec = Recorder(lambda r: httpx.Response(200, json=openai_reply(good_copy(facts))))
    async with rec.client() as client:
        copy = await generate_copy(facts, facts.profession, openai_settings, client=client)
    assert copy.source == f"openai:{DEFAULT_OPENAI_MODEL}" and copy.rejected == ()
    (request,) = rec.requests
    assert request.method == "POST" and str(request.url) == OPENAI_URL
    assert request.headers["authorization"] == f"Bearer {OPENAI_KEY}"
    body = json.loads(request.content)
    assert body["model"] == DEFAULT_OPENAI_MODEL
    assert body["text"] == {"format": {"type": "json_schema", "name": "site_copy", "schema": COPY_SCHEMA,
                                       "strict": True}}
    assert body["store"] is False
    assert "Never state or imply" in body["instructions"]
    assert json.loads(body["input"])["business_name"] == "Example Plumbing 1"


async def test_openai_refusal_and_incomplete_fall_back(openai_settings: Settings) -> None:
    facts = plumber_facts()
    async with Recorder(lambda r: httpx.Response(200, json=openai_reply({}, refusal=True))).client() as client:
        copy = await generate_copy(facts, facts.profession, openai_settings, client=client)
    assert copy.source == "template" and copy.rejected == ("openai: refusal",)
    incomplete = {**openai_reply(good_copy(facts)), "status": "incomplete"}
    async with Recorder(lambda r: httpx.Response(200, json=incomplete)).client() as client:
        copy = await generate_copy(facts, facts.profession, openai_settings, client=client)
    assert copy.source == "template" and "status incomplete" in copy.rejected[0]


async def test_openai_invented_claim_falls_back(openai_settings: Settings) -> None:
    facts = plumber_facts()
    payload = good_copy(facts)
    payload["faqs"] = [{"question": "Are you insured?", "answer": "Yes, fully insured and bonded."}]
    async with Recorder(lambda r: httpx.Response(200, json=openai_reply(payload))).client() as client:
        copy = await generate_copy(facts, facts.profession, openai_settings, client=client)
    assert copy.source == "template"
    assert any("insured" in r for r in copy.rejected)


# ---------------------------------------------------------------------------------------- validation


@pytest.mark.parametrize("text", [
    "Rated 5 stars by locals", "A guarantee on every job", "Same-day service", "Certified technicians",
    "Affordable prices", "Trusted by Exampleville", "Experienced crew", "Over a decade in business",
    "Fresh homemade pasta", "Walk-ins welcome", "Award-winning service", "Call 614-555-0199",
])
def test_scan_flags_unsupported_claims(text: str) -> None:
    assert scan_text(text, plumber_facts()), text


@pytest.mark.parametrize("text", [
    "Call Example Plumbing 1 at (614) 555-0101.", "Visit 100 Example St, Exampleville, OH 43215.",
    "Open Mon–Fri: 08:00 – 17:00.", "Email owner1@example-plumbing.invalid to ask a question.",
    "Drain cleaning and water heaters in Exampleville.",
])
def test_scan_allows_verified_facts(text: str) -> None:
    assert scan_text(text, plumber_facts()) == []


def test_fact_strings_with_claim_words_are_not_claims() -> None:
    facts = plumber_facts(name="24/7 Best Locksmith LLC", profession="locksmith")
    assert scan_text("Call 24/7 Best Locksmith LLC about lockouts.", facts) == []
    assert scan_text("The best locksmith in town.", facts)


def test_validate_copy_rejects_shape_problems() -> None:
    facts = plumber_facts()
    base = deterministic_copy(facts)
    catalog = service_catalog(facts.profession)
    assert validate_copy(replace(base, headline=""), facts, catalog) == ["empty headline"]
    assert "headline longer than 90 characters" in validate_copy(replace(base, headline="Plumbing " * 12), facts,
                                                                 catalog)
    dup = replace(base, services=(catalog[0], catalog[0]))
    assert any(p.startswith("duplicate service") for p in validate_copy(dup, facts, catalog))
    assert "no services" in validate_copy(replace(base, services=()), facts, catalog)
    many = replace(base, faqs=base.faqs * 3)
    assert "more than 6 FAQs" in validate_copy(many, facts, catalog)


def test_parse_copy_normalizes_whitespace() -> None:
    raw = json.dumps({"headline": " A \n B ", "subheadline": "s", "about": "a", "services": [], "faqs": []})
    copy = parse_copy(raw, source="x:y")
    assert isinstance(copy, SiteCopy) and copy.headline == "A B" and copy.source == "x:y"


# ------------------------------------------------------------------------- review regressions (claims)

#: Claim words a short region code used to cut apart (the code was blanked as a raw substring).
REGION_CASES = [
    ("IN", "Fully insured. Financing available. Serving you since the start, top rating.",
     ("insured", "Financing", "since", "rating")),
    ("AR", "Award-winning, years of experience, a warranty and a guarantee.",
     ("Award", "years", "warranty", "guarantee")),
    ("OR", "Affordable work.", ("Affordable",)),
    ("ME", "Emergency call-outs welcome.", ("Emergency", "welcome")),
    ("CO", "Competitive rates, coupons and discounts.", ("Competitive", "coupons", "discounts")),
    ("AL", "Quality professional work.", ("Quality", "professional")),
    ("MI", "Minimum fuss, maximum satisfaction.", ("satisfaction",)),
    ("ON", "Always on time.", ("on time", "Always")),
]


@pytest.mark.parametrize("region, text, words", REGION_CASES)
def test_short_region_codes_do_not_hide_claims(region: str, text: str, words: tuple[str, ...]) -> None:
    facts = plumber_facts(region=region)
    found = " ".join(scan_text(text, facts))
    for word in words:
        assert word in found, (region, word, found)
    # The region still counts as a verified fact inside "City, Region" and the address line.
    assert scan_text(f"Plumbing help in Exampleville, {region}.", facts) == []
    assert scan_text(f"Visit 100 Example St, Exampleville, {region} 43215.", facts) == []


def test_fact_strings_never_hold_a_bare_region_code() -> None:
    for over in ({}, {"city": None}, {"city": None, "street": None, "postcode": None}):
        facts = plumber_facts(region="ON", **over)
        assert "ON" not in facts.fact_strings(), over
        assert "claim 'on time'" in scan_text("Always on time.", facts), over
    facts = plumber_facts(region="ON")
    assert {"Exampleville, ON", "ON 43215", "100 Example St, Exampleville, ON 43215"} <= set(facts.fact_strings())


@pytest.mark.parametrize("region", ["IN", "AR", "OR", "ME", "CO"])
async def test_llm_claims_rejected_for_every_region(region: str, anthropic_settings: Settings) -> None:
    facts = plumber_facts(region=region)
    payload = good_copy(facts)
    payload["subheadline"] = ("Fully insured, award-winning and affordable plumbing in Exampleville. "
                              "Emergency service with competitive rates.")
    async with Recorder(lambda r: httpx.Response(200, json=anthropic_reply(payload))).client() as client:
        copy = await generate_copy(facts, facts.profession, anthropic_settings, client=client)
    assert copy.source == "template", region
    rejected = " ".join(copy.rejected)
    for word in ("insured", "award", "affordable", "Emergency", "competitive"):
        assert word in rejected, (region, word)


@pytest.mark.parametrize("text, number", [
    ("A crew of 12 technicians and 8 vans.", "12"),
    ("A crew of 12 technicians and 8 vans.", "8"),
    ("Over 100 homes re-piped in Exampleville.", "100"),  # 100 is the street number, not a count
    ("Most calls answered in 9 minutes.", "9"),  # 9 occurs in the listed hours only as 09:00
    ("Serving Exampleville since 17 seasons.", "17"),
    ("Over 43215 jobs done.", "43215"),  # the postcode on its own is not a verified fact
    ("Call 614-555-0199 today.", "0199"),
])
def test_digits_from_facts_are_not_allowed_in_other_contexts(text: str, number: str) -> None:
    facts = plumber_facts(provenance={"opening_hours": "Mo-Fr 08:00-17:00; Sa 09:00-12:00"})
    assert f"number '{number}'" in scan_text(text, facts)


@pytest.mark.parametrize("text", [
    "Call for a no-cost estimate.", "No call-out fee and upfront flat rates.",
    "Technicians arrive within the hour, every day of the week.", "Owner-operated.", "Fully stocked vans.",
    "We accept all major credit cards.", "Serving all of Franklin County.",
    "Serving the suburbs and nearby towns.", "Our team responds right away.", "Payment plans and financing.",
    "A crew you can count on.", "Free inspection with every visit.", "Open seven days.",
    "Same-day appointments, no waiting.", "Implants and veneers.", "Hassle-free service.",
])
def test_scan_flags_common_invented_claims(text: str) -> None:
    assert scan_text(text, plumber_facts()), text


@pytest.mark.parametrize("text", [
    "Call 614-555-0101 to describe the job.",  # the listed phone in another format
    "Call +1 614 555 0101.",
    "Open Monday to Friday, 8:00 AM to 5:00 PM, and Saturday 9 am to 12:00.",  # listed days and times
    "Listed hours: Mon–Fri: 08:00 – 17:00; Sat: 09:00 – 12:00.",
    "Free preview made for Example Plumbing 1.",
    "Unofficial free preview made for Example Plumbing 1 by a web designer. "
    "Not created or endorsed by Example Plumbing 1.",
])
def test_scan_allows_rephrased_listed_phone_days_and_times(text: str) -> None:
    facts = plumber_facts(provenance={"opening_hours": "Mo-Fr 08:00-17:00; Sa 09:00-12:00"})
    assert scan_text(text, facts) == [], text


@pytest.mark.parametrize("text, finding", [
    ("Open Sundays.", "day 'Sundays'"),
    ("Open Saturday mornings.", "day 'Saturday'"),
    ("Open from 7:00 AM.", "number '7'"),
    ("Closes at 6 pm.", "number '6'"),
])
def test_scan_flags_days_and_times_not_in_the_listed_hours(text: str, finding: str) -> None:
    facts = plumber_facts(provenance={"opening_hours": "Mo-Fr 08:00-17:00"})
    assert finding in scan_text(text, facts)
    assert "day 'Monday'" in scan_text("Open Monday.", plumber_facts(provenance={}))
    assert "day 'weekdays'" in scan_text("Open weekdays.", plumber_facts(provenance={}))


async def test_reviewer_example_llm_copy_with_invented_offers_falls_back(anthropic_settings: Settings) -> None:
    facts = plumber_facts()
    payload = good_copy(facts)
    payload["subheadline"] = f"Call {facts.name} at (614) 555-0101 for a no-cost estimate. No call-out fee."
    payload["about"] = (f"{facts.name} is owner-operated. Fully stocked vans mean technicians arrive within the "
                        "hour every day of the week.")
    async with Recorder(lambda r: httpx.Response(200, json=anthropic_reply(payload))).client() as client:
        copy = await generate_copy(facts, facts.profession, anthropic_settings, client=client)
    assert copy.source == "template"
    rejected = " ".join(copy.rejected)
    for word in ("no-cost", "call-out", "owner", "stocked", "within the hour", "every day"):
        assert word in rejected, word


# ----------------------------------------------------------------- review regressions (provider shapes)


async def test_anthropic_text_block_without_a_string_falls_back(anthropic_settings: Settings) -> None:
    facts = plumber_facts()
    reply = {"stop_reason": "end_turn", "content": [{"type": "text", "text": None}]}
    async with Recorder(lambda r: httpx.Response(200, json=reply)).client() as client:
        copy = await generate_copy(facts, facts.profession, anthropic_settings, client=client)
    assert copy.source == "template"
    assert copy.rejected == ("anthropic: response has a malformed text block",)


async def test_openai_output_text_without_a_string_falls_back(openai_settings: Settings) -> None:
    facts = plumber_facts()
    reply = openai_reply(good_copy(facts))
    reply["output"][1]["content"] = [{"type": "output_text", "text": None}]
    async with Recorder(lambda r: httpx.Response(200, json=reply)).client() as client:
        copy = await generate_copy(facts, facts.profession, openai_settings, client=client)
    assert copy.source == "template"
    assert copy.rejected == ("openai: response has a malformed output_text block",)


async def test_unexpected_provider_shape_never_raises(anthropic_settings: Settings,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    from wse.app.previews import copywriter as cw

    async def broken(*args: Any, **kwargs: Any) -> str:
        raise TypeError("sequence item 0: expected str instance, NoneType found")

    monkeypatch.setattr(cw, "_call_anthropic", broken)
    facts = plumber_facts()
    async with Recorder(refuse_network).client() as client:
        copy = await generate_copy(facts, facts.profession, anthropic_settings, client=client)
    assert copy == deterministic_copy(facts, rejected=("anthropic: unexpected response (TypeError)",))


@pytest.mark.parametrize("key", professions.KEYS)
async def test_llm_copy_for_every_profession_can_pass(key: str, anthropic_settings: Settings) -> None:
    facts = facts_from_lead(make_lead(make_campaign(), i=1, profession=key, category=key))
    catalog = service_catalog(facts.profession)
    payload = {"headline": f"{facts.profession.label} in Exampleville, OH",
               "subheadline": f"Contact {facts.name} in Exampleville.",
               "about": f"{facts.name} is in Exampleville, OH. Call (614) 555-0101.",
               "services": [{"name": s.name, "description": s.description} for s in catalog[:3]],
               "faqs": []}
    async with Recorder(lambda r: httpx.Response(200, json=anthropic_reply(payload))).client() as client:
        copy = await generate_copy(facts, facts.profession, anthropic_settings, client=client)
    assert copy.source.startswith("anthropic:"), copy.rejected

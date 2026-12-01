"""Fill an empty scratch database with a small fictional demo, to look at the dashboard in a browser.

    DATABASE_URL=sqlite+aiosqlite:///<scratch dir>/demo.sqlite3 WSE_DATA_DIR=<scratch dir> WSE_DOTENV= \\
        python -m tests.app.ui_demo_seed

Every business is fictional ("Example ..." names, 555-01xx phones, .invalid emails) and every campaign is finished
or failed, so an app started on this database has nothing to run and contacts no provider. It refuses a database
inside the repository's data/ directory and a database that already has campaigns. Prints counts only.
"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.engine import make_url

from tests.app.factories import make_campaign, make_lead
from wse.app import db
from wse.app.models import (
    BusinessLead,
    Campaign,
    CampaignStatus,
    Channel,
    ConversionEvent,
    ConversionKind,
    LeadTransition,
    OutreachMessage,
    OutreachStatus,
    PreviewSite,
    WebsiteStatus,
    utcnow,
)
from wse.app.pipeline import ensure_schema
from wse.app.settings import get_settings
from wse.app.states import LeadState

REPO_DATA = (Path(__file__).resolve().parents[2] / "data").resolve()

PAGE = ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>{name}</title></head>"
        "<body style=\"font-family:system-ui;margin:0\"><header style=\"padding:48px 24px;background:#1e3a8a;"
        "color:#fff\"><h1>{name}</h1><p>Fictional demo preview for the dashboard.</p></header>"
        "<main style=\"padding:24px\"><p>Call (555) 010-0100.</p></main></body></html>")

PATH = [LeadState.DISCOVERED, LeadState.VERIFYING, LeadState.ACTIVE_NO_SITE, LeadState.PREVIEW_BUILT,
        LeadState.ENRICHED, LeadState.OUTREACH_QUEUED, LeadState.PITCHED, LeadState.REPLIED, LeadState.CLOSED]


def _transitions(lead: BusinessLead, final: LeadState, start: datetime) -> list[LeadTransition]:
    """The moves from DISCOVERED to ``final`` (DISQUALIFIED from VERIFYING), a few hours to days apart."""
    rows: list[LeadTransition] = []
    steps = [LeadState.DISCOVERED, LeadState.VERIFYING, LeadState.DISQUALIFIED] if final == LeadState.DISQUALIFIED \
        else PATH[:PATH.index(final) + 1]
    at = start
    previous: LeadState | None = None
    for i, step in enumerate(steps):
        at = at + timedelta(hours=1 + 2 * i)  # at most about 3.5 days from the first to the last move
        rows.append(LeadTransition(lead_id=lead.id, from_state=previous, to_state=step,
                                   reason_code="HAS_WEBSITE" if step == LeadState.DISQUALIFIED else None,
                                   detail={"fixture": True}, at=at))
        previous = step
    lead.state_changed_at = at
    return rows


def _require_scratch_sqlite(database_url: str) -> None:
    """Refuse anything but a SQLite file outside the repository's data/ directory."""
    url = make_url(database_url)
    if not url.get_backend_name().startswith("sqlite") or not url.database:
        raise SystemExit("ui_demo_seed: use a scratch SQLite DATABASE_URL")
    target = Path(url.database).resolve()
    if target == REPO_DATA or REPO_DATA in target.parents:
        raise SystemExit("ui_demo_seed: refusing a database inside the repository's data/ directory")


async def seed() -> dict[str, int]:
    settings = get_settings()
    _require_scratch_sqlite(settings.database_url)
    engine = db.create_engine_for(settings)
    await ensure_schema(settings, engine=engine)
    factory = db.session_factory(engine=engine)
    now = utcnow()
    counts = {"campaigns": 0, "leads": 0, "messages": 0, "conversions": 0}
    async with factory() as s:
        if await s.scalar(select(func.count()).select_from(Campaign)):
            raise SystemExit("ui_demo_seed: the database already has campaigns")
        plans: list[tuple[dict[str, Any], int]] = [
            ({"name": "Exampleville, OH · Plumbers", "profession": "plumber", "status": CampaignStatus.COMPLETED,
              "limits": {"max_leads": 60, "_autopilot": True}, "created_at": now - timedelta(days=26)}, 24),
            ({"name": "Sampletown, TX · Dentists", "profession": "dentist", "region_query": "Sampletown, TX",
              "region_label": "Sampletown, Texas (fixture)", "status": CampaignStatus.COMPLETED,
              "limits": {"max_leads": 40}, "created_at": now - timedelta(days=12)}, 14),
            ({"name": "Demo City, CO · Roofers", "profession": "roofer", "region_query": "Demo City, CO",
              "region_label": None, "status": CampaignStatus.FAILED,
              "error": "The region could not be found (fixture).", "limits": {"max_leads": 30, "_autopilot": True},
              "created_at": now - timedelta(days=2)}, 0),
        ]
        number = 0
        for over, size in plans:
            created = over["created_at"]
            campaign = make_campaign(started_at=created + timedelta(minutes=1),
                                     finished_at=created + timedelta(hours=2), **over)
            s.add(campaign)
            await s.flush()
            counts["campaigns"] += 1
            for j in range(size):
                number += 1
                kind = j % 8
                final = {0: LeadState.DISQUALIFIED, 1: LeadState.ACTIVE_NO_SITE, 2: LeadState.PREVIEW_BUILT,
                         3: LeadState.ENRICHED, 4: LeadState.OUTREACH_QUEUED, 5: LeadState.PITCHED,
                         6: LeadState.REPLIED, 7: LeadState.CLOSED}[kind]
                trade = "Dental" if campaign.profession == "dentist" else "Plumbing"
                lead = make_lead(campaign, number, name=f"Example {trade} {number}", state=final,
                                 profession=campaign.profession,
                                 website_status=WebsiteStatus.VERIFIED_SITE if kind == 0 else WebsiteStatus.NO_SITE,
                                 reason_code="HAS_WEBSITE" if kind == 0 else None,
                                 confidence_score=55 + (number * 7) % 45, commercial_score=35 + (number * 11) % 60,
                                 email=None if number % 5 == 0 else f"owner{number}@example-business.invalid")
                s.add(lead)
                await s.flush()
                counts["leads"] += 1
                start = now - timedelta(days=(number * 3) % 22 + 4, hours=number % 7)
                s.add_all(_transitions(lead, final, start))
                if kind >= 2:
                    s.add(PreviewSite(lead_id=lead.id, slug=lead.slug, version=1, template="home_service",
                                      files={"index.html": PAGE.format(name=lead.name)}, qa_passed=True,
                                      qa_report={"checks": 12, "failed": 0}))
                if kind in (4, 5, 6, 7):
                    if lead.email:
                        status = OutreachStatus.QUEUED if kind == 4 else OutreachStatus.SENT_DRY_RUN
                        if number % 9 == 0:
                            status = OutreachStatus.FAILED
                        s.add(OutreachMessage(
                            lead_id=lead.id, campaign_id=campaign.id, channel=Channel.EMAIL, to_address=lead.email,
                            subject=f"A website for {lead.name}", body="Hello! We built a preview website for you "
                            "(fictional demo text).", variant="intro", touch=1, status=status,
                            dry_run=status != OutreachStatus.FAILED, idempotency_key=f"{lead.id}:email:1",
                            error="delivery unknown: the provider timed out (fixture)"
                            if status == OutreachStatus.FAILED else None,
                            sent_at=None if status == OutreachStatus.QUEUED else start + timedelta(days=1),
                            scheduled_at=start + timedelta(days=1)))
                    else:
                        s.add(OutreachMessage(
                            lead_id=lead.id, campaign_id=campaign.id, channel=Channel.CALL, to_address=lead.phone or "",
                            subject=f"Call {lead.name}", body="Hi, this is the fixture caller. We built a free "
                            "preview website for your business...", variant="call_script", touch=1,
                            status=OutreachStatus.QUEUED, dry_run=number % 2 == 0,
                            idempotency_key=f"{lead.id}:call:1", scheduled_at=now - timedelta(hours=2)))
                    counts["messages"] += 1
                if kind in (6, 7):
                    s.add(ConversionEvent(lead_id=lead.id, campaign_id=campaign.id, kind=ConversionKind.REPLY,
                                          source="reply_webhook", intent="interested",
                                          external_id=f"fixture-reply-{lead.id}", payload={},
                                          created_at=start + timedelta(days=2)))
                    counts["conversions"] += 1
                if kind == 7:
                    s.add(ConversionEvent(lead_id=lead.id, campaign_id=campaign.id, kind=ConversionKind.PAYMENT,
                                          source="stripe", external_id=f"fixture-payment-{lead.id}",
                                          payload={"amount_total": 49900, "currency": "usd", "livemode": False},
                                          created_at=start + timedelta(days=3)))
                    counts["conversions"] += 1
        await s.commit()
    await engine.dispose()
    return counts


def main() -> None:
    counts = asyncio.run(seed())
    sys.stdout.write(" ".join(f"{k}={v}" for k, v in counts.items()) + "\n")


if __name__ == "__main__":
    main()

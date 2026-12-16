"""Build, check and store a preview version for a lead, and move the lead's state.

``build_preview`` is the database-facing entry point (the pipeline job and the API call it). It
renders with :func:`~wse.app.previews.render.render_preview`, runs :func:`~wse.app.previews.qa.run_qa`
and stores a new :class:`~wse.app.models.PreviewSite` version whether or not QA passed. Then:

* QA passed, lead ACTIVE_NO_SITE or PREVIEW_BUILT: ``transition(... PREVIEW_BUILT, PREVIEW_OK)``
  (PREVIEW_BUILT -> PREVIEW_BUILT is the rebuild self-loop);
* QA passed, lead already further along (ENRICHED ... REPLIED): the new version is stored and the
  state is left alone (a later rebuild, e.g. after an edit);
* QA failed: the state is left alone and the report carries ``reason_code: PREVIEW_QA_FAILED``; for an
  ACTIVE_NO_SITE or PREVIEW_BUILT lead that has not moved since it was loaded, the lead's
  ``reason_code`` also becomes PREVIEW_QA_FAILED (later states keep their outreach reason code).

Leads that are not yet verified (DISCOVERED, VERIFYING) or are terminal (DISQUALIFIED, CLOSED) are
refused with ValueError before anything is generated. A lead that any suppression covers (its id, email,
email domain, phone or website domain; see :mod:`wse.app.previews.suppression`) is refused with
:class:`SuppressedLeadError` and moved to DISQUALIFIED (SUPPRESSED), as outreach does. The caller commits.
"""
from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import release_connection
from ..models import BusinessLead, PreviewSite, SuppressionKind, utcnow
from ..settings import Settings
from ..states import LeadState, ReasonCode, transition
from .content import palette_for
from .copywriter import Copywriter, generate_copy
from .facts import facts_from_lead
from .qa import run_qa
from .render import claim_url_for, maker_name, offer_summary, preview_url, render_preview
from .suppression import suppression_kind

log = logging.getLogger("wse.app.previews")


class SuppressedLeadError(ValueError):
    """``build_preview`` refused a lead that a suppression covers; nothing was rendered or stored.

    ``kind`` is the matching suppression kind. ``disqualified`` says whether the lead's move to
    DISQUALIFIED (reason SUPPRESSED) was made; that move is pending in the session and persists only if
    the caller commits. Retrying cannot succeed (a job should treat this as permanent).
    """

    def __init__(self, kind: SuppressionKind, *, disqualified: bool) -> None:
        super().__init__(f"lead is suppressed ({kind.value}); no preview is built")
        self.kind = kind
        self.disqualified = disqualified

#: States in which a successful build moves the lead to PREVIEW_BUILT.
BUILDABLE = frozenset({LeadState.ACTIVE_NO_SITE, LeadState.PREVIEW_BUILT})
#: Later states: a rebuild stores a new version without a state change.
REBUILD_ONLY = frozenset({LeadState.ENRICHED, LeadState.OUTREACH_QUEUED, LeadState.PITCHED, LeadState.REPLIED})


async def build_preview(session: AsyncSession, lead: BusinessLead, settings: Settings, *,
                        copywriter: Copywriter | None = None, claim_url: str | None = None) -> PreviewSite:
    """Render, QA and store the next preview version for ``lead``; see the module docstring.

    ``copywriter(facts, profession, settings)`` defaults to :func:`generate_copy` (deterministic
    unless an LLM key is configured). Does not commit.
    """
    state = LeadState(lead.state)
    if state not in BUILDABLE | REBUILD_ONLY:
        raise ValueError(f"cannot build a preview for a lead in state {state}")
    kind = await suppression_kind(session, lead)
    if kind is not None:
        moved = await transition(session, lead, LeadState.DISQUALIFIED, ReasonCode.SUPPRESSED,
                                 detail={"suppression": kind.value, "stage": "preview"})
        log.info("preview refused: lead suppressed (%s)", kind.value)
        raise SuppressedLeadError(kind, disqualified=moved)
    seen_changed_at = lead.state_changed_at
    facts = facts_from_lead(lead)
    write = copywriter or generate_copy
    await release_connection(session)  # AI copy may take seconds: no pooled connection held meanwhile
    copy = await write(facts, facts.profession, settings)
    claim = claim_url_for(facts.slug, settings, claim_url)
    canonical = preview_url(facts.slug, settings)
    files = render_preview(facts, settings, copy=copy, claim_url=claim)
    report: dict[str, Any] = run_qa(files, facts, palette=palette_for(facts.profession), claim_url=claim,
                                    canonical=canonical, maker=maker_name(settings),
                                    offer=offer_summary(settings))
    report["copy"] = {"source": copy.source, "rejected": list(copy.rejected)}
    report["claim_url"] = claim
    report["profession"] = facts.profession.key

    if report["passed"] and state in BUILDABLE:
        moved = await transition(session, lead, LeadState.PREVIEW_BUILT, ReasonCode.PREVIEW_OK,
                                 detail={"template": facts.family.value, "copy_source": copy.source})
        report["state_change"] = "PREVIEW_BUILT" if moved else "lost_race"
    elif report["passed"]:
        report["state_change"] = "none"
    else:
        # A lead already past PREVIEW_BUILT keeps its outreach reason code; the report records the failure.
        recorded = state in BUILDABLE and await _record_qa_failure(session, lead, seen_changed_at)
        report["state_change"] = "none"
        report["reason_code"] = ReasonCode.PREVIEW_QA_FAILED.value
        report["lead_reason_recorded"] = recorded

    preview = await _store(session, lead.id, facts.slug, facts.family.value, files, copy.source, report)
    log.info("preview built: family=%s qa=%s copy=%s state_change=%s", facts.family.value,
             "passed" if report["passed"] else "failed", copy.source.split(":", 1)[0], report["state_change"])
    return preview


async def _record_qa_failure(session: AsyncSession, lead: BusinessLead, seen: Any) -> bool:
    """Set reason_code=PREVIEW_QA_FAILED unless the lead moved since it was loaded."""
    stmt = (update(BusinessLead)
            .where(BusinessLead.id == lead.id, BusinessLead.state_changed_at == seen)
            .values(reason_code=ReasonCode.PREVIEW_QA_FAILED.value)
            .execution_options(synchronize_session=False))
    result = await session.execute(stmt)
    await session.refresh(lead, attribute_names=["reason_code", "updated_at"])
    return bool(getattr(result, "rowcount", 0) == 1)


async def _store(session: AsyncSession, lead_id: str, slug: str, template: str, files: dict[str, str],
                 copy_source: str, report: dict[str, Any]) -> PreviewSite:
    """Insert the next version number for the lead.

    The lead row is written first (``updated_at``), which takes its row lock (PostgreSQL) or the write
    lock (SQLite) until the caller commits. Concurrent builds of the same lead therefore number their
    versions one after the other instead of colliding on the (lead_id, version) unique key.
    """
    await session.execute(update(BusinessLead).where(BusinessLead.id == lead_id).values(updated_at=utcnow())
                          .execution_options(synchronize_session=False))
    current = await session.scalar(select(func.max(PreviewSite.version)).where(PreviewSite.lead_id == lead_id))
    preview = PreviewSite(lead_id=lead_id, slug=slug, version=(current or 0) + 1, template=template,
                          files=dict(files), copy_source=copy_source[:64], qa_passed=bool(report["passed"]),
                          qa_report=report)
    session.add(preview)
    await session.flush()
    return preview

"""Lead state machine: allowed transitions, reason codes and an atomic compare-and-set transition.

Every move goes through :func:`transition`, which issues
``UPDATE ... WHERE id = :id AND state = :from AND state_changed_at = :seen``. ``state_changed_at`` strictly
increases with every move, so it doubles as the row version: two workers holding the same snapshot can
never both move the lead, self-loops (VERIFYING retry, PREVIEW_BUILT rebuild, PITCHED follow-up)
included. Each move records a :class:`~wse.app.models.LeadTransition` row and stamps
``state_changed_at``/``reason_code``. The caller owns the transaction: commit (or roll back) promptly
afterwards, because the row stays write-locked until then.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from .models import BusinessLead


class LeadState(StrEnum):
    DISCOVERED = "DISCOVERED"
    VERIFYING = "VERIFYING"
    ACTIVE_NO_SITE = "ACTIVE_NO_SITE"
    DISQUALIFIED = "DISQUALIFIED"
    PREVIEW_BUILT = "PREVIEW_BUILT"
    ENRICHED = "ENRICHED"
    OUTREACH_QUEUED = "OUTREACH_QUEUED"
    PITCHED = "PITCHED"
    REPLIED = "REPLIED"
    CLOSED = "CLOSED"


class ReasonCode(StrEnum):
    """Why a lead moved. Stored on the lead (latest) and on every transition row."""

    # discovery and liveness
    DISCOVERED = "DISCOVERED"
    LIVENESS_OK = "LIVENESS_OK"
    CLOSED_PERMANENTLY = "CLOSED_PERMANENTLY"
    CLOSED_TEMPORARILY = "CLOSED_TEMPORARILY"
    INACTIVE_SOURCE = "INACTIVE_SOURCE"
    # website verification
    HAS_WEBSITE = "HAS_WEBSITE"
    WEBSITE_BROKEN = "WEBSITE_BROKEN"
    WEBSITE_PARKED = "WEBSITE_PARKED"
    SOCIAL_ONLY = "SOCIAL_ONLY"
    NO_WEBSITE_EVIDENCE = "NO_WEBSITE_EVIDENCE"
    #: The business's own site is outdated (wse.app.verify.quality): a redesign candidate, not a "no website" claim.
    WEBSITE_OUTDATED = "WEBSITE_OUTDATED"
    UNRESOLVED = "UNRESOLVED"
    LOW_CONFIDENCE = "LOW_CONFIDENCE"
    CHAIN_OR_FRANCHISE = "CHAIN_OR_FRANCHISE"
    DUPLICATE = "DUPLICATE"
    RETRY_TRANSIENT = "RETRY_TRANSIENT"
    # previews and enrichment
    PREVIEW_OK = "PREVIEW_OK"
    PREVIEW_QA_FAILED = "PREVIEW_QA_FAILED"
    CONTACT_FOUND = "CONTACT_FOUND"
    NO_CONTACT = "NO_CONTACT"
    # outreach and sales
    QUEUED = "QUEUED"
    SENT = "SENT"
    SENT_DRY_RUN = "SENT_DRY_RUN"
    FOLLOW_UP = "FOLLOW_UP"
    SUPPRESSED = "SUPPRESSED"
    OPTED_OUT = "OPTED_OUT"
    BOUNCED = "BOUNCED"
    REPLY_INTERESTED = "REPLY_INTERESTED"
    REPLY_QUESTIONS = "REPLY_QUESTIONS"
    PAID = "PAID"
    # operator actions
    MANUAL = "MANUAL"
    #: The owner's own test business (wse.app.selftest): its website check is skipped, not performed.
    SELF_TEST = "SELF_TEST"


_S = LeadState
#: Allowed moves. Self-loops: VERIFYING (retry), PREVIEW_BUILT (rebuild), PITCHED (follow-up).
ALLOWED: Mapping[LeadState, frozenset[LeadState]] = MappingProxyType({
    _S.DISCOVERED: frozenset({_S.VERIFYING, _S.DISQUALIFIED}),
    _S.VERIFYING: frozenset({_S.VERIFYING, _S.ACTIVE_NO_SITE, _S.DISQUALIFIED}),
    _S.ACTIVE_NO_SITE: frozenset({_S.PREVIEW_BUILT, _S.DISQUALIFIED}),
    _S.PREVIEW_BUILT: frozenset({_S.PREVIEW_BUILT, _S.ENRICHED, _S.DISQUALIFIED}),
    _S.ENRICHED: frozenset({_S.OUTREACH_QUEUED, _S.DISQUALIFIED}),
    _S.OUTREACH_QUEUED: frozenset({_S.PITCHED, _S.DISQUALIFIED}),
    _S.PITCHED: frozenset({_S.PITCHED, _S.REPLIED, _S.CLOSED, _S.DISQUALIFIED}),
    _S.REPLIED: frozenset({_S.PITCHED, _S.CLOSED, _S.DISQUALIFIED}),
    _S.CLOSED: frozenset(),
    _S.DISQUALIFIED: frozenset(),
})
TERMINAL: frozenset[LeadState] = frozenset(s for s, targets in ALLOWED.items() if not targets)
SELF_LOOPS: frozenset[LeadState] = frozenset(s for s, targets in ALLOWED.items() if s in targets)

#: Verdicts that only say the checks could not settle the website question: never an opt-out, a website or a closure.
UNSETTLED_REASONS: frozenset[ReasonCode] = frozenset({ReasonCode.LOW_CONFIDENCE, ReasonCode.UNRESOLVED})

#: Columns ``transition(values=...)`` may set alongside the state change.
_PROTECTED_COLUMNS = frozenset({"id", "campaign_id", "state", "state_changed_at", "reason_code", "retry_count",
                                "created_at", "updated_at"})


class InvalidTransition(Exception):
    """Raised for a move that :data:`ALLOWED` does not permit."""

    def __init__(self, from_state: LeadState, to_state: LeadState) -> None:
        super().__init__(f"transition {from_state} -> {to_state} is not allowed")
        self.from_state = from_state
        self.to_state = to_state


def can_transition(from_state: LeadState | str, to_state: LeadState | str) -> bool:
    return LeadState(to_state) in ALLOWED[LeadState(from_state)]


def is_terminal(state: LeadState | str) -> bool:
    return LeadState(state) in TERMINAL


def utcnow() -> datetime:
    return datetime.now(UTC)


async def transition(
    session: AsyncSession,
    lead: BusinessLead,
    to: LeadState | str,
    reason: ReasonCode | str,
    *,
    detail: Mapping[str, Any] | None = None,
    expected_from: LeadState | str | None = None,
    values: Mapping[str, Any] | None = None,
) -> bool:
    """Move ``lead`` to ``to`` atomically; return True if this call made the move.

    ``expected_from`` (default: the lead's loaded state) is the state the row must still be in. The
    move also requires that the row has not moved since ``lead`` was loaded (its ``state_changed_at``
    still equals the loaded one), so a stale snapshot loses even for a self-loop. An expired lead
    (for example after a rollback) is reloaded first, and that reload is the snapshot.

    Returns False without raising when another writer moved the lead first (the compare-and-set
    lost) or deleted it, and also, without writing, when ``to`` equals the current state and that
    state has no self-loop (idempotent repeat). Raises :class:`InvalidTransition` for a move
    :data:`ALLOWED` forbids and ``ValueError`` for an unknown state/reason or a protected column in
    ``values``.

    ``VERIFYING -> VERIFYING`` increments ``retry_count``; leaving VERIFYING resets it to 0.
    ``values`` sets extra lead columns in the same UPDATE (for example ``website_status``,
    ``confidence_score`` or ``next_attempt_at``). The lead must belong to ``session``; it is
    refreshed from the database afterwards whether or not the move happened, except when its row no
    longer exists: then it is expunged from the session (detached; loaded attributes stay readable).
    Does not commit.
    """
    from sqlalchemy import inspect as sa_inspect

    to_state = LeadState(to)
    reason_code = ReasonCode(reason)
    extra = _checked_values(values)

    insp = sa_inspect(lead)
    if insp.session is not session.sync_session:
        raise ValueError("transition() needs a lead that belongs to the given session")
    if insp.pending:  # a lead added in this session but not yet flushed has no row (or id) to update
        await session.flush()
    if insp.identity is None:
        raise ValueError("transition() needs a persistent lead")
    lead_id = insp.identity[0]  # readable even when the object is expired (after commit/rollback)
    unloaded = insp.unloaded & {"state", "state_changed_at"}
    # Expired attributes cannot lazy-load under asyncio.
    if unloaded and not await _reload(session, lead, lead_id, sorted(unloaded)):
        return False  # the row is gone
    from_state = LeadState(expected_from if expected_from is not None else lead.state)

    allowed = ALLOWED[from_state]
    if to_state not in allowed:
        if to_state == from_state:
            return False  # already there and no self-loop: idempotent no-op
        raise InvalidTransition(from_state, to_state)
    return await _move(session, lead, lead_id, from_state, to_state, reason_code, extra, detail)


async def settle_by_owner(session: AsyncSession, lead: BusinessLead, to: LeadState, reason: ReasonCode, *,
                          detail: Mapping[str, Any] | None = None, values: Mapping[str, Any] | None = None) -> bool:
    """The one move out of DISQUALIFIED, which :data:`ALLOWED` keeps terminal for all automatic work: the owner
    looked up a business whose website question the checks left open (:data:`UNSETTLED_REASONS`, nothing else) and
    answers it. ``to``: ACTIVE_NO_SITE (no website) or DISQUALIFIED (it has one). The same compare-and-set as
    :func:`transition`, whose rules for ``lead``, ``values`` and the result apply."""
    if to not in (LeadState.ACTIVE_NO_SITE, LeadState.DISQUALIFIED):
        raise InvalidTransition(LeadState.DISQUALIFIED, to)
    if lead.state != LeadState.DISQUALIFIED or lead.reason_code not in {r.value for r in UNSETTLED_REASONS}:
        return False
    return await _move(session, lead, lead.id, LeadState.DISQUALIFIED, to, reason, _checked_values(values), detail,
                       from_reason=str(lead.reason_code))


def _checked_values(values: Mapping[str, Any] | None) -> dict[str, Any]:
    from .models import BusinessLead

    extra = dict(values or {})
    bad = sorted(set(extra) & _PROTECTED_COLUMNS)
    unknown = sorted(set(extra) - set(BusinessLead.__table__.columns.keys()))
    if bad or unknown:
        raise ValueError(f"transition(values=...) cannot set {', '.join(bad + unknown)}")
    return extra


async def _move(session: AsyncSession, lead: BusinessLead, lead_id: Any, from_state: LeadState, to_state: LeadState,
                reason_code: ReasonCode, extra: Mapping[str, Any], detail: Mapping[str, Any] | None, *,
                from_reason: str | None = None) -> bool:
    """The compare-and-set itself: the row must still be in ``from_state`` (with ``from_reason``, when given)."""
    from sqlalchemy import update
    from sqlalchemy.engine import CursorResult

    from .models import BusinessLead, LeadTransition

    # ``seen`` is the row version this decision was based on. The new stamp is strictly after it, even
    # when the clock is coarse (about 15 ms on some Windows builds), so the version always changes and
    # ordering a lead's history by LeadTransition.at is exact.
    seen = lead.state_changed_at  # NOT NULL column
    now = utcnow()
    if now <= seen:
        now = seen + timedelta(microseconds=1)
    updates: dict[str, Any] = {**extra, "state": to_state, "state_changed_at": now, "reason_code": reason_code,
                               "updated_at": now}
    if from_state == LeadState.VERIFYING:
        updates["retry_count"] = BusinessLead.retry_count + 1 if to_state == LeadState.VERIFYING else 0

    stmt = (
        update(BusinessLead)
        .where(BusinessLead.id == lead_id, BusinessLead.state == from_state, BusinessLead.state_changed_at == seen)
        .values(**updates)
        .execution_options(synchronize_session=False)
    )
    if from_reason is not None:
        stmt = stmt.where(BusinessLead.reason_code == from_reason)
    result = cast("CursorResult[Any]", await session.execute(stmt))
    won = result.rowcount == 1
    if won:
        session.add(LeadTransition(lead_id=lead_id, from_state=from_state, to_state=to_state,
                                   reason_code=reason_code, detail=dict(detail or {}), at=now))
        await session.flush()
    if not await _reload(session, lead, lead_id):
        return False
    return won


async def _reload(session: AsyncSession, lead: BusinessLead, lead_id: Any,
                  attribute_names: list[str] | None = None) -> bool:
    """Refresh ``lead``; when its row no longer exists, expunge it and return False."""
    from sqlalchemy import select
    from sqlalchemy.exc import InvalidRequestError

    from .models import BusinessLead

    try:
        await session.refresh(lead, attribute_names=attribute_names)
    except InvalidRequestError:
        if await session.scalar(select(BusinessLead.id).where(BusinessLead.id == lead_id)) is not None:
            raise  # the row exists: some other problem
        session.expunge(lead)
        return False
    return True

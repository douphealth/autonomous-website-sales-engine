"""Liveness gate: is a discovered business still operating and independent?

Rules, in order (the first that applies decides):

1. Closed. Google's ``businessStatus`` is the most current signal, so when any Google record of the
   business has a status, Google statuses alone decide closure (``CLOSED_PERMANENTLY`` /
   ``CLOSED_TEMPORARILY``; ``OPERATIONAL`` overrides an older closure elsewhere). Otherwise any source
   saying closed decides (Overture ``operating_status`` ``permanently_closed`` / ``temporarily_closed``).
   -> ``CLOSED_PERMANENTLY`` / ``CLOSED_TEMPORARILY``.
2. Inactive in a source: OSM lifecycle tags (``disused:``, ``abandoned:``, ``was:`` ... on the profession
   tag, or ``disused=yes``), unless Google says OPERATIONAL. -> ``INACTIVE_SOURCE``.
3. Chain or franchise: a brand on the Overture or OSM record, or a name from the engine's national
   franchise list (:func:`wse.scoring.is_franchise`, :data:`wse.config.FRANCHISE_NAMES`).
   -> ``CHAIN_OR_FRANCHISE``.

Missing data never disqualifies: no status, no address, no phone or no website all pass.

The verdict's ``detail`` is stored on the lead's transition row. Evidence from a transient source
(Google, :data:`~wse.app.discovery.base.TRANSIENT_SOURCES`) names only the source and its place id,
because Google Maps Platform terms allow storing nothing else; the reason code carries the verdict.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from wse.scoring import is_franchise

from .discovery.base import INACTIVE, OPEN, PERMANENTLY_CLOSED, TEMPORARILY_CLOSED, RawBusiness
from .discovery.merge import MergedBusiness
from .states import ReasonCode


@dataclass(frozen=True, slots=True)
class LivenessResult:
    ok: bool
    reason_code: ReasonCode | None = None
    detail: dict[str, Any] = field(default_factory=dict)


def _members(business: RawBusiness | MergedBusiness | Sequence[RawBusiness]) -> tuple[RawBusiness, ...]:
    if isinstance(business, MergedBusiness):
        return business.members
    if isinstance(business, RawBusiness):
        return (business,)
    return tuple(business)


def _evidence(member: RawBusiness, **extra: Any) -> dict[str, Any]:
    if member.transient:  # only the id of a transient source may be stored
        return {"source": member.source, "source_id": member.source_id}
    raw_status = member.provenance.get("raw_status")
    out: dict[str, Any] = {"source": member.source, "source_id": member.source_id,
                           "status": member.operating_status}
    if raw_status:
        out["provider_status"] = raw_status
    out.update(extra)
    return out


def assess(business: RawBusiness | MergedBusiness | Sequence[RawBusiness]) -> LivenessResult:
    """Apply the gate to one source record or to every record of a merged business."""
    members = _members(business)
    statuses = {m.ref: m.operating_status for m in members if m.operating_status and not m.transient}
    google = [m for m in members if m.source == "google" and m.operating_status]
    deciders = google or list(members)
    google_open = any(m.operating_status == OPEN for m in google)

    for status, reason in ((PERMANENTLY_CLOSED, ReasonCode.CLOSED_PERMANENTLY),
                           (TEMPORARILY_CLOSED, ReasonCode.CLOSED_TEMPORARILY)):
        closed = [m for m in deciders if m.operating_status == status]
        if closed:
            return LivenessResult(False, reason, {"rule": "closed", "evidence": [_evidence(m) for m in closed]})

    if not google_open:
        inactive = [m for m in members if m.operating_status == INACTIVE or m.provenance.get("lifecycle")]
        if inactive:
            return LivenessResult(False, ReasonCode.INACTIVE_SOURCE, {
                "rule": "inactive_source",
                "evidence": [_evidence(m, lifecycle=list(m.provenance.get("lifecycle") or ())) for m in inactive]})

    branded = [m for m in members if m.provenance.get("brand") or m.provenance.get("brand_wikidata")]
    if branded:
        evidence = [_evidence(m, brand=m.provenance.get("brand"), brand_wikidata=m.provenance.get("brand_wikidata"))
                    for m in branded]
        return LivenessResult(False, ReasonCode.CHAIN_OR_FRANCHISE, {"rule": "brand", "evidence": evidence})
    franchised = [m for m in members if is_franchise(m.name)]
    if franchised:
        return LivenessResult(False, ReasonCode.CHAIN_OR_FRANCHISE, {
            "rule": "franchise_name", "evidence": [_evidence(m) for m in franchised]})

    detail: dict[str, Any] = {"rule": "pass", "sources": sorted({m.source for m in members})}
    if statuses:
        detail["statuses"] = dict(sorted(statuses.items()))
    if google_open and any(m.operating_status in (PERMANENTLY_CLOSED, TEMPORARILY_CLOSED, INACTIVE)
                           for m in members if m.source != "google"):
        detail["overridden_by_google"] = True
    return LivenessResult(True, None, detail)


__all__ = ["LivenessResult", "assess"]

"""Phase 3: high-throughput async website-absence verification.

Entry point: :func:`verify_lead` (``service.py``). Building blocks:

* ``net.py``: SSRF-safe async HTTP on httpx + aiodns with global HTTP/DNS semaphores, retries and
  definitive-versus-transient outcome classes.
* ``sites.py``: home-page probes classified with the engine's first-party identity check; listed URL
  classification (empty, social, directory, parked, broken, live first-party).
* ``candidates.py``: name/city-derived candidate domains (engine generator plus the local Common Crawl
  index when present), resolved concurrently and probed.
* ``search.py``: optional Serper/Brave verification (only with a key), cost recorded per call.
* ``scoring.py``: the decision, ``confidence_score`` and ``commercial_score`` formulas.
"""
from __future__ import annotations

from .net import (
    AiodnsResolver,
    DnsAnswer,
    DnsStatus,
    FetchClass,
    FetchResult,
    GuardedResolver,
    LoopbackTestHook,
    Resolver,
    SafeHttpClient,
    is_public_address,
)
from .scoring import Decision, Target, absence_confidence, commercial_score, decide
from .search import BraveSearch, SearchProvider, SerperSearch, search_from_settings
from .service import VerifyOutcome, aclose_shared, shared, verify_lead
from .sites import BusinessFacts, ListedKind, SiteProbe, Verdict, probe_site

__all__ = [
    "AiodnsResolver", "BraveSearch", "BusinessFacts", "Decision", "DnsAnswer", "DnsStatus", "FetchClass",
    "FetchResult", "GuardedResolver", "ListedKind", "LoopbackTestHook", "Resolver", "SafeHttpClient", "SearchProvider",
    "SerperSearch", "SiteProbe", "Target", "Verdict", "VerifyOutcome", "absence_confidence", "aclose_shared",
    "commercial_score", "decide", "is_public_address", "probe_site", "search_from_settings", "shared", "verify_lead",
]

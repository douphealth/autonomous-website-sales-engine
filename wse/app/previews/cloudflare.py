"""Export stored previews to a Cloudflare Worker + Workers KV (``scripts/deploy_preview_cf.py``).

The plan, in order:

1. find the KV namespace by title, or create it;
2. bulk-write every file of the latest QA-passed version of each publishable lead as
   ``<slug>/<path>`` (chunks of at most 10,000 pairs and well under the 100 MB request limit);
3. upload ``cf-worker/worker.js`` as an ES module Worker with the namespace bound as ``PREVIEWS``;
4. optionally enable the ``workers.dev`` route and/or attach a custom domain (``preview.<domain>``);
5. optionally prune KV keys that no longer belong to a publishable preview (a disqualified or
   suppressed lead disappears from the host on the next deploy);
6. with a custom domain, verify the public page's content and noindex before recording its published_url.

What is publishable:

* the lead is not DISQUALIFIED and no suppression covers it: not its lead id, email, email domain,
  phone or website domain (:mod:`wse.app.previews.suppression`), so an opt-out recorded in one
  campaign also keeps the same business's preview from another campaign off the host;
* the page works on the public host (:func:`publish_problem`): its claim-bar link and canonical URL
  are ``https://`` URLs on a public host name (not ``localhost``, a private address or a reserved
  name such as ``.test``), and with ``--hostname`` the canonical is exactly
  ``https://<hostname>/<slug>/``. Previews are stored with the URLs of the settings they were built
  with (``PUBLIC_BASE_URL``, ``PREVIEW_BASE_URL``, ``STRIPE_PAYMENT_LINK``, ``CAL_BOOKING_URL``), and
  the defaults point at ``http://localhost:8000``. A live run refuses while any selected preview is
  blocked (rebuild it with public settings), unless ``--skip-blocked`` leaves those previews out.

Nothing is sent while either ``--dry-run`` is given or the DRY_RUN setting is true (its default): the
database is read and the plan printed. Publishing needs DRY_RUN=false. Credentials come from settings
(CLOUDFLARE_API_TOKEN, CLOUDFLARE_ACCOUNT_ID); the token needs Workers Scripts:Edit and Workers KV
Storage:Edit (plus Workers Routes/zone access for a custom domain). Output is aggregate counts only:
slugs are derived from business names and are not printed.

Cloudflare REST API (https://developers.cloudflare.com/api/), all under
``https://api.cloudflare.com/client/v4/accounts/{account_id}``:

* ``GET  /storage/kv/namespaces?page=&per_page=`` (resources/kv/subresources/namespaces/methods/list)
* ``POST /storage/kv/namespaces`` ``{"title"}`` (.../namespaces/methods/create)
* ``PUT  /storage/kv/namespaces/{id}/bulk`` ``[{"key","value","metadata"}]`` (.../namespaces/methods/bulk_update)
* ``GET  /storage/kv/namespaces/{id}/keys?cursor=&limit=`` (.../namespaces/subresources/keys/methods/list)
* ``POST /storage/kv/namespaces/{id}/bulk/delete`` ``["key", ...]`` (.../namespaces/methods/bulk_delete)
* ``PUT  /workers/scripts/{name}`` multipart: ``metadata`` JSON (``main_module``, ``compatibility_date``,
  ``bindings: [{"type": "kv_namespace", "name", "namespace_id"}]``) and the module part with content
  type ``application/javascript+module`` (resources/workers/subresources/scripts/methods/update)
* ``POST /workers/scripts/{name}/subdomain`` ``{"enabled": true}`` (.../scripts/subresources/subdomain/methods/create)
* ``PUT  /workers/domains`` ``{"hostname", "service", "zone_id" | "zone_name"}``
  (resources/workers/subresources/domains/methods/update)
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import ipaddress
import json
import os
import re
import sys
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from wse import config

from ..models import BusinessLead, PreviewSite
from ..settings import Settings
from ..states import LeadState
from ..verify.net import FetchResult, SafeHttpClient
from .qa import page_urls
from .suppression import lead_keys, matching_keys, with_siblings

API_BASE = "https://api.cloudflare.com/client/v4"
WORKER_PATH = config.ROOT / "cf-worker" / "worker.js"
WORKER_MODULE = "worker.js"
KV_BINDING = "PREVIEWS"
DEFAULT_SCRIPT = "wse-previews"
DEFAULT_NAMESPACE = "wse-previews"
COMPATIBILITY_DATE = "2026-11-01"
MAX_BULK_KEYS = 10_000
MAX_BULK_BYTES = 50 * 1024 * 1024
MAX_KEY_BYTES = 512
#: Every published file expires this long after its last upload (Cloudflare deletes it), so a preview nobody
#: re-publishes never stays public for ever. Regression: uploads set no expiry and the worker served any key.
PREVIEW_TTL_DAYS = 60
PREVIEW_TTL_S = PREVIEW_TTL_DAYS * 24 * 3600
#: Leads whose previews are never published.
UNPUBLISHED_STATES = frozenset({LeadState.DISQUALIFIED})
#: Host names that never resolve publicly (RFC 2606, RFC 6761, RFC 6762, RFC 8375) or are used only
#: inside private networks; a link to one of these is broken for every recipient.
NON_PUBLIC_SUFFIXES = ("localhost", "local", "test", "example", "invalid", "internal", "intranet", "lan",
                       "home", "corp", "private", "home.arpa")
_HOSTNAME = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


class CloudflareError(RuntimeError):
    """A Cloudflare API call failed or a live run was refused (message never holds the token or slugs)."""


@dataclass(frozen=True, slots=True)
class PreviewExport:
    preview_id: str
    lead_id: str
    slug: str
    version: int
    files: dict[str, str]


@dataclass
class DeployOptions:
    script_name: str = DEFAULT_SCRIPT
    namespace_title: str = DEFAULT_NAMESPACE
    hostname: str | None = None
    zone_id: str | None = None
    zone_name: str | None = None
    workers_dev: bool = False
    prune: bool = True
    slugs: tuple[str, ...] = ()
    #: Plan only. A run is also a dry run while ``settings.dry_run`` is true.
    dry_run: bool = False
    #: Leave out previews whose URLs do not work on the public host instead of refusing the run.
    skip_blocked: bool = False
    compatibility_date: str = COMPATIBILITY_DATE
    worker_path: Path = field(default=WORKER_PATH)


async def load_previews(session: AsyncSession, *, slugs: Sequence[str] = ()) -> list[PreviewExport]:
    """The latest QA-passed version per lead, skipping DISQUALIFIED leads and any lead a suppression covers."""
    exports, _suppressed = await _load(session, slugs)
    return exports


async def _load(session: AsyncSession, slugs: Sequence[str]) -> tuple[list[PreviewExport], int]:
    latest = (select(PreviewSite.lead_id, func.max(PreviewSite.version).label("version"))
              .where(PreviewSite.qa_passed.is_(True)).group_by(PreviewSite.lead_id).subquery())
    stmt = (select(PreviewSite, BusinessLead.email, BusinessLead.phone, BusinessLead.listed_website)
            .join(latest, and_(PreviewSite.lead_id == latest.c.lead_id, PreviewSite.version == latest.c.version))
            .join(BusinessLead, BusinessLead.id == PreviewSite.lead_id)
            .where(BusinessLead.state.not_in(list(UNPUBLISHED_STATES)))
            .order_by(PreviewSite.slug))
    if slugs:
        stmt = stmt.where(PreviewSite.slug.in_(list(slugs)))
    rows = (await session.execute(stmt)).all()
    keys = await with_siblings(session, {row[0].lead_id: lead_keys(lead_id=row[0].lead_id, email=row[1],
                                                                    phone=row[2], website=row[3])
                                         for row in rows})
    hits = await matching_keys(session, frozenset().union(*keys.values())) if keys else set()
    exports: list[PreviewExport] = []
    suppressed = 0
    for row in rows:
        preview: PreviewSite = row[0]
        if keys[preview.lead_id] & hits:
            suppressed += 1
            continue
        exports.append(PreviewExport(preview_id=preview.id, lead_id=preview.lead_id, slug=preview.slug,
                                     version=preview.version, files=dict(preview.files)))
    return exports, suppressed


def is_public_https(url: str) -> bool:
    """True for an ``https://`` URL whose host can be reached by anyone (not local, private or reserved)."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".").lower()
    except ValueError:
        return False
    if parts.scheme != "https" or parts.username or parts.password or not host:
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        pass
    if "." not in host:
        return False
    return not any(host == s or host.endswith("." + s) for s in NON_PUBLIC_SUFFIXES)


def normalize_hostname(hostname: str) -> str:
    """A bare public host name ("preview.example.com"); raises ValueError for anything else."""
    host = hostname.strip().lower().rstrip(".")
    if not _HOSTNAME.match(host) or not is_public_https(f"https://{host}/"):
        raise ValueError("--hostname must be a public host name such as preview.example.com")
    return host


UNOFFICIAL_TITLE = "<title>Unofficial preview: "


def has_unofficial_label(html: object) -> bool:
    """True when a stored page carries the current unofficial-preview labelling. Regression: previews built before the
    label existed said only "Free preview made for X" and kept being served (and published) until rebuilt."""
    return isinstance(html, str) and UNOFFICIAL_TITLE in html


def publish_problem(export: PreviewExport, hostname: str | None) -> str | None:
    """Why ``export`` would be broken on the public host (a short code), or None when it can be published."""
    html = export.files.get("index.html")
    if not isinstance(html, str):
        return "no_index_html"
    if not has_unofficial_label(html):
        return "old_label_rebuild_needed"
    canonical, claim = page_urls(html)
    if claim is None or not is_public_https(claim):
        return "claim_url_not_public"
    if canonical is None or not is_public_https(canonical):
        return "canonical_not_public"
    if hostname and canonical != f"https://{hostname}/{quote(export.slug, safe='')}/":
        return "canonical_not_on_hostname"
    return None


def content_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def kv_entries(previews: Sequence[PreviewExport]) -> list[dict[str, Any]]:
    """KV bulk-write items: key ``<slug>/<path>``, the file as a UTF-8 string, small metadata (its version and
    content hash, so a later deploy can skip a file Cloudflare already holds: :func:`changed_entries`)."""
    out: list[dict[str, Any]] = []
    for p in previews:
        for path, content in sorted(p.files.items()):
            key = f"{p.slug}/{path.lstrip('/')}"
            if len(key.encode("utf-8")) > MAX_KEY_BYTES:
                raise ValueError("a preview key exceeds the 512-byte KV key limit")
            out.append({"key": key, "value": content,
                        "metadata": {"version": p.version, "sha256": content_hash(content)},
                        "expiration_ttl": PREVIEW_TTL_S})
    return out


def changed_entries(entries: Sequence[dict[str, Any]], stored: Mapping[str, tuple[str | None, int | None]], *,
                    now: float | None = None) -> list[dict[str, Any]]:
    """The entries Cloudflare does not hold yet: a key whose stored hash matches is skipped while it has more than
    half its lifetime left (a rewrite is what renews the 60-day expiry). Free plans allow 1,000 KV writes a day,
    and a deploy used to rewrite every file of every preview."""
    renew_before = (time.time() if now is None else now) + PREVIEW_TTL_S / 2
    out: list[dict[str, Any]] = []
    for entry in entries:
        sha, expires = stored.get(str(entry["key"]), (None, None))
        if sha is not None and sha == entry["metadata"].get("sha256") and expires is not None \
                and expires > renew_before:
            continue
        out.append(entry)
    return out


def chunk_entries(entries: Sequence[dict[str, Any]], *, max_keys: int = MAX_BULK_KEYS,
                  max_bytes: int = MAX_BULK_BYTES) -> list[list[dict[str, Any]]]:
    chunks: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    size = 0
    for entry in entries:
        entry_size = len(json.dumps(entry, ensure_ascii=False).encode("utf-8"))
        if current and (len(current) >= max_keys or size + entry_size > max_bytes):
            chunks.append(current)
            current, size = [], 0
        current.append(entry)
        size += entry_size
    if current:
        chunks.append(current)
    return chunks


CALL_RETRIES = 3


def _retry_after(resp: httpx.Response, attempt: int) -> float:
    """Cloudflare's Retry-After (seconds, capped at 30), else 1, 2, 4 s."""
    try:
        return max(0.0, min(30.0, float(resp.headers.get("retry-after", ""))))
    except ValueError:
        return min(30.0, 2.0 ** (attempt - 1))


class CloudflareClient:
    """Thin async wrapper over the Cloudflare v4 REST API (injectable ``httpx.AsyncClient``)."""

    def __init__(self, http: httpx.AsyncClient, *, token: str, account_id: str, base_url: str = API_BASE,
                 retries: int = CALL_RETRIES, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self._http = http
        self._headers = {"Authorization": f"Bearer {token}"}
        self._account = f"{base_url}/accounts/{account_id}"
        self._retries = retries
        self._sleep = sleep

    async def _call(self, method: str, path: str, *, retry: bool = True, **kw: Any) -> dict[str, Any]:
        """One API call. Rate limits (429), server errors and lost connections are retried with backoff when
        ``retry`` (every call here but creating a namespace is safe to repeat: writes overwrite, deletes and settings
        are idempotent)."""
        attempt = 0
        while True:
            attempt += 1
            try:
                resp = await self._http.request(method, self._account + path, headers=self._headers, **kw)
            except httpx.TransportError:
                if not retry or attempt > self._retries:
                    raise
                await self._sleep(min(30.0, 2.0 ** (attempt - 1)))
                continue
            if retry and attempt <= self._retries and (resp.status_code == 429 or resp.status_code >= 500):
                await self._sleep(_retry_after(resp, attempt))
                continue
            break
        try:
            data = resp.json()
        except ValueError:
            raise CloudflareError(f"{method} {path.split('?')[0]}: HTTP {resp.status_code}, not JSON") from None
        if resp.status_code >= 400 or not isinstance(data, dict) or not data.get("success", False):
            errors = data.get("errors") if isinstance(data, dict) else None
            codes = ", ".join(f"{e.get('code')}: {str(e.get('message', ''))[:120]}"
                              for e in (errors or []) if isinstance(e, dict))
            raise CloudflareError(f"{method} {_path_label(path)}: HTTP {resp.status_code} {codes}".rstrip())
        return data

    async def find_namespace(self, title: str) -> str | None:
        page = 1
        while True:
            data = await self._call("GET", "/storage/kv/namespaces", params={"page": page, "per_page": 100})
            result = data.get("result") or []
            for ns in result:
                if isinstance(ns, dict) and ns.get("title") == title:
                    return str(ns["id"])
            info = data.get("result_info") or {}
            total = info.get("total_count")
            if not result or (isinstance(total, int) and page * 100 >= total) or len(result) < 100:
                return None
            page += 1

    async def create_namespace(self, title: str) -> str:
        # Not retried: a lost answer may mean it was created, and a second create would fail on the title.
        data = await self._call("POST", "/storage/kv/namespaces", json={"title": title}, retry=False)
        return str(data["result"]["id"])

    async def ensure_namespace(self, title: str) -> tuple[str, bool]:
        found = await self.find_namespace(title)
        if found:
            return found, False
        return await self.create_namespace(title), True

    async def bulk_write(self, namespace_id: str, entries: Sequence[dict[str, Any]]) -> int:
        written = 0
        for chunk in chunk_entries(entries):
            data = await self._call("PUT", f"/storage/kv/namespaces/{namespace_id}/bulk", json=chunk)
            result = data.get("result") or {}
            failed = result.get("unsuccessful_keys") if isinstance(result, dict) else None
            if failed:
                raise CloudflareError(f"KV bulk write: {len(failed)} keys failed")
            acknowledged = result.get("successful_key_count") if isinstance(result, dict) else None
            if acknowledged is not None and acknowledged != len(chunk):
                raise CloudflareError("KV bulk write: incomplete acknowledgement")
            written += len(chunk)
        return written

    async def list_keys(self, namespace_id: str) -> list[str]:
        return list(await self.key_states(namespace_id))

    async def key_states(self, namespace_id: str) -> dict[str, tuple[str | None, int | None]]:
        """Every key with its stored content hash and expiry (unix seconds), from the key listing's metadata."""
        keys: dict[str, tuple[str | None, int | None]] = {}
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {"limit": 1000}
            if cursor:
                params["cursor"] = cursor
            data = await self._call("GET", f"/storage/kv/namespaces/{namespace_id}/keys", params=params)
            result = data.get("result") or []
            for k in result:
                if isinstance(k, dict) and "name" in k:
                    raw = k.get("metadata")
                    meta: dict[str, Any] = raw if isinstance(raw, dict) else {}
                    sha = meta.get("sha256") if isinstance(meta.get("sha256"), str) else None
                    expires = k.get("expiration") if isinstance(k.get("expiration"), int) else None
                    keys[str(k["name"])] = (sha, expires)
            cursor = (data.get("result_info") or {}).get("cursor") or None
            if not cursor or not result:
                return keys

    async def bulk_delete(self, namespace_id: str, keys: Sequence[str]) -> int:
        deleted = 0
        for start in range(0, len(keys), MAX_BULK_KEYS):
            chunk = list(keys[start:start + MAX_BULK_KEYS])
            await self._call("POST", f"/storage/kv/namespaces/{namespace_id}/bulk/delete", json=chunk)
            deleted += len(chunk)
        return deleted

    async def upload_worker(self, script_name: str, source: str, namespace_id: str, *,
                            compatibility_date: str = COMPATIBILITY_DATE) -> None:
        metadata = {
            "main_module": WORKER_MODULE,
            "compatibility_date": compatibility_date,
            "bindings": [{"type": "kv_namespace", "name": KV_BINDING, "namespace_id": namespace_id}],
        }
        files = {
            "metadata": (None, json.dumps(metadata), "application/json"),
            WORKER_MODULE: (WORKER_MODULE, source.encode("utf-8"), "application/javascript+module"),
        }
        await self._call("PUT", f"/workers/scripts/{script_name}", files=files)

    async def enable_workers_dev(self, script_name: str) -> None:
        await self._call("POST", f"/workers/scripts/{script_name}/subdomain", json={"enabled": True})

    async def attach_domain(self, hostname: str, script_name: str, *, zone_id: str | None = None,
                            zone_name: str | None = None) -> None:
        body: dict[str, Any] = {"hostname": hostname, "service": script_name}
        if zone_id:
            body["zone_id"] = zone_id
        if zone_name:
            body["zone_name"] = zone_name
        await self._call("PUT", "/workers/domains", json=body)


def _path_label(path: str) -> str:
    """API path without query string or resource ids (for error messages)."""
    parts = path.split("?")[0].split("/")
    return "/".join("{id}" if len(p) == 32 and all(c in "0123456789abcdef" for c in p) else p for p in parts)


def dry_run_reasons(opts: DeployOptions, settings: Settings) -> list[str]:
    """Why this run only plans: ``--dry-run`` and/or the DRY_RUN setting (empty list: a live run)."""
    reasons: list[str] = []
    if opts.dry_run:
        reasons.append("--dry-run")
    if settings.dry_run:
        reasons.append("DRY_RUN=true")
    return reasons


def plan_summary(previews: Sequence[PreviewExport], entries: Sequence[dict[str, Any]], opts: DeployOptions,
                 settings: Settings, *, blocked: dict[str, int] | None = None, suppressed: int = 0,
                 dry_run: Sequence[str] = ()) -> dict[str, Any]:
    """Aggregate plan of a deploy (counts only, no slugs or business names)."""
    blocked = dict(blocked or {})
    steps: list[str] = []
    if blocked:
        total = sum(blocked.values())
        what = ", ".join(f"{k}: {v}" for k, v in sorted(blocked.items()))
        steps.append(f"{total} preview(s) blocked ({what}): " + (
            "left out (--skip-blocked)" if opts.skip_blocked else
            "a live run refuses until they are rebuilt with public PUBLIC_BASE_URL/PREVIEW_BASE_URL "
            "(or STRIPE_PAYMENT_LINK/CAL_BOOKING_URL) settings, or --skip-blocked is given"))
    steps += [f"find or create KV namespace '{opts.namespace_title}'",
              f"bulk-write {len(entries)} keys in {len(chunk_entries(entries))} request(s)",
              f"upload Worker '{opts.script_name}' (module {WORKER_MODULE}, KV binding {KV_BINDING})"]
    if opts.workers_dev:
        steps.append("enable the workers.dev route")
    if opts.hostname:
        steps.append(f"attach custom domain {opts.hostname}")
        steps.append("verify public HTML and noindex before recording published_url")
    if opts.prune and not opts.slugs:
        steps.append("delete KV keys that are not part of this export")
    if "DRY_RUN=true" in dry_run:
        steps.append("nothing is sent while DRY_RUN is true: set DRY_RUN=false to publish")
    return {
        "dry_run": bool(dry_run),
        "dry_run_reasons": list(dry_run),
        "previews": len(previews),
        "blocked": blocked,
        "suppressed": suppressed,
        "keys": len(entries),
        "bytes": sum(len(str(e["value"]).encode("utf-8")) for e in entries),
        "credentials": {"api_token": bool(settings.cloudflare_api_token),
                        "account_id": bool(settings.cloudflare_account_id)},
        "steps": steps,
    }


PUBLIC_CHECK_CONCURRENCY = 8
PUBLIC_CHECK_MAX_BYTES = 2_000_000
EXPORT_NAMESPACE_KEY = "cloudflare_export_namespace"
PublicFetch = Callable[[str, int], Awaitable[FetchResult]]


def publication_problem(preview: PreviewExport, hostname: str, fetched: FetchResult) -> str | None:
    """Require the exact intended HTML at the public address, not just an API acknowledgement."""
    url = f"https://{hostname}/{quote(preview.slug, safe='')}/"
    if fetched.error or fetched.status != 200 or fetched.final_url != url or fetched.redirects or fetched.location:
        return "public_url_unavailable"
    if not fetched.headers.get("content-type", "").lower().startswith("text/html"):
        return "unexpected_content_type"
    robots = fetched.headers.get("x-robots-tag", "").lower()
    if not re.search(r"\bnoindex\b", robots):
        return "missing_noindex"
    expected = preview.files["index.html"].encode("utf-8")
    if fetched.truncated or hashlib.sha256(fetched.body).digest() != hashlib.sha256(expected).digest():
        return "content_mismatch"
    return None


async def verify_public_previews(previews: Sequence[PreviewExport], hostname: str, fetch: PublicFetch
                                 ) -> tuple[list[PreviewExport], dict[str, int]]:
    """Bound concurrent public GETs; results are aggregate and contain no business details."""
    async def check(p: PreviewExport) -> str | None:
        size = len(p.files["index.html"].encode("utf-8"))
        if size >= PUBLIC_CHECK_MAX_BYTES:
            return "preview_too_large_to_verify"
        try:
            result = await fetch(f"https://{hostname}/{quote(p.slug, safe='')}/", size + 1)
        except (httpx.HTTPError, TimeoutError, OSError):
            return "public_url_unavailable"
        return publication_problem(p, hostname, result)

    verified: list[PreviewExport] = []
    failures: Counter[str] = Counter()
    for i in range(0, len(previews), PUBLIC_CHECK_CONCURRENCY):
        batch = previews[i:i + PUBLIC_CHECK_CONCURRENCY]
        results = await asyncio.gather(*(check(p) for p in batch))
        for p, problem in zip(batch, results, strict=True):
            if problem is None:
                verified.append(p)
            else:
                failures[problem] += 1
    return verified, dict(failures)


async def _mark_export_started(session_factory: async_sessionmaker[AsyncSession],
                               previews: Sequence[PreviewExport], namespace: str) -> None:
    """Track attempted uploads even if verification fails, so suppression can remove them.

    The same slug is overwritten by a deploy; old published URLs must not imply the old version
    is still live. The namespace marker is deliberately separate from a verified published_url.
    """
    if not previews:
        return
    ids = {p.preview_id for p in previews}
    async with session_factory() as session:
        for row in await session.scalars(select(PreviewSite).where(
                PreviewSite.slug.in_([p.slug for p in previews]))):
            row.published_url = None
            if row.id in ids:
                row.qa_report = {**(row.qa_report or {}), EXPORT_NAMESPACE_KEY: namespace}
        await session.commit()


async def deploy(session_factory: async_sessionmaker[AsyncSession], settings: Settings, opts: DeployOptions, *,
                 http: httpx.AsyncClient | None = None, fetch_public: PublicFetch | None = None) -> dict[str, Any]:
    """Run (or, with ``opts.dry_run`` or ``settings.dry_run``, only plan) the export; returns aggregate results."""
    hostname = normalize_hostname(opts.hostname) if opts.hostname else None
    async with session_factory() as session:
        candidates, suppressed = await _load(session, opts.slugs)
    blocked: Counter[str] = Counter()
    previews: list[PreviewExport] = []
    for p in candidates:
        problem = publish_problem(p, hostname)
        if problem is None:
            previews.append(p)
        else:
            blocked[problem] += 1
    entries = kv_entries(previews)
    reasons = dry_run_reasons(opts, settings)
    summary = plan_summary(previews, entries, opts, settings, blocked=dict(blocked), suppressed=suppressed,
                           dry_run=reasons)
    if reasons:
        return summary
    if not settings.cloudflare_api_token or not settings.cloudflare_account_id:
        raise CloudflareError("set CLOUDFLARE_API_TOKEN and CLOUDFLARE_ACCOUNT_ID (or use --dry-run)")
    if hostname and not (opts.zone_id or opts.zone_name):
        raise CloudflareError("a custom hostname needs --zone-id or --zone-name")
    if blocked and not opts.skip_blocked:
        what = ", ".join(f"{k}: {v}" for k, v in sorted(blocked.items()))
        raise CloudflareError(f"{sum(blocked.values())} preview(s) would be broken on the public host ({what}); "
                              "rebuild them with public PUBLIC_BASE_URL and PREVIEW_BASE_URL=https://<hostname>/ "
                              "(or STRIPE_PAYMENT_LINK/CAL_BOOKING_URL), export other slugs with --slug, "
                              "or pass --skip-blocked")
    source = opts.worker_path.read_text(encoding="utf-8")
    own = http is None
    client_http = http or httpx.AsyncClient(timeout=max(settings.http_timeout_s, 60.0))
    try:
        cf = CloudflareClient(client_http, token=settings.cloudflare_api_token,
                              account_id=settings.cloudflare_account_id)
        namespace_id, created = await cf.ensure_namespace(opts.namespace_title)
        summary["namespace_created"] = created
        stored = await cf.key_states(namespace_id) if (entries or opts.prune) else {}
        await _mark_export_started(session_factory, previews, opts.namespace_title)
        to_write = changed_entries(entries, stored)
        summary["unchanged"] = len(entries) - len(to_write)
        summary["written"] = await cf.bulk_write(namespace_id, to_write) if to_write else 0
        await cf.upload_worker(opts.script_name, source, namespace_id, compatibility_date=opts.compatibility_date)
        if opts.workers_dev:
            await cf.enable_workers_dev(opts.script_name)
        if hostname:
            await cf.attach_domain(hostname, opts.script_name, zone_id=opts.zone_id, zone_name=opts.zone_name)
        summary["pruned"] = 0
        if opts.prune:
            wanted = {str(e["key"]) for e in entries}
            # With --slug, only those slugs' keys: a named preview that may no longer be published (suppressed,
            # disqualified) is taken down. Regression: --slug skipped pruning entirely.
            prefixes = tuple(f"{slug}/" for slug in opts.slugs)
            stale = [k for k in stored if k not in wanted and (not prefixes or k.startswith(prefixes))]
            summary["pruned"] = await cf.bulk_delete(namespace_id, stale) if stale else 0
    finally:
        if own:
            await client_http.aclose()
    if hostname and previews:
        # Never pass the authenticated Cloudflare API client to a public page. Use the existing
        # DNS-pinned, private-address-blocking HTTP client and stop all redirects.
        if fetch_public is None:
            async with SafeHttpClient(settings, concurrency=PUBLIC_CHECK_CONCURRENCY, max_retries=1) as safe:
                async def fetch(url: str, limit: int) -> FetchResult:
                    return await safe.fetch(url, max_bytes=limit, stop_redirect=lambda _: True)

                verified, failures = await verify_public_previews(previews, hostname, fetch)
        else:
            verified, failures = await verify_public_previews(previews, hostname, fetch_public)
        # Re-mark after the network phase: if a suppression sweep ran during the upload,
        # attempted files still need to be tracked until the next sweep.
        await _mark_export_started(session_factory, previews, opts.namespace_title)
        recorded = await _record_published(session_factory, verified, hostname)
        if recorded != len(verified):
            failures["eligibility_changed"] = len(verified) - recorded
        summary["published_urls"] = recorded
        summary["verification_failures"] = failures
        summary["verification_complete"] = recorded == len(previews)
    return summary


async def unpublish_removed(session_factory: async_sessionmaker[AsyncSession], settings: Settings, *,
                            namespace_title: str = DEFAULT_NAMESPACE, http: httpx.AsyncClient | None = None) -> int:
    """Take down the public copy of every published preview that may no longer be published (its business was
    disqualified, unsubscribed, complained, asked for it to be taken down, or is otherwise suppressed). Returns the
    number of previews taken down; their ``published_url`` is cleared so no message links them again.

    Regression: suppressing a business hid only the engine's own copy; the Cloudflare copy, which pitch emails link,
    stayed up until someone ran a full deploy by hand."""
    async with session_factory() as session:
        namespace = PreviewSite.qa_report[EXPORT_NAMESPACE_KEY].as_string()
        published = sorted(set(await session.scalars(select(PreviewSite.slug).where(or_(
            namespace == namespace_title,
            and_(namespace.is_(None), PreviewSite.published_url.is_not(None)),
        )))))
        if not published:
            return 0
        exports, _suppressed = await _load(session, published)
    removed = sorted(set(published) - {p.slug for p in exports})
    if not removed:
        return 0
    if not settings.cloudflare_api_token or not settings.cloudflare_account_id:
        raise CloudflareError(f"{len(removed)} published preview(s) must be taken down, but CLOUDFLARE_API_TOKEN "
                              "and CLOUDFLARE_ACCOUNT_ID are not set")
    own = http is None
    client_http = http or httpx.AsyncClient(timeout=max(settings.http_timeout_s, 60.0))
    try:
        cf = CloudflareClient(client_http, token=settings.cloudflare_api_token,
                              account_id=settings.cloudflare_account_id)
        namespace_id = await cf.find_namespace(namespace_title)
        if namespace_id is not None:
            prefixes = tuple(f"{slug}/" for slug in removed)
            stale = [k for k in await cf.list_keys(namespace_id) if k.startswith(prefixes)]
            if stale:
                await cf.bulk_delete(namespace_id, stale)
    finally:
        if own:
            await client_http.aclose()
    async with session_factory() as session:
        for row in await session.scalars(select(PreviewSite).where(PreviewSite.slug.in_(removed))):
            marker = (row.qa_report or {}).get(EXPORT_NAMESPACE_KEY)
            if marker not in (None, namespace_title):
                continue
            row.published_url = None
            if marker is not None:
                row.qa_report = {k: v for k, v in row.qa_report.items() if k != EXPORT_NAMESPACE_KEY}
        await session.commit()
    return len(removed)


async def _record_published(session_factory: async_sessionmaker[AsyncSession], previews: Sequence[PreviewExport],
                            hostname: str) -> int:
    if not previews:
        return 0
    recorded = 0
    async with session_factory() as session:
        # Suppression, QA or the latest passing version may have changed during network I/O.
        current, _ = await _load(session, [p.slug for p in previews])
        eligible = {p.preview_id: p for p in current}
        for p in previews:
            latest = eligible.get(p.preview_id)
            if latest is None or latest.files != p.files:
                continue
            row = await session.get(PreviewSite, p.preview_id)
            if row is not None:
                row.published_url = f"https://{hostname}/{quote(p.slug, safe='')}/"
                recorded += 1
        await session.commit()
    return recorded


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="deploy_preview_cf.py",
                                     description="Export QA-passed previews from the app database to a Cloudflare "
                                                 "Worker + KV namespace. Nothing is sent while DRY_RUN is true "
                                                 "(the default): set DRY_RUN=false to publish.")
    parser.add_argument("--dry-run", action="store_true",
                        help="read the database and print the plan; no API calls (implied while DRY_RUN is true)")
    parser.add_argument("--script-name", default=DEFAULT_SCRIPT, help="Worker script name (default %(default)s)")
    parser.add_argument("--namespace", default=DEFAULT_NAMESPACE, help="KV namespace title (default %(default)s)")
    parser.add_argument("--hostname", help="custom domain to attach, e.g. preview.example.com; previews must have "
                                           "been built with PREVIEW_BASE_URL=https://<hostname>/")
    parser.add_argument("--zone-id", help="zone id of the custom domain")
    parser.add_argument("--zone-name", help="zone name of the custom domain, e.g. example.com")
    parser.add_argument("--workers-dev", action="store_true", help="also enable the <script>.<sub>.workers.dev route")
    parser.add_argument("--no-prune", action="store_true", help="keep KV keys that are not part of this export")
    parser.add_argument("--slug", action="append", default=[],
                        help="export only this slug (repeatable; disables pruning)")
    parser.add_argument("--skip-blocked", action="store_true",
                        help="leave out previews whose claim or canonical URL would not work on the public host "
                             "(default: refuse the run)")
    parser.add_argument("--database-url", help="override DATABASE_URL")
    return parser


def main(argv: Sequence[str] | None = None, *, http: httpx.AsyncClient | None = None,
         out: Callable[[str], Any] = print) -> int:
    args = build_parser().parse_args(argv)
    env = dict(os.environ)
    if args.database_url:
        env["DATABASE_URL"] = args.database_url
    settings = Settings.from_env(env)
    opts = DeployOptions(script_name=args.script_name, namespace_title=args.namespace, hostname=args.hostname,
                         zone_id=args.zone_id, zone_name=args.zone_name, workers_dev=args.workers_dev,
                         prune=not args.no_prune, slugs=tuple(args.slug), dry_run=args.dry_run,
                         skip_blocked=args.skip_blocked)
    try:
        summary = asyncio.run(_main_async(settings, opts, http))
    except (CloudflareError, ValueError, OSError) as exc:
        out(f"deploy_preview_cf: {exc}")
        return 1
    out(json.dumps(summary, indent=2, sort_keys=True))
    return 1 if summary.get("verification_complete") is False else 0


async def _main_async(settings: Settings, opts: DeployOptions, http: httpx.AsyncClient | None) -> dict[str, Any]:
    from .. import db

    engine = db.create_engine_for(settings)
    try:
        return await deploy(db.session_factory(engine=engine), settings, opts, http=http)
    finally:
        await engine.dispose()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

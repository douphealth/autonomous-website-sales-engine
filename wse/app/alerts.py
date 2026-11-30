"""Owner alerts and the app's own event log.

Alerts. When ``ALERT_WEBHOOK_URL`` is set, each event below is one ``POST`` of JSON
``{title, message, text, content, kind, url, allowed_mentions}`` to it: ``text`` (Slack incoming webhooks) and
``content`` (Discord webhooks) repeat ``message``, ``url`` is the dashboard (or null). Business names come from
crowd-edited listings, so ``text`` is escaped the way Slack requires (``&``, ``<``, ``>``: no ``<!channel>`` pings,
no masked links) and ``content`` has Discord's markdown and ``@`` mentions neutralised, with
``allowed_mentions: {"parse": []}`` so Discord never pings anyone; ``title`` and ``message`` stay plain text. An ntfy
topic URL (``https://ntfy.sh/<topic>``, or any host with "ntfy" in its name and a one-segment path) gets the same
JSON posted to the server root with ``topic`` and ``click`` added, ntfy's JSON publishing format, so the phone shows
a title and a message instead of raw JSON. Kinds: ``reply`` (a prospect replied), ``payment`` (a customer paid),
``campaign_failed``, ``autopilot_blocked``, ``backup_failed`` and ``test``. Best effort: a 5 s timeout, never raised
into the caller, never retried; the URL itself is never logged (it is a capability: the post runs with httpx's and
httpcore's request logging redacted) and messages carry no secrets. Business names are allowed: this is the owner's
own channel.

Where an alert may go (:func:`link_problem`, also checked when the link is saved): never this computer (loopback),
link-local or cloud metadata addresses, or reserved ranges; plain ``http://`` only for an address on the owner's
own network (RFC 1918, ``fc00::/7``, ``100.64.0.0/10`` such as Tailscale, or a ``.local``/``.lan`` name); everything
else needs ``https://``. Before a post the host name is resolved and every address checked, then the connection is
pinned to the checked address (TLS still verifies the certificate for the name), so a DNS answer cannot switch the
target to an internal service between the check and the post.

A failed background alert is kept as a recent error ("Alerts are not reaching you: ...", merged hourly) and as the
alert health (``system_state["alerts"]``: last success and last failure) that the Setup checklist shows.

:func:`notify` sends in the background; :func:`notify_after_commit` waits until the caller's database transaction
commits (a rolled-back webhook never alerts). :func:`send_alert` sends now and reports the outcome
(``POST /api/system/test-alert``).

Event log (``app_events``): :func:`record_error` keeps recent errors for ``GET /api/system`` (secret-free, no business
names; a repeat of the same error within an hour updates the existing row instead of adding one).
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

import httpx
from sqlalchemy import delete, select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from .models import AppEvent, SystemState, utcnow
from .settings import Settings

log = logging.getLogger("wse.app.alerts")

ALERT_TIMEOUT_S = 5.0
ALERT_KINDS = frozenset({"reply", "payment", "campaign_failed", "autopilot_blocked", "backup_failed", "test"})
USER_AGENT = "wse-campaign-app/1.0 (alerts)"
#: Errors older than this are pruned by :func:`prune_events`.
ERROR_RETENTION = timedelta(days=30)
#: A repeat of the same error within this window updates the existing row.
ERROR_MERGE_WINDOW = timedelta(hours=1)
#: ``system_state`` key of the alert health (last success, last failure).
HEALTH_KEY = "alerts"

_PENDING: set[asyncio.Task[Any]] = set()
#: Test hook: an injected client replaces the per-alert one (see :func:`use_client`).
_CLIENT: httpx.AsyncClient | None = None
#: ``await resolve(host)`` -> addresses; replaced in tests (see :func:`use_resolver`).
Resolve = Callable[[str], Awaitable[Sequence[str]]]


async def _system_resolve(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return sorted({str(info[4][0]) for info in infos})


_RESOLVER: Resolve = _system_resolve


def use_resolver(resolver: Resolve | None) -> Resolve:
    """Resolve alert hosts with ``resolver`` (tests); None restores the system resolver. Returns the previous."""
    global _RESOLVER
    previous, _RESOLVER = _RESOLVER, resolver or _system_resolve
    return previous


# ------------------------------------------------------------------------------------------------ destinations
AddressKind = Literal["public", "private", "blocked"]
#: Cloud metadata services (AWS, ECS, GCP/Azure share 169.254.169.254, Alibaba, AWS IPv6).
_METADATA = frozenset(ipaddress.ip_address(a) for a in ("169.254.169.254", "169.254.170.2", "100.100.100.200",
                                                         "fd00:ec2::254"))
#: The owner's own network: plain http is allowed here (a self-hosted receiver).
_PRIVATE_NETS = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                                                         "100.64.0.0/10", "fc00::/7"))
_BLOCKED_NAMES = ("localhost", "metadata", "metadata.google.internal")
_LAN_SUFFIXES = (".local", ".lan", ".home.arpa", ".internal")
_HTTPS_NEEDED = "must start with https:// (plain http:// only works for an address on your own network)"
_BLOCKED = ("must not point at this computer or an internal service address; use a public https:// link, or an "
            "address on your own network such as 192.168.x.x")


def address_kind(address: str) -> AddressKind:
    """``public`` (global unicast), ``private`` (the owner's network) or ``blocked`` (loopback, link-local,
    unspecified, multicast, reserved, cloud metadata, or anything else not routable to a receiver)."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0].strip("[]"))
    except ValueError:
        return "blocked"
    if isinstance(ip, ipaddress.IPv6Address):
        for inner in (ip.ipv4_mapped, ip.sixtofour):
            if inner is not None and address_kind(str(inner)) == "blocked":
                return "blocked"
        if ip.ipv4_mapped is not None:
            return address_kind(str(ip.ipv4_mapped))
    if (ip in _METADATA or ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast
            or ip.is_reserved):
        return "blocked"
    if any(ip in net for net in _PRIVATE_NETS):
        return "private"
    return "public" if ip.is_global else "blocked"


def link_problem(url: str) -> str | None:
    """Why ``url`` cannot be an alert link, without resolving it (None: fine so far). Never echoes the URL."""
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower().rstrip(".")
        parts.port  # noqa: B018 - raises ValueError for a bad port
    except ValueError:
        return "must be a web address starting with https://"
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not host:
        return "must be a web address starting with https://"
    if parts.username or parts.password:
        return "must not contain a user name or password"
    literal: AddressKind | None
    try:
        ipaddress.ip_address(host.strip("[]"))
        literal = address_kind(host)
    except ValueError:
        literal = None
    if literal is not None:
        if literal == "blocked":
            return _BLOCKED
        return _HTTPS_NEEDED if scheme == "http" and literal != "private" else None
    if host in _BLOCKED_NAMES or host.endswith(".localhost"):
        return _BLOCKED
    if scheme == "http" and "." in host and not host.endswith(_LAN_SUFFIXES):
        return _HTTPS_NEEDED
    return None


async def _checked_addresses(host: str, scheme: str) -> tuple[list[str], str | None]:
    """The resolved addresses of ``host`` when every one may receive an alert, else ([], problem)."""
    try:
        literal = str(ipaddress.ip_address(host.strip("[]")))
        addresses: Sequence[str] = [literal]
    except ValueError:
        try:
            addresses = await asyncio.wait_for(_RESOLVER(host), ALERT_TIMEOUT_S)
        except (OSError, TimeoutError, UnicodeError) as exc:
            return [], f"could not reach the alert link ({type(exc).__name__})"
    if not addresses:
        return [], "could not reach the alert link (no address)"
    kinds = {address_kind(a) for a in addresses}
    if "blocked" in kinds:
        return [], "the alert link " + _BLOCKED
    if scheme == "http" and kinds != {"private"}:
        return [], "the alert link " + _HTTPS_NEEDED
    return list(addresses), None


@dataclass(frozen=True, slots=True)
class Alert:
    kind: str
    title: str
    message: str
    url: str | None = None


def use_client(client: httpx.AsyncClient | None) -> httpx.AsyncClient | None:
    """Send every alert through ``client`` (tests); None restores a fresh client per alert. Returns the previous."""
    global _CLIENT
    previous, _CLIENT = _CLIENT, client
    return previous


def dashboard_url(settings: Settings) -> str | None:
    """Where the owner opens the dashboard: the first CORS origin (a hosted UI), else a public PUBLIC_BASE_URL."""
    if settings.cors_origins:
        return settings.cors_origins[0] + "/"
    base = settings.public_base_url.rstrip("/")
    return base + "/" if base.startswith("https://") else None


def _ntfy_target(url: str) -> tuple[str, str] | None:
    """(server root URL, topic) for an ntfy topic URL, else None."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    segments = [s for s in parts.path.split("/") if s]
    if "ntfy" not in host or len(segments) != 1 or parts.query:
        return None
    return urlunsplit((parts.scheme, parts.netloc, "/", "", "")), segments[0]


_SLACK_ESCAPES = (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"))
_DISCORD_MARKDOWN = re.compile(r"([\\`*_~|\[\]()<>#])")


def slack_text(text: str) -> str:
    """Slack's required escaping: no ``<!channel>``/``<@U..>`` mentions and no ``<url|masked>`` links."""
    for raw, escaped in _SLACK_ESCAPES:
        text = text.replace(raw, escaped)
    return text


def discord_text(text: str) -> str:
    """Discord markdown neutralised (no masked ``[text](url)`` links, no formatting) and ``@`` mentions broken
    with a zero-width space (``allowed_mentions`` already stops the pings)."""
    return _DISCORD_MARKDOWN.sub(r"\\\1", text).replace("@", "@​")


def payload(alert: Alert, settings: Settings) -> dict[str, Any]:
    """The JSON body (see the module docstring)."""
    url = alert.url if alert.url is not None else dashboard_url(settings)
    title, message = alert.title[:200], alert.message[:1500]
    return {"title": title, "message": message,
            "text": slack_text(f"{title}: {message}")[:1900],
            "content": f"**{discord_text(title)}**\n{discord_text(message)}"[:1900], "kind": alert.kind, "url": url,
            "allowed_mentions": {"parse": []}}


async def send_alert(settings: Settings, alert: Alert, *, http: httpx.AsyncClient | None = None
                     ) -> tuple[bool, str | None]:
    """Post one alert now. (sent, error): ``error`` is a short secret-free reason, never the URL or a response
    body. A destination that :func:`link_problem` refuses, or whose name resolves to such an address, is never
    contacted. With an injected client (``http``, :func:`use_client`: tests) the name is not resolved."""
    target = (settings.alert_webhook_url or "").strip()
    if not target:
        return False, "no alert link is set (Setup: Get alerts on your phone)"
    if not target.lower().startswith(("https://", "http://")):
        return False, "the alert link must start with https://"
    problem = link_problem(target)
    if problem is not None:
        return False, f"the alert link {problem}"
    body = payload(alert, settings)
    ntfy = _ntfy_target(target)
    if ntfy is not None:
        target, topic = ntfy
        body = {**body, "topic": topic}
        if body["url"]:
            body["click"] = body["url"]
    client = http or _CLIENT
    from .verify.net import redacted_logs  # imported here: the verify package imports much of the app

    try:
        with redacted_logs():  # httpx logs every request URL at INFO: the link must never reach a log
            if client is not None:
                response = await client.post(target, json=body, timeout=ALERT_TIMEOUT_S,
                                             headers={"User-Agent": USER_AGENT})
            else:
                response = await _post_pinned(target, body)
    except _Refused as exc:
        return False, str(exc)
    except httpx.HTTPError as exc:
        return False, f"could not reach the alert link ({type(exc).__name__})"
    except Exception as exc:  # never raise into the caller
        return False, f"alert failed ({type(exc).__name__})"
    if response.status_code >= 300:
        return False, f"the alert link answered HTTP {response.status_code}"
    return True, None


class _Refused(Exception):
    """The destination failed the address check (message is safe to show)."""


async def _post_pinned(target: str, body: Mapping[str, Any]) -> httpx.Response:
    """Resolve and check the host, then post to the checked address with the original Host header and TLS name."""
    url = httpx.URL(target)
    host = url.host
    addresses, problem = await _checked_addresses(host, url.scheme)
    if problem is not None:
        raise _Refused(problem)
    pinned = url.copy_with(host=addresses[0])
    headers = {"User-Agent": USER_AGENT, "Host": url.netloc.decode("ascii")}
    extensions: dict[str, Any] = {"sni_hostname": host} if url.scheme == "https" else {}
    async with httpx.AsyncClient(timeout=ALERT_TIMEOUT_S, follow_redirects=False, trust_env=False) as own:
        return await own.post(pinned, json=body, headers=headers, extensions=extensions)


async def _send_quietly(settings: Settings, alert: Alert,
                        session_factory: async_sessionmaker[AsyncSession] | None) -> None:
    try:
        sent, error = await send_alert(settings, alert)
    except Exception as exc:  # pragma: no cover - send_alert never raises
        sent, error = False, type(exc).__name__
    if sent:
        log.info("alert sent (%s)", alert.kind)
    else:
        log.warning("alert not sent (%s): %s", alert.kind, error)
    if session_factory is not None:
        await record_alert_outcome(session_factory, sent, error)


def notify(settings: Settings, alert: Alert, *,
           session_factory: async_sessionmaker[AsyncSession] | None = None) -> None:
    """Send ``alert`` in the background (no-op without ALERT_WEBHOOK_URL or outside an event loop). With
    ``session_factory`` a failure is kept as a recent error and in the alert health."""
    if not settings.alert_webhook_url:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_send_quietly(settings, alert, session_factory), name=f"wse-alert-{alert.kind}")
    _PENDING.add(task)
    task.add_done_callback(_PENDING.discard)


_SESSION_KEY = "wse_pending_alerts"


def _factory_for(session: AsyncSession) -> async_sessionmaker[AsyncSession] | None:
    bind = getattr(session, "bind", None)
    return async_sessionmaker(bind, expire_on_commit=False) if isinstance(bind, AsyncEngine) else None


def notify_after_commit(session: AsyncSession, settings: Settings, alert: Alert) -> None:
    """Send ``alert`` once ``session`` commits; a rollback drops it."""
    if not settings.alert_webhook_url:
        return
    from sqlalchemy import event

    sync = session.sync_session
    pending: list[tuple[Settings, Alert]] | None = sync.info.get(_SESSION_KEY)
    if pending is None:
        pending = sync.info[_SESSION_KEY] = []
        factory = _factory_for(session)

        def after_commit(_session: Any) -> None:
            if sync.get_nested_transaction() is not None:
                return  # a savepoint committed; the transaction itself may still roll back
            queued = list(sync.info.get(_SESSION_KEY) or [])
            sync.info[_SESSION_KEY] = []
            for s, a in queued:
                notify(s, a, session_factory=factory)

        def after_soft_rollback(_session: Any, previous: Any) -> None:
            if getattr(previous, "parent", None) is None:  # the whole transaction, not a savepoint
                sync.info[_SESSION_KEY] = []

        event.listen(sync, "after_commit", after_commit)
        event.listen(sync, "after_soft_rollback", after_soft_rollback)
    pending.append((settings, alert))


async def drain(timeout: float = 10.0) -> None:  # noqa: ASYNC109 - a plain bound for tests and shutdown
    """Wait for background alerts still in flight (tests and shutdown)."""
    tasks = [t for t in _PENDING if not t.done()]
    if tasks:
        await asyncio.wait(tasks, timeout=timeout)


# ------------------------------------------------------------------------------------------------ event log
async def record_error(session_factory: async_sessionmaker[AsyncSession], where: str, message: str, *,
                       now: datetime | None = None) -> None:
    """Keep a secret-free error for ``GET /api/system`` (best effort: never raises)."""
    now = now or utcnow()
    where, message = where[:32], message[:500]
    try:
        async with session_factory() as session:
            recent = await session.scalar(
                select(AppEvent).where(AppEvent.source == "error", AppEvent.kind == where,
                                       AppEvent.message == message, AppEvent.at >= now - ERROR_MERGE_WINDOW)
                .order_by(AppEvent.at.desc()).limit(1))
            if recent is not None:
                detail = dict(recent.detail or {})
                detail["count"] = int(detail.get("count") or 1) + 1
                recent.detail, recent.at = detail, now
            else:
                session.add(AppEvent(source="error", kind=where, message=message, at=now, detail={"count": 1}))
            await session.commit()
    except Exception as exc:
        log.warning("could not record an error (%s)", type(exc).__name__)


async def record_alert_outcome(session_factory: async_sessionmaker[AsyncSession], sent: bool, error: str | None,
                               *, now: datetime | None = None) -> None:
    """Keep the alert health (``system_state["alerts"]``) and, for a failure, a recent error. Best effort."""
    now = now or utcnow()
    if not sent:
        await record_error(session_factory, "alerts", f"Alerts are not reaching you: {error or 'unknown error'}",
                           now=now)
    for _ in range(4):
        try:
            async with session_factory() as session:
                row = await session.get(SystemState, HEALTH_KEY, populate_existing=True)
                value = dict(row.value or {}) if row is not None else {}
                if sent:
                    value["last_ok_at"] = now.isoformat()
                else:
                    value["last_error_at"], value["last_error"] = now.isoformat(), (error or "unknown error")[:300]
                if row is None:
                    session.add(SystemState(key=HEALTH_KEY, value=value, version=1, updated_at=now))
                else:
                    row.value, row.version, row.updated_at = value, row.version + 1, now
                await session.commit()
                return
        except (IntegrityError, DBAPIError):  # a concurrent writer: read again
            continue
        except Exception as exc:
            log.warning("could not record the alert health (%s)", type(exc).__name__)
            return


async def alert_health(session: AsyncSession) -> dict[str, Any]:
    """``{failing, last_error, last_error_at, last_ok_at}``: failing while the latest outcome is a failure."""
    row = await session.get(SystemState, HEALTH_KEY)
    value = dict(row.value or {}) if row is not None else {}
    ok_at, error_at = value.get("last_ok_at"), value.get("last_error_at")
    failing = isinstance(error_at, str) and (not isinstance(ok_at, str) or error_at > ok_at)
    return {"failing": failing, "last_error": value.get("last_error") if failing else None,
            "last_error_at": error_at, "last_ok_at": ok_at}


async def recent_errors(session: AsyncSession, limit: int = 20) -> list[dict[str, Any]]:
    rows = await session.scalars(select(AppEvent).where(AppEvent.source == "error")
                                 .order_by(AppEvent.at.desc()).limit(limit))
    return [{"at": row.at, "where": row.kind, "message": row.message} for row in rows]


async def prune_events(session: AsyncSession, *, now: datetime | None = None,
                       retention: Mapping[str, timedelta] | None = None) -> int:
    """Delete old error and backup events (autopilot history and audit rows are kept). Does not commit."""
    now = now or utcnow()
    removed = 0
    for source, keep in (retention or {"error": ERROR_RETENTION, "backup": ERROR_RETENTION}).items():
        result = await session.execute(delete(AppEvent).where(AppEvent.source == source, AppEvent.at < now - keep)
                                       .execution_options(synchronize_session=False))
        removed += int(getattr(result, "rowcount", 0) or 0)
    return removed


__all__ = [
    "ALERT_KINDS", "ALERT_TIMEOUT_S", "HEALTH_KEY", "Alert", "address_kind", "alert_health", "dashboard_url",
    "discord_text", "drain", "link_problem", "notify", "notify_after_commit", "payload", "prune_events",
    "recent_errors", "record_alert_outcome", "record_error", "send_alert", "slack_text", "use_client",
    "use_resolver",
]

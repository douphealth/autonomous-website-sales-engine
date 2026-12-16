"""Dashboard-managed settings: the owner's values layered over the environment, secrets encrypted at rest.

Effective settings = :meth:`Settings.from_env` (environment over ``.env``) with the dashboard's values on top: the
dashboard wins. Only :data:`~wse.app.settings.DASHBOARD_KEYS` can be set from the dashboard; DATABASE_URL,
REDIS_URL, API_TOKEN, CORS_ORIGINS and SECRET_KEY stay in the environment (a wrong value could lock the owner out of
the dashboard, and they need a restart anyway).

Storage. One ``app_settings`` row per dashboard value (``key`` is the env-style name). Values of
:data:`~wse.app.settings.DASHBOARD_SECRET_KEYS` are Fernet-encrypted (AES-128-CBC + HMAC-SHA256) with a key derived
from ``SECRET_KEY`` when it is set, else read from ``<data dir>/secret.key``, which is created on first use with
owner-only permissions (``wse.privacy``: mode 0600, or an ACL for the current user and SYSTEM on Windows). Secrets
are write-only: no API returns them (``GET /api/settings`` says only whether each is configured), no log line
carries a value, and audit rows (``app_events``, ``source="audit"``) hold the changed keys only. Losing the key
(deleting ``secret.key``, changing ``SECRET_KEY``) makes the saved secrets unreadable: they count as not configured
and the dashboard asks for them again; nothing else breaks. Back up ``secret.key`` with the database.

How a change propagates, with no restart:

* API process: ``PATCH /api/settings`` writes the rows and refreshes the app's :class:`SettingsStore` at once.
  Every request re-reads the rows when the last read is older than :data:`REFRESH_S` (2 s), so several API
  processes converge within that time. ``AppState.settings`` is :meth:`SettingsStore.current`, so every route
  (config, pitch, claim page, webhooks, unsubscribe) uses the new values.
* Jobs, on both queues (the in-process queue inside uvicorn and ``python -m wse.app.worker`` on ARQ): the
  ``campaign_run``, ``preview_rebuild`` and ``scheduler_tick`` jobs call :func:`effective_settings` when they start
  (one small query), so the next scheduler tick (every ``SCHEDULER_INTERVAL_S``, 60 s by default) and the next run
  of every campaign use them. A campaign run job already working keeps the values it started with until it ends;
  the scheduler starts a new run job for each RUNNING campaign on every tick. A Brave key or business details pasted
  in the dashboard therefore apply from the next campaign run on, in every process, without a restart.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import logging
import os
import re
import secrets as pysecrets
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .. import config as engine_config
from .. import privacy
from . import release_gates
from .alerts import Alert, link_problem, notify_after_commit
from .models import AppEvent, AppSetting, utcnow
from .outreach import guards
from .outreach.pitch import live_blockers, published_preview_count
from .settings import (
    DASHBOARD_KEYS,
    DASHBOARD_SECRET_KEYS,
    DASHBOARD_VALUE_MAX,
    LLM_PROVIDERS,
    LOCKED_KEYS,
    Settings,
    apply_dashboard_values,
    parse_dashboard_value,
)

log = logging.getLogger("wse.app.settings_store")

#: The API re-reads the dashboard values when its copy is older than this (seconds).
REFRESH_S = 2.0
KEY_FILE_NAME = "secret.key"
_KEY_LABEL = b"wse-dashboard-settings-v1\x00"
FieldType = Literal["text", "textarea", "email", "url", "number", "bool", "select", "secret"]
Requirement = Literal["live", "email", "payments", "better_leads", "alerts"]
_EMAIL = re.compile(r"^[^@\s<>()\[\],;:\"]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9-]+)+$")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_ALL_ENV_NAMES = frozenset(f.name.upper() for f in fields(Settings))


# ------------------------------------------------------------------------------------------------ field catalogue
@dataclass(frozen=True, slots=True)
class SettingField:
    key: str
    label: str
    type: FieldType
    help: str
    placeholder: str = ""
    options: tuple[tuple[str, str], ...] | None = None
    required_for: tuple[Requirement, ...] = ()


@dataclass(frozen=True, slots=True)
class SettingGroup:
    key: str
    title: str
    description: str
    fields: tuple[SettingField, ...]


def _secret_field(key: str, label: str, help_text: str, placeholder: str = "",
                  required_for: tuple[Requirement, ...] = ()) -> SettingField:
    return SettingField(key, label, "secret", help_text, placeholder, None, required_for)


GROUPS: tuple[SettingGroup, ...] = (
    SettingGroup("business", "Your business",
                 "Who your emails come from. The law (CAN-SPAM) requires your real business name and a postal address "
                 "in every marketing email.", (
                     SettingField("OPERATOR_BUSINESS_NAME", "Business name", "text",
                                  "Shown in every email and on the page where customers claim their website.",
                                  "Bright Web Studio", required_for=("live",)),
                     SettingField("OPERATOR_SENDER_NAME", "Your name", "text",
                                  "The person the emails are signed by. Leave empty to use the business name.",
                                  "Alex Rivera"),
                     SettingField("OPERATOR_POSTAL_ADDRESS", "Postal address", "textarea",
                                  "A real mailing address where you receive post (a PO box works). Required by law in "
                                  "every marketing email.", "100 Main St, Springfield, OH 45501",
                                  required_for=("live",)),
                     SettingField("OPERATOR_REPLY_EMAIL", "Reply-to email", "email",
                                  "Where replies and unsubscribe requests arrive. Use an inbox you read every day.",
                                  "you@yourstudio.com", required_for=("live", "email")),
                 )),
    SettingGroup("sending", "Sending email",
                 "Connect one way to send email. Resend is the easiest; any SMTP mailbox works too. Nothing is sent "
                 "while Practice mode (dry run) is on.", (
                     _secret_field("RESEND_API_KEY", "Resend API key",
                                   "From resend.com: API Keys, Create API key (starts with re_). Verify your sending "
                                   "domain in Resend first.", "re_...", ("email", "live")),
                     SettingField("SMTP_HOST", "SMTP server", "text",
                                  "Only if you do not use Resend: your mail provider's SMTP server name.",
                                  "smtp.yourprovider.com", required_for=("email",)),
                     SettingField("SMTP_PORT", "SMTP port", "number", "Usually 587.", "587"),
                     SettingField("SMTP_USER", "SMTP username", "text", "Usually your full email address.",
                                  "you@yourstudio.com"),
                     _secret_field("SMTP_PASSWORD", "SMTP password",
                                   "The mailbox password or an app password from your mail provider."),
                     SettingField("IMAP_HOST", "IMAP server (for bounces and replies)", "text",
                                  "Your mail provider's IMAP server, for example imap.yourprovider.com. The engine "
                                  "reads that inbox (without marking anything as read) to stop at once for anyone "
                                  "who bounces, complains or replies. It only looks at bounces and at mail from "
                                  "businesses it emailed.", "imap.yourprovider.com", required_for=("live",)),
                     SettingField("IMAP_PORT", "IMAP port", "number", "Usually 993.", "993"),
                     SettingField("IMAP_USER", "IMAP username", "text",
                                  "Leave empty to use the SMTP username.", ""),
                     _secret_field("IMAP_PASSWORD", "IMAP password",
                                   "Leave empty to use the SMTP password."),
                 )),
    SettingGroup("leads", "Finding better leads",
                 "Optional. Without a web-search key the engine checks businesses with its free checks, and pitches "
                 "only say a preview was built. A key adds a search, so a pitch can also say no website was found.", (
                     _secret_field("BRAVE_API_KEY", "Brave Search API key",
                                   "From brave.com/search/api: sign up and create a key. Brave bills searches "
                                   "beyond any free allowance; see their pricing.", "BSA...", ("better_leads",)),
                     _secret_field("SERPER_API_KEY", "Serper API key",
                                   "From serper.dev, as an alternative to Brave. One of the two is enough.", "",
                                   ("better_leads",)),
                     _secret_field("GOOGLE_PLACES_API_KEY", "Google Places API key",
                                   "Optional. Adds Google's open or closed status and listed websites. Google bills "
                                   "each request."),
                 )),
    SettingGroup("payments", "Getting paid",
                 "How customers pay you when they claim their website, and an optional booking page.", (
                     SettingField("STRIPE_PAYMENT_LINK", "Stripe payment link", "url",
                                  "Easiest: create a Payment Link in your Stripe dashboard and paste it here.",
                                  "https://buy.stripe.com/...", required_for=("payments",)),
                     _secret_field("STRIPE_SECRET_KEY", "Stripe secret key",
                                   "Instead of a payment link: creates a checkout for each customer. Use a test key "
                                   "(sk_test_...) until you go live.", "sk_test_...", ("payments",)),
                     SettingField("CAL_BOOKING_URL", "Booking page", "url",
                                  "Optional. A Cal.com or Calendly link where prospects can book a call with you.",
                                  "https://cal.com/you/15min"),
                 )),
    SettingGroup("ai", "AI copywriting",
                 "Optional. An AI key writes friendlier text for each preview website. Without one, tested templates "
                 "are used.", (
                     SettingField("LLM_PROVIDER", "AI provider", "select",
                                  "Auto uses whichever key you add below.", "",
                                  options=tuple((p, {"auto": "Automatic", "anthropic": "Anthropic (Claude)",
                                                     "openai": "OpenAI", "none": "Off"}[p]) for p in LLM_PROVIDERS)),
                     _secret_field("ANTHROPIC_API_KEY", "Anthropic API key", "From console.anthropic.com.",
                                   "sk-ant-..."),
                     _secret_field("OPENAI_API_KEY", "OpenAI API key", "From platform.openai.com.", "sk-..."),
                 )),
    SettingGroup("alerts", "Alerts",
                 "Get a message on your phone or in your chat app when a prospect replies, a customer pays or "
                 "something needs you.", (
                     _secret_field("ALERT_WEBHOOK_URL", "Alert link",
                                   "Paste a Slack or Discord webhook link, or an ntfy.sh topic link (install the "
                                   "free ntfy app and subscribe to the same topic). Anyone with the link can post to "
                                   "it, so keep it private.", "https://ntfy.sh/your-private-topic", ("alerts",)),
                 )),
    SettingGroup("safety", "Safety switches",
                 "These keep you safe while you set things up. Leave Practice mode (dry run) on until Setup says you "
                 "are ready.", (
                     SettingField("DRY_RUN", "Practice mode (dry run)", "bool",
                                  "On: nothing is ever sent; messages are only recorded so you can review them. Turn "
                                  "it off to go live once every Setup step is done.", required_for=("live",)),
                     SettingField("REQUIRE_APPROVAL", "Approve before sending", "bool",
                                  "On: you approve each batch of messages before it goes out."),
                     SettingField("DAILY_SEND_CAP", "Daily email limit", "number",
                                  "The most emails sent per day across all campaigns. New senders start at 5 a day "
                                  "and ramp up automatically to protect your reputation.", "25"),
                 )),
    SettingGroup("advanced", "Advanced",
                 "Only needed for specific setups. Leave these alone unless a Setup step asks for them.", (
                     SettingField("PUBLIC_BASE_URL", "Public address of this engine", "url",
                                  "The https address where this engine is reachable from the internet, for example a "
                                  "Cloudflare Tunnel. Claim and unsubscribe links use it.",
                                  "https://engine.yourstudio.com", required_for=("live",)),
                     SettingField("PREVIEW_BASE_URL", "Preview address", "url",
                                  "Where preview websites are shown. Empty: the public address followed by /preview/.",
                                  "https://engine.yourstudio.com/preview/"),
                     _secret_field("REPLY_WEBHOOK_SECRET", "Reply webhook secret",
                                   "Signs unsubscribe links and checks incoming replies. With Resend, paste your "
                                   "Resend webhook's signing secret (whsec_...); otherwise any long random text.",
                                   "", ("live",)),
                     _secret_field("STRIPE_WEBHOOK_SECRET", "Stripe webhook secret",
                                   "From Stripe: Developers, Webhooks (starts with whsec_). Point the webhook at "
                                   "<public address>/api/webhooks/stripe so payments, renewals, refunds and "
                                   "chargebacks are recorded automatically.",
                                   "whsec_...", ("payments",)),
                     SettingField("LLM_MODEL", "AI model", "text", "Empty: the provider's default model."),
                     _secret_field("HUNTER_API_KEY", "Hunter API key",
                                   "Optional. Looks up email addresses (hunter.io, paid per lookup)."),
                     _secret_field("APOLLO_API_KEY", "Apollo API key", "Optional. Stored for later use."),
                     _secret_field("TWILIO_ACCOUNT_SID", "Twilio account SID",
                                   "Optional. Texts go only to people who texted you first or opted in."),
                     _secret_field("TWILIO_AUTH_TOKEN", "Twilio auth token", "Optional."),
                     _secret_field("TWILIO_FROM_NUMBER", "Twilio phone number", "Optional, like +15125550100."),
                     _secret_field("CLOUDFLARE_API_TOKEN", "Cloudflare API token",
                                   "Optional. Publishes previews to Cloudflare Workers."),
                     _secret_field("CLOUDFLARE_ACCOUNT_ID", "Cloudflare account ID", "Optional."),
                 )),
)
FIELDS: Mapping[str, SettingField] = {f.key: f for group in GROUPS for f in group.fields}
if set(FIELDS) != set(DASHBOARD_KEYS) or {k for k, f in FIELDS.items() if f.type == "secret"} != DASHBOARD_SECRET_KEYS:
    raise RuntimeError("every dashboard key needs exactly one field, typed secret exactly for the secret keys")


# ------------------------------------------------------------------------------------------------ errors
class SettingsValidationError(ValueError):
    """``errors``: ``[{"loc": ["values", KEY], "msg": ..., "type": ...}]`` (never a secret value)."""

    def __init__(self, errors: list[dict[str, Any]]) -> None:
        super().__init__("; ".join(f"{e['loc'][-1]}: {e['msg']}" for e in errors))
        self.errors = errors


class LiveBlocked(RuntimeError):
    """Turning practice mode off was refused: these live blockers are still open with the new values."""

    def __init__(self, blockers: list[str]) -> None:
        super().__init__("live outreach is not ready")
        self.blockers = blockers


class SecretKeyUnavailable(RuntimeError):
    """The encryption key could not be read or created (message is safe to show)."""


# ------------------------------------------------------------------------------------------------ encryption
class SecretBox:
    """Fernet encryption for dashboard secrets; ``source`` is "env" (SECRET_KEY) or "file" (secret.key)."""

    def __init__(self, key: bytes, source: Literal["env", "file"]) -> None:
        self._fernet = Fernet(key)
        self.source: Literal["env", "file"] = source

    def encrypt(self, value: str) -> str:
        return self._fernet.encrypt(value.encode("utf-8")).decode("ascii")

    def decrypt(self, token: str) -> str:
        """The plain value; raises ``InvalidToken`` when the key does not match."""
        return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")


_BOXES: dict[tuple[str, str], SecretBox] = {}


def key_file(data_dir: Path) -> Path:
    return Path(data_dir) / KEY_FILE_NAME


def derive_key(secret: str) -> bytes:
    """A Fernet key from SECRET_KEY (SHA-256 over a fixed label and the secret; the secret is already random)."""
    return base64.urlsafe_b64encode(hashlib.sha256(_KEY_LABEL + secret.encode("utf-8")).digest())


def _valid_key(raw: bytes) -> bool:
    try:
        Fernet(raw)
    except (ValueError, TypeError):
        return False
    return True


_O_BINARY = getattr(os, "O_BINARY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _create_key_file(path: Path) -> None:
    """Write a new key to ``path``; a concurrent creator that won keeps its key.

    The key bytes are only ever written into a file that is already owner-only: the file is created (empty) inside
    a private staging folder (``.secret.key.<random>.tmp``, owner-only before anything is put in it), restricted and
    checked, then written and hard-linked into place (atomic, never overwrites: the first creator wins). The data
    directory itself keeps its permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(f".{path.name}.{pysecrets.token_hex(6)}.tmp")
    staging.mkdir(mode=0o700)
    try:
        privacy.restrict(staging)
        tmp = staging / "key"
        os.close(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _O_BINARY | _O_NOFOLLOW, 0o600))
        privacy.restrict(tmp)
        if not (privacy.is_private(staging) and privacy.is_private(tmp)):
            raise PermissionError("the new key file could not be made private")
        fd = os.open(tmp, os.O_WRONLY | os.O_TRUNC | _O_BINARY | _O_NOFOLLOW)
        try:
            os.write(fd, Fernet.generate_key() + b"\n")
        finally:
            os.close(fd)
        try:
            os.link(tmp, path)  # the link shares the private file (and its permissions)
        except FileExistsError:
            pass
        except OSError:  # no hard links on this filesystem
            if os.name == "nt":
                with contextlib.suppress(FileExistsError):
                    os.rename(tmp, path)  # never replaces an existing file on Windows
            else:
                with contextlib.suppress(FileExistsError):
                    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _O_BINARY | _O_NOFOLLOW, 0o600)
                    try:
                        os.write(fd, tmp.read_bytes())
                    finally:
                        os.close(fd)
    finally:
        with contextlib.suppress(OSError):
            (staging / "key").unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            staging.rmdir()


KEY_NOT_OWNED = ("the encryption key file (secret.key) belongs to another account on this computer, so it may have "
                 "been planted; delete it and enter your saved secrets again, or set SECRET_KEY")
KEY_NOT_PRIVATE = ("the encryption key file (secret.key) can be read or changed by other accounts on this computer; "
                   "make it readable by this account only (or delete it and enter your saved secrets again), or set "
                   "SECRET_KEY")


def _key_file_problem(path: Path, fd: int) -> str | None:
    """Why the opened key file cannot be trusted (owned by another account, or not private), or None."""
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None:  # Windows: owner SID and ACL
        if not privacy.owned_by_current_user(path):
            return KEY_NOT_OWNED
        return None if privacy.is_private(path) else KEY_NOT_PRIVATE
    info = os.fstat(fd)
    if info.st_uid != int(geteuid()):
        return KEY_NOT_OWNED
    return KEY_NOT_PRIVATE if info.st_mode & 0o077 else None


def _read_key_file(path: Path) -> bytes:
    """The key file's content after checking, on the same open file, that it is this account's and private.
    Raises ``FileNotFoundError``, ``OSError`` or :class:`SecretKeyUnavailable`."""
    fd = os.open(path, os.O_RDONLY | _O_BINARY | _O_NOFOLLOW)
    try:
        problem = _key_file_problem(path, fd)
        if problem is not None:
            raise SecretKeyUnavailable(problem)
        chunks: list[bytes] = []
        while chunk := os.read(fd, 4096):
            chunks.append(chunk)
            if sum(len(c) for c in chunks) > 4096:
                break
        return b"".join(chunks).strip()
    finally:
        os.close(fd)


def load_key_file(path: Path, *, create: bool = True) -> bytes:
    """The Fernet key in ``path``, creating the file on first use (``create``). A key file that another account
    owns, or that other accounts can read or change, is refused, never adopted (it could be a key someone else
    planted to read the secrets saved later). Raises :class:`SecretKeyUnavailable` with a message that is safe to
    show."""
    for _ in range(50):
        try:
            raw = _read_key_file(path)
        except FileNotFoundError:
            if not create:
                raise SecretKeyUnavailable("no encryption key yet") from None
            try:
                _create_key_file(path)
            except OSError as exc:
                raise SecretKeyUnavailable(f"could not create the encryption key file ({type(exc).__name__}); "
                                           "set SECRET_KEY instead") from None
            continue
        except SecretKeyUnavailable:
            raise
        except OSError as exc:
            raise SecretKeyUnavailable(f"could not read the encryption key file ({type(exc).__name__})") from None
        if not raw:
            time.sleep(0.02)  # another process is between creating and writing it
            continue
        if not _valid_key(raw):
            raise SecretKeyUnavailable("the encryption key file is damaged; restore it from a backup or set "
                                       "SECRET_KEY")
        return raw
    raise SecretKeyUnavailable("the encryption key file stayed empty")


def secret_box(settings: Settings, data_dir: Path | None = None, *, create: bool = True) -> SecretBox:
    """The box for these settings: SECRET_KEY when set, else ``<data dir>/secret.key`` (created on first use).
    Cached per key. Raises :class:`SecretKeyUnavailable`."""
    if settings.secret_key:
        cache = ("env", hashlib.sha256(settings.secret_key.encode("utf-8")).hexdigest())
        box = _BOXES.get(cache)
        if box is None:
            box = _BOXES[cache] = SecretBox(derive_key(settings.secret_key), "env")
        return box
    path = key_file(data_dir or engine_config.data_dir()).resolve()
    cache = ("file", str(path))
    box = _BOXES.get(cache)
    if box is None:
        box = SecretBox(load_key_file(path, create=create), "file")
        _BOXES[cache] = box
    return box


def forget_cached_keys() -> None:
    """Drop cached keys (tests)."""
    _BOXES.clear()


# ------------------------------------------------------------------------------------------------ loading
@dataclass
class Loaded:
    """Dashboard values read from the database: plain text (secrets decrypted, in memory only)."""

    values: dict[str, str] = field(default_factory=dict)
    updated: dict[str, datetime] = field(default_factory=dict)
    #: Keys stored but unusable (undecryptable or no longer valid); names only.
    problems: list[str] = field(default_factory=list)


async def load_values(session: AsyncSession, box: Callable[[], SecretBox]) -> Loaded:
    """Every stored dashboard value; ``box`` is called only when a secret has to be decrypted."""
    out = Loaded()
    rows = (await session.execute(select(AppSetting.key, AppSetting.value, AppSetting.is_secret,
                                         AppSetting.updated_at))).all()
    for key, value, is_secret, updated in rows:
        if key not in DASHBOARD_KEYS:
            continue
        plain = value
        if is_secret:
            try:
                plain = box().decrypt(value)
            except (InvalidToken, SecretKeyUnavailable, ValueError):
                out.problems.append(f"The saved {key} cannot be read (the encryption key changed); enter it again.")
                continue
        try:
            parse_dashboard_value(key, plain)
        except (KeyError, ValueError):
            out.problems.append(f"The saved {key} is not valid any more and is ignored; enter it again.")
            continue
        out.values[key] = plain
        out.updated[key] = updated
    return out


def layer(base: Settings, values: Mapping[str, str]) -> Settings:
    return apply_dashboard_values(base, values)


async def effective_settings(session_factory: async_sessionmaker[AsyncSession], base: Settings, *,
                             data_dir: Path | None = None) -> Settings:
    """``base`` with the dashboard values on top, read now (what every job and scheduler tick starts with). Falls
    back to ``base`` when the values cannot be read (for example a database not migrated yet)."""
    try:
        async with session_factory() as session:
            loaded = await load_values(session, lambda: secret_box(base, data_dir, create=False))
        return layer(base, loaded.values)
    except Exception as exc:  # never stop a job over the dashboard values
        log.warning("dashboard settings unavailable (%s); using the environment's", type(exc).__name__)
        return base


# ------------------------------------------------------------------------------------------------ validation
def _as_text(key: str, raw: Any) -> str | None:
    """A JSON value as the env-style text ``parse_dashboard_value`` reads; None for "remove"."""
    if raw is None:
        return None
    kind = FIELDS[key].type
    if isinstance(raw, bool):
        if kind != "bool":
            raise ValueError("must be text, not true/false")
        return "true" if raw else "false"
    if isinstance(raw, int | float):
        if kind != "number":
            raise ValueError("must be text, not a number")
        if isinstance(raw, float) and not raw.is_integer():
            raise ValueError("must be a whole number")
        return str(int(raw))
    if not isinstance(raw, str):
        raise ValueError("must be text")
    text = raw.strip()
    return text or None


def check_value(key: str, text: str) -> str | None:
    """Why ``text`` cannot be saved for ``key`` (never echoing it), or None."""
    spec = FIELDS[key]
    if len(text) > DASHBOARD_VALUE_MAX:
        return f"must be at most {DASHBOARD_VALUE_MAX} characters"
    if _CONTROL.search(text) or ("\n" in text and spec.type != "textarea"):
        return "must be a single line without control characters"
    if spec.type in ("url",) or key == "ALERT_WEBHOOK_URL":
        if not re.match(r"^https?://[^\s/?#]+", text):
            return "must be a web address starting with https://"
        # Stripe only issues https links; an alert link may be http only for a receiver on the owner's own network,
        # and never this computer or an internal service address (wse.app.alerts.link_problem).
        if key == "STRIPE_PAYMENT_LINK" and not text.startswith("https://"):
            return "must start with https://"
        if key == "ALERT_WEBHOOK_URL":
            problem = link_problem(text)
            if problem is not None:
                return problem
    if spec.type == "email" and not _EMAIL.match(text):
        return "must be an email address like you@example.com"
    try:
        parse_dashboard_value(key, text)
    except ValueError as exc:
        return str(exc) if spec.type != "secret" else "is not a valid value"
    return None


# ------------------------------------------------------------------------------------------------ the store
def _loosened_safety(old: Settings, new: Settings) -> list[str]:
    """Plain sentences for each safety switch the change loosens (the owner is alerted about each)."""
    out = []
    if old.dry_run and not new.dry_run:
        out.append("Practice mode (dry run) was switched off: real emails can now go out.")
    if old.require_approval and not new.require_approval:
        out.append("Approve before sending was switched off: messages now go out without your approval.")
    if new.daily_send_cap > old.daily_send_cap:
        out.append(f"The daily email limit was raised from {old.daily_send_cap} to {new.daily_send_cap}.")
    return out


class SettingsStore:
    """The app's effective settings, kept fresh from the database (see the module docstring)."""

    def __init__(self, base: Settings, session_factory: async_sessionmaker[AsyncSession], *,
                 data_dir: Path | None = None, refresh_s: float = REFRESH_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._base = base
        self._sf = session_factory
        self._data_dir = Path(data_dir) if data_dir is not None else engine_config.data_dir()
        self._refresh_s = refresh_s
        self._clock = clock
        self._loaded = Loaded()
        self._current = base
        self._loaded_at = float("-inf")
        self._lock = asyncio.Lock()
        self._box: SecretBox | None = None
        self._box_error: str | None = None

    @property
    def base(self) -> Settings:
        return self._base

    @property
    def data_dir(self) -> Path:
        return self._data_dir

    def current(self) -> Settings:
        """The effective settings as of the last refresh."""
        return self._current

    def problems(self) -> list[str]:
        return list(self._loaded.problems) + ([self._box_error] if self._box_error else [])

    def box(self, *, create: bool = True) -> SecretBox:
        if self._box is None:
            try:
                self._box = secret_box(self._base, self._data_dir, create=create)
                self._box_error = None
            except SecretKeyUnavailable as exc:
                if create:
                    self._box_error = f"Secrets cannot be saved: {exc}."
                raise
        return self._box

    async def _box_async(self) -> SecretBox:
        if self._box is not None:
            return self._box
        return await asyncio.to_thread(self.box)

    def encryption(self) -> dict[str, Any]:
        """``{ready, key_source}`` without creating anything."""
        source: Literal["env", "file"] = "env" if self._base.secret_key else "file"
        if self._box is not None or self._base.secret_key:
            return {"ready": True, "key_source": source}
        path = key_file(self._data_dir)
        if path.is_file():
            try:
                self.box(create=False)
            except SecretKeyUnavailable:
                return {"ready": False, "key_source": source}
            return {"ready": True, "key_source": source}
        writable = self._data_dir.is_dir() and os.access(self._data_dir, os.W_OK)
        parent_ok = not self._data_dir.exists() and os.access(self._data_dir.parent, os.W_OK)
        return {"ready": bool(writable or parent_ok), "key_source": source}

    async def refresh(self) -> Settings:
        """Re-read the dashboard values now."""
        async with self._lock:
            await self._reload()
        return self._current

    async def maybe_refresh(self) -> Settings:
        """Re-read when the last read is older than ``refresh_s``; errors keep the last good values."""
        if self._clock() - self._loaded_at < self._refresh_s:
            return self._current
        async with self._lock:
            if self._clock() - self._loaded_at < self._refresh_s:
                return self._current
            try:
                await self._reload()
            except Exception as exc:
                self._loaded_at = self._clock()  # try again after refresh_s, not on every request
                log.warning("dashboard settings refresh failed (%s); keeping the last values", type(exc).__name__)
        return self._current

    async def _reload(self) -> None:
        async with self._sf() as session:
            loaded = await load_values(session, self._decrypt_box)
        self._loaded = loaded
        self._current = layer(self._base, loaded.values)
        self._loaded_at = self._clock()

    def _decrypt_box(self) -> SecretBox:
        return self.box(create=False)

    def source(self, key: str) -> Literal["dashboard", "environment", "default"]:
        if key in self._loaded.values:
            return "dashboard"
        attr = DASHBOARD_KEYS[key]
        value = getattr(self._base, attr)
        if key == "PREVIEW_BASE_URL":
            default: Any = self._base.public_base_url.rstrip("/") + "/preview/"
        else:
            default = _DEFAULTS.get(attr)
        return "default" if value == default else "environment"

    def describe(self) -> dict[str, Any]:
        """The ``GET /api/settings`` document. Secrets: ``value`` is always null."""
        settings = self._current
        groups: list[dict[str, Any]] = []
        for group in GROUPS:
            out: list[dict[str, Any]] = []
            for spec in group.fields:
                value = getattr(settings, DASHBOARD_KEYS[spec.key])
                secret = spec.type == "secret"
                configured = value is not None and value != "" if not isinstance(value, bool | int) else True
                out.append({
                    "key": spec.key, "label": spec.label, "type": spec.type,
                    "value": None if secret else value, "configured": bool(configured),
                    "source": self.source(spec.key), "help": spec.help, "placeholder": spec.placeholder,
                    "options": [{"value": v, "label": label} for v, label in spec.options] if spec.options else None,
                    "required_for": list(spec.required_for),
                })
            groups.append({"key": group.key, "title": group.title, "description": group.description, "fields": out})
        return {"groups": groups, "encryption": self.encryption()}

    async def update(self, changes: Mapping[str, Any], *, actor: str = "dashboard") -> Settings:
        """Validate and save ``{KEY: value | None}`` (None or "" removes the dashboard value). Raises
        :class:`SettingsValidationError` (422) and :class:`LiveBlocked` (409: practice mode cannot be turned off
        while a live blocker is open with the new values). Writes one audit row with the changed keys."""
        errors: list[dict[str, Any]] = []
        wanted: dict[str, str | None] = {}
        for key, raw in changes.items():
            if key not in DASHBOARD_KEYS:
                msg = ("can only be changed in the server's environment (.env), not from the dashboard"
                       if key in LOCKED_KEYS or key in _ALL_ENV_NAMES else "is not a setting")
                errors.append({"loc": ["values", key], "msg": msg, "type": "value_error"})
                continue
            try:
                text = _as_text(key, raw)
            except ValueError as exc:
                errors.append({"loc": ["values", key], "msg": str(exc), "type": "value_error"})
                continue
            problem = check_value(key, text) if text is not None else None
            if problem:
                errors.append({"loc": ["values", key], "msg": problem, "type": "value_error"})
                continue
            wanted[key] = text
        box: SecretBox | None = None
        if not errors and any(v is not None and k in DASHBOARD_SECRET_KEYS for k, v in wanted.items()):
            try:
                box = await self._box_async()
            except SecretKeyUnavailable as exc:
                for key in sorted(k for k, v in wanted.items() if v is not None and k in DASHBOARD_SECRET_KEYS):
                    errors.append({"loc": ["values", key], "msg": f"cannot be saved: {exc}", "type": "value_error"})
        if errors:
            raise SettingsValidationError(errors)
        if not wanted:
            return self._current

        async with self._lock:
            async with self._sf() as session:
                before = await load_values(session, self._decrypt_box)
                values = dict(before.values)
                for key, text in wanted.items():
                    if text is None:
                        values.pop(key, None)
                    else:
                        values[key] = text
                old = layer(self._base, before.values)
                new = layer(self._base, values)
                if old.dry_run and not new.dry_run:
                    blockers = (live_blockers(new, published_previews=await published_preview_count(session))
                                + await release_gates.evidence_blockers(session, new))
                    if blockers:
                        raise LiveBlocked(blockers)
                loosened = _loosened_safety(old, new)
                now = utcnow()
                changed: list[str] = []
                removed: list[str] = []
                for key, text in sorted(wanted.items()):
                    row = await session.get(AppSetting, key)
                    if text is None:
                        if row is not None:
                            await session.delete(row)
                            removed.append(key)
                        continue
                    secret = key in DASHBOARD_SECRET_KEYS
                    stored = box.encrypt(text) if secret and box is not None else text
                    if row is None:
                        session.add(AppSetting(key=key, value=stored, is_secret=secret, updated_at=now))
                    else:
                        if not secret and row.value == stored and not row.is_secret:
                            continue
                        row.value, row.is_secret, row.updated_at = stored, secret, now
                    changed.append(key)
                if changed or removed:
                    keys = sorted(changed + removed)
                    session.add(AppEvent(source="audit", kind="settings", at=now, keys=keys,
                                         message="Settings changed: " + ", ".join(keys) + f" (by {actor})",
                                         detail={"set": changed, "removed": removed, "actor": actor}))
                if loosened:
                    notify_after_commit(session, new, Alert(
                        "safety", "A safety setting was loosened",
                        " ".join(loosened) + f" (by {actor}). If this was not you, switch it back on the Settings "
                        "page and check who has dashboard access."))
                await session.commit()
            await self._reload()
        if changed or removed:
            log.info("dashboard settings changed: %s", ", ".join(sorted(changed + removed)))
        return self._current


_DEFAULTS: Mapping[str, Any] = {
    f.name: f.default for f in fields(Settings) if f.name in set(DASHBOARD_KEYS.values())
}


# ------------------------------------------------------------------------------------------------ setup checklist
SETUP_LINKS: Mapping[str, str | None] = {
    "business": "https://www.ftc.gov/business-guidance/resources/can-spam-act-compliance-guide-business",
    "engine_online": "https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/",
    "email": "https://resend.com/docs/dashboard/api-keys/introduction",
    "better_leads": "https://brave.com/search/api/",
    "payments": "https://docs.stripe.com/payment-links",
    "booking": "https://cal.com/docs",
    "ai": "https://docs.anthropic.com/en/api/getting-started",
    "alerts": "https://docs.ntfy.sh/",
    "autopilot": None,
    "go_live": None,
}

_PLAIN_BLOCKERS: Sequence[tuple[str, str]] = (
    ("set OPERATOR_BUSINESS_NAME", "Add your business name (Setup, Tell us about your business)."),
    ("set OPERATOR_POSTAL_ADDRESS", "Add your postal address (Setup, Tell us about your business)."),
    ("set OPERATOR_REPLY_EMAIL", "Add your reply-to email (Setup, Tell us about your business)."),
    ("no email sending channel", "Connect an email sender (Setup, Connect an email sender)."),
    ("set IMAP_HOST", "Enter your mailbox's IMAP server so the engine sees bounces and replies (Setup, Connect an "
                      "email sender)."),
    ("set REPLY_WEBHOOK_SECRET", "Add the reply webhook secret (Setup, All settings, Advanced): with Resend, paste "
                                 "the signing secret of your Resend webhook (whsec_...); without Resend, any long "
                                 "random text."),
    ("PUBLIC_BASE_URL must be", "Put the engine online at a public https address (Setup, Keep the engine online)."),
    ("previews are not publicly reachable", "Make the previews public: set a public https preview address "
                                            "(Setup, All settings, Advanced)."),
)
#: Steps that are recommendations: while the owner has not started one (status "optional") it is left out of the
#: score, ``done`` and ``total``, so a working engine is not nagged about services it does not need.
OPTIONAL_STEPS = frozenset({"better_leads", "booking", "ai", "alerts"})


def resend_signing_secret(secret: str | None) -> bool:
    """Whether REPLY_WEBHOOK_SECRET is a Resend (Svix) webhook signing secret: Resend's webhook calls are only
    accepted with one (a generated random secret makes every Resend call answer 401)."""
    return bool(secret and secret.startswith("whsec_") and len(secret) > len("whsec_") + 8)


def plain_blocker(blocker: str) -> str | None:
    """A live blocker in plain words (None for the practice-mode switch itself)."""
    if blocker.startswith("DRY_RUN is true"):
        return None
    for prefix, plain in _PLAIN_BLOCKERS:
        if blocker.startswith(prefix):
            return plain
    return blocker


def _local_address(url: str) -> bool:
    host = (url.split("://", 1)[-1].split("/", 1)[0].rsplit(":", 1)[0]).strip("[]").lower()
    return host in ("localhost", "127.0.0.1", "::1", "0.0.0.0") or host.endswith(".localhost")  # noqa: S104


async def go_live_blockers(session: AsyncSession, settings: Settings) -> list[str]:
    """What still stands between these settings and live outreach, practice mode itself left out (the list
    ``PATCH /api/settings`` checks before it turns practice mode off)."""
    live = replace(settings, dry_run=False)
    return (live_blockers(live, published_previews=await published_preview_count(session))
            + await release_gates.evidence_blockers(session, live))


def build_setup(settings: Settings, blockers: list[str], *, autopilot_enabled: bool, autopilot_configured: bool,
                paid_budget_usd: float | None = None, alert_health: Mapping[str, Any] | None = None
                ) -> dict[str, Any]:
    """The ``GET /api/setup`` document: ten plain-language steps, in order, with what each unlocks. ``blockers`` is
    :func:`go_live_blockers` (practice mode itself is not listed: ``live_ready`` means "ready to switch it off",
    or already live with nothing blocking). ``paid_budget_usd`` is the autopilot's daily budget for paid lookups
    (a saved web-search key that the autopilot never uses is a warning) and ``alert_health`` is
    :func:`wse.app.alerts.alert_health` (alerts that stopped arriving are a warning).

    ``score``, ``done`` and ``total`` count the steps that apply: an optional step the owner has not started (status
    ``optional``) is left out, so a working engine reaches 100 and ``total - done`` is the number of steps that
    still need the owner (todo or warning). Each step's ``how`` refers to the fields the dashboard shows with it
    ("below"); they are also under Setup, All settings."""
    s = settings
    items: list[dict[str, Any]] = []

    def add(key: str, title: str, status: str, why: str, how: str, keys: Sequence[str]) -> None:
        items.append({"key": key, "title": title, "status": status, "why": why, "how": how,
                      "settings": list(keys), "link": SETUP_LINKS.get(key)})

    business_done = bool(s.operator_business_name and s.operator_postal_address and s.operator_reply_email)
    add("business", "Tell us about your business", "done" if business_done else "todo",
        "Every email must show who it is from and a real postal address, and replies need an inbox you read.",
        "Fill in the fields below: your business name, your name, a postal address and the email address replies "
        "should go to.",
        ("OPERATOR_BUSINESS_NAME", "OPERATOR_SENDER_NAME", "OPERATOR_POSTAL_ADDRESS", "OPERATOR_REPLY_EMAIL"))

    online = guards.is_public_https(s.public_base_url)
    add("engine_online", "Keep the engine online", "done" if online else "warning",
        ("Your engine is reachable at a public https address, so preview, claim and unsubscribe links work for "
         "everyone." if online else
         "Your engine runs on this computer only" + (" (localhost)" if _local_address(s.public_base_url) else "")
         + ", so prospects cannot open preview, claim or unsubscribe links. Practice mode (dry run) works fine "
           "without it."),
        "Run the engine on an always-on computer or server, give it a public https address (for example a free "
        "Cloudflare Tunnel), then paste that address into Public address of this engine below.",
        ("PUBLIC_BASE_URL", "PREVIEW_BASE_URL"))

    smtp_full = bool(s.smtp_host and s.smtp_user and s.smtp_password)
    hook = (s.public_base_url.rstrip("/") if guards.is_public_https(s.public_base_url) else "<your public address>"
            ) + "/api/webhooks/reply"
    email_extra = ""
    resend_unsigned = bool(s.resend_api_key and not resend_signing_secret(s.reply_webhook_secret))
    if not s.smtp_host:
        # Resend's Acceptable Use Policy prohibits cold outreach (https://resend.com/legal/acceptable-use), so a
        # Resend key alone cannot send pitches: the send step holds them back (wse.app.outreach.channels).
        email_status = "todo"
        if s.resend_api_key:
            email_extra = (" Resend is connected, but its rules forbid cold email, so it only sends the welcome "
                           "email to customers who paid. Pitches need your own mailbox.")
    elif not smtp_full:
        email_status = "warning"
        email_extra = " Your SMTP server has no username or password yet."
    elif not s.imap_host:
        # Bounces and replies to SMTP pitches arrive only in that mailbox: without IMAP the engine never sees them.
        email_status = "warning"
        email_extra = (" The engine cannot see bounces and replies to your pitches yet: enter your mailbox's IMAP "
                       "server below.")
    elif resend_unsigned:
        # Resend reports bounces and spam complaints (and replies it receives) only through its webhook, signed
        # with the webhook's own whsec_ secret: without it the engine would keep emailing those addresses.
        email_status = "warning"
        email_extra = (" Resend cannot tell the engine about bounces, spam complaints and unsubscribe replies yet: "
                       "connect Resend's webhook and paste its signing secret (whsec_...) below.")
    else:
        email_status = "done"
    add("email", "Connect an email sender", email_status,
        "Lets the engine send your pitches and follow-ups once you go live, and stop at once for anyone who "
        "bounces, complains or unsubscribes." + email_extra,
        "Connect your own business mailbox (for example Google Workspace, Microsoft 365 or Zoho): enter its SMTP "
        "server, username and password below. Read replies in that inbox, and record an unsubscribe request on the "
        "business's page in the dashboard. Resend is optional and only sends the welcome email to paying "
        "customers, because its rules forbid cold email. If you use it, open Webhooks in Resend, add "
        f"{hook} for the events email.bounced, email.complained and email.received, and paste that webhook's "
        "signing secret (it starts with whsec_) into Reply webhook secret below.",
        ("RESEND_API_KEY", "REPLY_WEBHOOK_SECRET", "SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD",
         "IMAP_HOST", "IMAP_PORT", "IMAP_USER", "IMAP_PASSWORD"))

    search = bool(s.brave_api_key or s.serper_api_key)
    unused = bool(search and autopilot_enabled and paid_budget_usd is not None and paid_budget_usd <= 0)
    add("better_leads", "Improve lead quality", "warning" if unused else "done" if search else "optional",
        "Optional. Without a web-search key, businesses are checked with the free checks (the engine's own web "
        "index and the websites it guesses) and leads found that way are marked for your review; pitches only say "
        "a preview was built. A key adds a web search, so a pitch can also say no website was found."
        + (" Autopilot does not use your key while its daily budget for paid lookups is $0." if unused else ""),
        "Get a Brave Search API key (or a Serper key) and paste it below. Autopilot only uses paid lookups within "
        "the daily budget you set on the Autopilot page.",
        ("BRAVE_API_KEY", "SERPER_API_KEY"))

    pay = bool(s.stripe_payment_link or s.stripe_secret_key)
    if pay and s.stripe_webhook_secret:
        pay_status, pay_extra = "done", ""
    elif pay:
        pay_status = "warning"
        pay_extra = (" Payments are not recorded automatically yet: add the Stripe webhook secret so a paying "
                     "customer is marked as won and gets a welcome email.")
    else:
        pay_status, pay_extra = "todo", ""
    add("payments", "Get paid", pay_status,
        "When a business owner claims their preview, they pay you straight away through Stripe." + pay_extra,
        "Create a Payment Link in Stripe and paste it below. Then, in Stripe, add a webhook pointing at your public "
        "address + /api/webhooks/stripe, sending it the checkout, invoice, subscription, refund and dispute events "
        "(the README lists them), and paste its signing secret into Stripe webhook secret below.",
        ("STRIPE_PAYMENT_LINK", "STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET"))

    add("booking", "Let prospects book a call", "done" if s.cal_booking_url else "optional",
        "Gives interested owners a way to talk to you before they buy.",
        "Paste your Cal.com or Calendly link below.", ("CAL_BOOKING_URL",))

    from .previews import choose_provider

    ai = choose_provider(s) is not None
    add("ai", "AI-written website copy", "done" if ai else "optional",
        "Each preview website gets friendlier, more specific text. Without it, tested templates are used.",
        "Paste an Anthropic or OpenAI API key below.",
        ("LLM_PROVIDER", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"))

    failing = bool(s.alert_webhook_url and alert_health and alert_health.get("failing"))
    reason = str((alert_health or {}).get("last_error") or "unknown error")
    add("alerts", "Get alerts on your phone", "warning" if failing else "done" if s.alert_webhook_url else "optional",
        "You hear about replies, payments and problems right away instead of checking the dashboard."
        + (f" Your alerts are not arriving ({reason}): check the alert link, then press Send test alert."
           if failing else ""),
        "Install the free ntfy app, subscribe to a private topic name and paste https://ntfy.sh/<your topic> "
        "below. Slack and Discord webhook links work too. Then press Send test alert.",
        ("ALERT_WEBHOOK_URL",))

    auto_done = autopilot_enabled and autopilot_configured
    add("autopilot", "Turn on autopilot", "done" if auto_done else "todo",
        "The engine then finds businesses, builds their previews and pitches them on its own, every day.",
        ("Add at least one area and one trade on the Autopilot page." if not autopilot_configured else
         "Switch autopilot on from the Autopilot page.")
        + " Practice mode (dry run) keeps everything safe until you go live.",
        ())

    plain = [p for p in (plain_blocker(b) for b in blockers) if p]
    live = not s.dry_run
    add("go_live", "Go live", "done" if live else "todo",
        "Real emails go out to business owners and you start getting replies and payments.",
        ("You are live. Approvals, the daily limit, the send window and unsubscribes still apply." if live else
         ("First: " + " ".join(plain) + " Then switch off Practice mode (dry run) below.") if plain else
         "Everything is ready: switch off Practice mode (dry run) below."),
        ("DRY_RUN",))

    counted = [item for item in items if not (item["key"] in OPTIONAL_STEPS and item["status"] == "optional")]
    done = sum(1 for item in counted if item["status"] == "done")
    total = len(counted)
    return {"score": round(100 * done / total) if total else 100, "done": done, "total": total,
            "live_ready": not blockers, "live_blockers": list(blockers), "items": items}


__all__ = [
    "FIELDS", "GROUPS", "KEY_FILE_NAME", "OPTIONAL_STEPS", "REFRESH_S", "LiveBlocked", "Loaded", "SecretBox",
    "SecretKeyUnavailable", "SettingField", "SettingGroup", "SettingsStore", "SettingsValidationError", "build_setup",
    "check_value", "derive_key", "effective_settings", "forget_cached_keys", "go_live_blockers", "key_file", "layer",
    "load_key_file", "load_values", "plain_blocker", "resend_signing_secret", "secret_box",
]

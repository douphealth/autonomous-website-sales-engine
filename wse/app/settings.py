"""Environment-driven settings for the campaign app.

Values come from the process environment layered over an optional ``.env`` file at the
repository root (the environment wins). Secrets never appear in ``repr()``; use
:meth:`Settings.redacted` for a loggable view. ``DRY_RUN`` and ``REQUIRE_APPROVAL`` default to
true, so nothing leaves the machine unless the operator turns them off explicitly.

The owner can also change the settings in :data:`DASHBOARD_KEYS` from the dashboard; those values live in the
database and are layered on top of these (see :mod:`wse.app.settings_store`).
"""
from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from wse import config

ROOT = config.ROOT
DOTENV_PATH = ROOT / ".env"
#: Environment variable naming the .env file to read; set it to an empty string to read none.
DOTENV_ENV = "WSE_DOTENV"

LLMProvider = Literal["auto", "anthropic", "openai", "none"]
LLM_PROVIDERS: tuple[LLMProvider, ...] = ("auto", "anthropic", "openai", "none")
DEFAULT_USER_AGENT = "wse-campaign-app/1.0 (self-hosted)"

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})

#: Attributes whose values are credentials (hidden from repr, masked by ``redacted``). ALERT_WEBHOOK_URL counts as
#: one: chat and push webhook URLs (Slack, Discord, ntfy topics) are bearer capabilities.
SECRET_FIELDS = frozenset({
    "google_places_api_key", "serper_api_key", "brave_api_key", "openai_api_key", "anthropic_api_key",
    "hunter_api_key", "apollo_api_key", "resend_api_key", "twilio_account_sid", "twilio_auth_token",
    "smtp_password", "imap_password", "stripe_secret_key", "stripe_webhook_secret", "cloudflare_api_token",
    "reply_webhook_secret", "api_token", "alert_webhook_url", "secret_key",
})
#: Attributes holding URLs that may embed a password (hidden from repr, password masked by ``redacted``).
URL_WITH_CREDENTIALS_FIELDS = frozenset({"database_url", "redis_url"})
#: API_TOKEN guards every /api route once the API is reachable beyond this machine (a tunnel, a LAN), so trivially
#: guessable values are refused at startup; :data:`API_TOKEN_RECOMMENDED_LENGTH` characters from
#: ``python -c "import secrets; print(secrets.token_urlsafe(32))"`` (43 characters, 256 bits) is the advice.
API_TOKEN_MIN_LENGTH = 16
API_TOKEN_MIN_DISTINCT = 8
API_TOKEN_RECOMMENDED_LENGTH = 32
_TOKEN_ADVICE = 'generate one with: python -c "import secrets; print(secrets.token_urlsafe(32))"'  # noqa: S105


def check_api_token(value: str | None) -> str | None:
    """``API_TOKEN`` as configured, or ``ValueError`` (naming the variable, never echoing the value) for a value that
    is too short, too repetitive or contains whitespace."""
    if value is None:
        return None
    if any(ch.isspace() for ch in value):
        raise ValueError(f"API_TOKEN must not contain whitespace; {_TOKEN_ADVICE}")
    if len(value) < API_TOKEN_MIN_LENGTH or len(set(value)) < API_TOKEN_MIN_DISTINCT:
        raise ValueError(f"API_TOKEN is too easy to guess (use at least {API_TOKEN_RECOMMENDED_LENGTH} random "
                         f"characters; {API_TOKEN_MIN_LENGTH} is the minimum); {_TOKEN_ADVICE}")
    return value


SECRET_KEY_MIN_LENGTH = 16
SECRET_KEY_MIN_DISTINCT = 8


def check_secret_key(value: str | None) -> str | None:
    """``SECRET_KEY`` as configured, or ``ValueError`` (naming the variable, never echoing the value) for a value
    too short or repetitive to protect the dashboard-saved secrets it encrypts."""
    if value is None:
        return None
    if any(ch.isspace() for ch in value):
        raise ValueError(f"SECRET_KEY must not contain whitespace; {_TOKEN_ADVICE}")
    if len(value) < SECRET_KEY_MIN_LENGTH or len(set(value)) < SECRET_KEY_MIN_DISTINCT:
        raise ValueError(f"SECRET_KEY is too easy to guess (use at least {API_TOKEN_RECOMMENDED_LENGTH} random "
                         f"characters; {SECRET_KEY_MIN_LENGTH} is the minimum); {_TOKEN_ADVICE}")
    return value


def _secret() -> Any:
    return field(default=None, repr=False)


#: Highest daily email limit the engine accepts: about what one warmed-up mailbox can send without hurting its
#: reputation. More volume needs more sending mailboxes, not a bigger number here.
MAX_DAILY_SEND_CAP = 200


@dataclass(frozen=True, slots=True)
class Settings:
    """Immutable app settings. Build with :meth:`from_env` or :func:`get_settings`."""

    database_url: str = field(repr=False)
    redis_url: str | None = field(default=None, repr=False)
    dry_run: bool = True
    require_approval: bool = True
    http_concurrency: int = 32
    dns_concurrency: int = 64
    http_timeout_s: float = 8.0
    max_retries: int = 3
    backoff_base_s: float = 0.5
    worker_concurrency: int = 8
    daily_send_cap: int = 25
    #: Engine-wide cap on paid provider calls per UTC day (wse.app.spend). Unset = 0: no paid call at all until the
    #: owner sets a budget (the engine qualifies leads on its free checks). None (code only) = no engine-wide cap.
    paid_spend_cap_usd_per_day: float | None = 0.0
    public_base_url: str = "http://localhost:8000"
    preview_base_url: str = "http://localhost:8000/preview/"
    nominatim_url: str = "https://nominatim.openstreetmap.org"
    nominatim_user_agent: str = DEFAULT_USER_AGENT
    overture_release: str = config.OVERTURE_RELEASE
    # Optional providers: each adapter activates only when its key is set.
    google_places_api_key: str | None = _secret()
    serper_api_key: str | None = _secret()
    brave_api_key: str | None = _secret()
    openai_api_key: str | None = _secret()
    anthropic_api_key: str | None = _secret()
    llm_provider: LLMProvider = "auto"
    llm_model: str | None = None
    hunter_api_key: str | None = _secret()
    apollo_api_key: str | None = _secret()
    resend_api_key: str | None = _secret()
    twilio_account_sid: str | None = _secret()
    twilio_auth_token: str | None = _secret()
    twilio_from_number: str | None = None
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = _secret()
    #: The pitch mailbox's IMAP server, read (read-only) for bounces and replies to SMTP pitches
    #: (wse.app.outreach.mailbox). User and password default to the SMTP ones.
    imap_host: str | None = None
    imap_port: int = 993
    imap_user: str | None = None
    imap_password: str | None = _secret()
    stripe_secret_key: str | None = _secret()
    stripe_webhook_secret: str | None = _secret()
    stripe_payment_link: str | None = None
    #: The one offer the claim page quotes and checkout sells (a key of wse.config pricing.offers).
    offer: str = "care"
    cal_booking_url: str | None = None
    cloudflare_api_token: str | None = _secret()
    cloudflare_account_id: str | None = None
    reply_webhook_secret: str | None = _secret()
    # CAN-SPAM sender identity: required before any live outreach.
    operator_business_name: str | None = None
    operator_postal_address: str | None = None
    operator_reply_email: str | None = None
    operator_sender_name: str | None = None
    # API (Phase 6): bearer token for /api/* (unset: loopback clients only), exact CORS origins, scheduler tick.
    api_token: str | None = _secret()
    cors_origins: tuple[str, ...] = ()
    #: Phase 8: reverse proxies (IP addresses or networks, normalized like "10.0.0.0/8") whose X-Forwarded-For is
    #: believed when they are the TCP peer (the pairing limiter's client address; never the loopback rule).
    trusted_proxies: tuple[str, ...] = ()
    scheduler_interval_s: float = 60.0
    # Phase 7: the owner's alert channel (a JSON POST per event; a secret, like any webhook URL) and the key that
    # encrypts secrets saved from the dashboard (unset: a key file in the data directory).
    alert_webhook_url: str | None = _secret()
    secret_key: str | None = _secret()

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, *, dotenv_path: str | Path | None = None) -> Settings:
        """Build settings from ``env`` (default ``os.environ``) layered over a ``.env`` file.

        The file is ``dotenv_path`` when given, else the path in ``WSE_DOTENV`` (empty: no file),
        else ``<repo>/.env``. A missing file is fine. Raises ``ValueError`` naming the variable
        when a value cannot be parsed or is out of range.
        """
        base: Mapping[str, str] = os.environ if env is None else env
        if dotenv_path is None:
            configured = base.get(DOTENV_ENV)
            dotenv: Path | None = DOTENV_PATH if configured is None else (Path(configured) if configured else None)
        else:
            dotenv = Path(dotenv_path)
        src: dict[str, str] = {}
        if dotenv is not None and dotenv.is_file():
            # utf-8-sig: Notepad and PowerShell 5 often write a byte order mark before the first key.
            src.update(parse_dotenv(dotenv.read_text(encoding="utf-8-sig")))
        src.update(base)
        r = _Reader(src)

        data_dir = Path(src["WSE_DATA_DIR"]).expanduser() if src.get("WSE_DATA_DIR") else config.data_dir()
        default_db = "sqlite+aiosqlite:///" + (data_dir / "app.sqlite3").as_posix()
        public_base_url = r.url("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")
        llm_provider = (r.opt("LLM_PROVIDER") or "auto").lower()
        if llm_provider not in LLM_PROVIDERS:
            raise ValueError(f"LLM_PROVIDER must be one of {', '.join(LLM_PROVIDERS)}, got {llm_provider!r}")

        return cls(
            database_url=r.opt("DATABASE_URL") or default_db,
            redis_url=r.opt("REDIS_URL"),
            dry_run=r.boolean("DRY_RUN", True),
            require_approval=r.boolean("REQUIRE_APPROVAL", True),
            http_concurrency=r.integer("HTTP_CONCURRENCY", 32, minimum=1),
            dns_concurrency=r.integer("DNS_CONCURRENCY", 64, minimum=1),
            http_timeout_s=r.number("HTTP_TIMEOUT_S", 8.0, minimum=0.001),
            max_retries=r.integer("MAX_RETRIES", 3, minimum=0),
            backoff_base_s=r.number("BACKOFF_BASE_S", 0.5, minimum=0.0),
            worker_concurrency=r.integer("WORKER_CONCURRENCY", 8, minimum=1),
            daily_send_cap=r.integer("DAILY_SEND_CAP", 25, minimum=0, maximum=MAX_DAILY_SEND_CAP),
            paid_spend_cap_usd_per_day=r.number("PAID_SPEND_CAP_USD_PER_DAY", 0.0, minimum=0.0),
            public_base_url=public_base_url,
            preview_base_url=r.url("PREVIEW_BASE_URL", public_base_url + "/preview/"),
            nominatim_url=r.url("NOMINATIM_URL", "https://nominatim.openstreetmap.org").rstrip("/"),
            nominatim_user_agent=r.opt("NOMINATIM_USER_AGENT") or DEFAULT_USER_AGENT,
            overture_release=r.opt("OVERTURE_RELEASE") or config.OVERTURE_RELEASE,
            google_places_api_key=r.opt("GOOGLE_PLACES_API_KEY"),
            serper_api_key=r.opt("SERPER_API_KEY"),
            brave_api_key=r.opt("BRAVE_API_KEY"),
            openai_api_key=r.opt("OPENAI_API_KEY"),
            anthropic_api_key=r.opt("ANTHROPIC_API_KEY"),
            llm_provider=llm_provider,
            llm_model=r.opt("LLM_MODEL"),
            hunter_api_key=r.opt("HUNTER_API_KEY"),
            apollo_api_key=r.opt("APOLLO_API_KEY"),
            resend_api_key=r.opt("RESEND_API_KEY"),
            twilio_account_sid=r.opt("TWILIO_ACCOUNT_SID"),
            twilio_auth_token=r.opt("TWILIO_AUTH_TOKEN"),
            twilio_from_number=r.opt("TWILIO_FROM_NUMBER"),
            smtp_host=r.opt("SMTP_HOST"),
            smtp_port=r.integer("SMTP_PORT", 587, minimum=1, maximum=65535),
            smtp_user=r.opt("SMTP_USER"),
            smtp_password=r.opt("SMTP_PASSWORD"),
            imap_host=r.opt("IMAP_HOST"),
            imap_port=r.integer("IMAP_PORT", 993, minimum=1, maximum=65535),
            imap_user=r.opt("IMAP_USER"),
            imap_password=r.opt("IMAP_PASSWORD"),
            stripe_secret_key=r.opt("STRIPE_SECRET_KEY"),
            stripe_webhook_secret=r.opt("STRIPE_WEBHOOK_SECRET"),
            stripe_payment_link=r.opt("STRIPE_PAYMENT_LINK"),
            offer=_offer_name(r.opt("OFFER")),
            cal_booking_url=r.opt("CAL_BOOKING_URL"),
            cloudflare_api_token=r.opt("CLOUDFLARE_API_TOKEN"),
            cloudflare_account_id=r.opt("CLOUDFLARE_ACCOUNT_ID"),
            reply_webhook_secret=r.opt("REPLY_WEBHOOK_SECRET"),
            operator_business_name=r.opt("OPERATOR_BUSINESS_NAME"),
            operator_postal_address=r.opt("OPERATOR_POSTAL_ADDRESS"),
            operator_reply_email=r.opt("OPERATOR_REPLY_EMAIL"),
            operator_sender_name=r.opt("OPERATOR_SENDER_NAME"),
            api_token=check_api_token(r.opt("API_TOKEN")),
            cors_origins=r.origins("CORS_ORIGINS"),
            trusted_proxies=r.networks("TRUSTED_PROXIES"),
            scheduler_interval_s=r.number("SCHEDULER_INTERVAL_S", 60.0, minimum=0.05),
            # Not format-checked here (a bad value only disables alerts, and the error must never echo it); the
            # dashboard refuses anything but an http(s) URL.
            alert_webhook_url=r.opt("ALERT_WEBHOOK_URL"),
            secret_key=check_secret_key(r.opt("SECRET_KEY")),
        )

    def allows_origin(self, origin: str | None) -> bool:
        """Whether a browser page on ``origin`` (an ``Origin`` header) may call the API: listed in CORS_ORIGINS, or a
        deployment or branch address (``https://<label>.<project>.pages.dev``) of a listed Cloudflare Pages project,
        where only that project can publish. Without API_TOKEN (requests from this machine need no key) only listed
        origins count."""
        normalized = normalize_origin(origin) if origin is not None else None
        if normalized is None:
            return False
        if normalized in self.cors_origins:
            return True
        match = _PAGES_DEPLOYMENT.fullmatch(normalized)
        return bool(match and self.api_token and f"https://{match['project']}" in self.cors_origins)

    @property
    def frame_origins(self) -> tuple[str, ...]:
        """CSP ``frame-ancestors`` sources for the pages :meth:`allows_origin` accepts."""
        out = list(self.cors_origins)
        if self.api_token:
            out += [f"https://*.{origin.removeprefix('https://')}" for origin in self.cors_origins
                    if _PAGES_PROJECT.fullmatch(origin)]
        return tuple(out)

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    def redacted(self) -> dict[str, Any]:
        """All settings as a dict safe to log or show: secrets become ``"<set>"``/None, URL passwords ``***``."""
        out: dict[str, Any] = {}
        for f in fields(self):
            value = getattr(self, f.name)
            if f.name in SECRET_FIELDS:
                out[f.name] = "<set>" if value else None
            elif f.name in URL_WITH_CREDENTIALS_FIELDS:
                out[f.name] = mask_url_password(value) if value else value
            else:
                out[f.name] = value
        return out


#: ``scheme://user:`` followed by everything up to the LAST ``@``. SQLAlchemy accepts unencoded ``/``, ``#``
#: and ``?`` in a password (urllib would end the host part there), and redis-py's urllib parsing accepts an
#: unencoded ``@``; masking through the last ``@`` hides the password under either reading.
_URL_PASSWORD = re.compile(r"^(?P<prefix>[A-Za-z][A-Za-z0-9+.-]*://[^:/?#@]*:)(?P<password>.*)@", re.DOTALL)


def mask_url_password(url: str) -> str:
    """Replace the password in ``scheme://user:password@host/...`` with ``***`` (URLs without one are unchanged)."""
    match = _URL_PASSWORD.match(url)
    if match is None:
        return url
    return match["prefix"] + "***" + url[match.end("password"):]


_ORIGIN = re.compile(r"^(?P<scheme>https?)://(?P<host>\[[0-9a-fA-F:.]+\]|[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)"
                     r"(?::(?P<port>\d{1,5}))?/?$", re.IGNORECASE)
_DEFAULT_PORTS = {"http": "80", "https": "443"}
#: A Cloudflare Pages project's own address, and one of its deployment or branch addresses (normalized origins).
_PAGES_PROJECT = re.compile(r"https://[a-z0-9-]+\.pages\.dev")
_PAGES_DEPLOYMENT = re.compile(r"https://[a-z0-9-]+\.(?P<project>[a-z0-9-]+\.pages\.dev)")


def normalize_origin(value: str) -> str | None:
    """``scheme://host[:port]`` in lower case without a default port, or None for anything that is not an exact
    http(s) origin (wildcards, paths, queries, credentials). Browsers send the ``Origin`` header in this form."""
    match = _ORIGIN.match(value.strip())
    if match is None:
        return None
    scheme, host, port = match["scheme"].lower(), match["host"].lower(), match["port"]
    if port is not None and (int(port) > 65535 or int(port) == 0):
        return None
    suffix = "" if port is None or port == _DEFAULT_PORTS[scheme] else f":{int(port)}"
    return f"{scheme}://{host}{suffix}"


def parse_bool(raw: str, name: str = "value") -> bool:
    """Parse 1/true/yes/on and 0/false/no/off (any case); anything else is a ``ValueError``."""
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ValueError(f"{name} must be one of 1/true/yes/on or 0/false/no/off, got {raw!r}")


def parse_dotenv(text: str) -> dict[str, str]:
    """Minimal ``.env`` parser: ``KEY=VALUE`` lines, optional ``export``, ``#`` comments, quoted values.

    Double-quoted values understand ``\\n``, ``\\t``, ``\\"`` and ``\\\\``; single-quoted values are
    literal; either may be followed by whitespace and a ``# comment``. An unquoted value ends at
    whitespace followed by ``#``. A leading byte order mark is ignored. Lines that are not
    assignments are ignored.
    """
    out: dict[str, str] = {}
    for raw_line in text.removeprefix(_BOM).splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not key or not (key.replace("_", "a").isalnum() and not key[0].isdigit()):
            continue
        out[key] = _dotenv_value(value.strip())
    return out


#: U+FEFF, the byte order mark Notepad and PowerShell 5 write before the first key.
_BOM = "\N{ZERO WIDTH NO-BREAK SPACE}"
_INLINE_COMMENT = re.compile(r"\s#")


def _dotenv_value(value: str) -> str:
    quote = value[:1]
    if quote in ('"', "'"):
        end = _closing_quote(value, quote)
        if end != -1:
            rest = value[end + 1:].lstrip()
            if not rest or rest.startswith("#"):
                inner = value[1:end]
                return _unescape_double_quoted(inner) if quote == '"' else inner
        # unterminated, or text after the closing quote: read it as an unquoted value
    comment = _INLINE_COMMENT.search(value)
    return value[:comment.start()].rstrip() if comment else value


def _closing_quote(value: str, quote: str) -> int:
    """Index of the quote closing ``value[0]``, or -1. Double quotes skip backslash escapes."""
    i = 1
    while i < len(value):
        ch = value[i]
        if ch == "\\" and quote == '"':
            i += 2
            continue
        if ch == quote:
            return i
        i += 1
    return -1


def _unescape_double_quoted(value: str) -> str:
    escapes = {"n": "\n", "t": "\t", '"': '"', "\\": "\\"}
    out: list[str] = []
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value) and value[i + 1] in escapes:
            out.append(escapes[value[i + 1]])
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _offer_name(raw: str | None) -> str:
    """OFFER, checked against the offers in wse.config at startup so a typo never reaches the claim page."""
    name = (raw or "care").strip().lower()
    offers = config.settings()["pricing"]["offers"]
    if name not in offers:
        raise ValueError(f"OFFER must be one of {', '.join(sorted(offers))}, got {raw!r}")
    return name


class _Reader:
    """Typed accessors over the merged environment. Empty strings count as unset."""

    def __init__(self, src: Mapping[str, str]) -> None:
        self._src = src

    def opt(self, name: str) -> str | None:
        value = self._src.get(name)
        if value is None:
            return None
        value = value.strip()
        return value or None

    def boolean(self, name: str, default: bool) -> bool:
        raw = self.opt(name)
        return default if raw is None else parse_bool(raw, name)

    def integer(self, name: str, default: int, *, minimum: int | None = None, maximum: int | None = None) -> int:
        raw = self.opt(name)
        if raw is None:
            return default
        try:
            value = int(raw)
        except ValueError:
            raise ValueError(f"{name} must be an integer, got {raw!r}") from None
        if minimum is not None and value < minimum:
            raise ValueError(f"{name} must be >= {minimum}, got {value}")
        if maximum is not None and value > maximum:
            raise ValueError(f"{name} must be <= {maximum}, got {value}")
        return value

    def number(self, name: str, default: float, *, minimum: float | None = None) -> float:
        raw = self.opt(name)
        if raw is None:
            return default
        try:
            value = float(raw)
        except ValueError:
            raise ValueError(f"{name} must be a number, got {raw!r}") from None
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError(f"{name} must be finite, got {raw!r}")
        if minimum is not None and value < minimum:
            raise ValueError(f"{name} must be >= {minimum}, got {value}")
        return value

    def url(self, name: str, default: str) -> str:
        value = self.opt(name) or default
        if not value.startswith(("http://", "https://")):
            raise ValueError(f"{name} must be an http(s) URL, got {value!r}")
        return value

    def origins(self, name: str) -> tuple[str, ...]:
        """Comma-separated exact origins (``scheme://host[:port]``), normalized; empty when unset."""
        raw = self.opt(name)
        if raw is None:
            return ()
        out: list[str] = []
        for part in raw.split(","):
            item = part.strip()
            if not item:
                continue
            origin = normalize_origin(item)
            if origin is None:
                raise ValueError(f"{name} must list exact origins such as https://app.example.com "
                                 f"(no wildcard, path or query), got {item!r}")
            if origin not in out:
                out.append(origin)
        return tuple(out)

    def networks(self, name: str) -> tuple[str, ...]:
        """Comma-separated IP addresses or CIDR networks, normalized (``127.0.0.1`` -> ``127.0.0.1/32``, host bits
        dropped); empty when unset."""
        raw = self.opt(name)
        if raw is None:
            return ()
        out: list[str] = []
        for part in raw.split(","):
            item = part.strip()
            if not item:
                continue
            try:
                network = str(ipaddress.ip_network(item, strict=False))
            except ValueError:
                raise ValueError(f"{name} must list IP addresses or networks such as 10.0.0.0/8 or 127.0.0.1, "
                                 f"got {item!r}") from None
            if network not in out:
                out.append(network)
        return tuple(out)


# ------------------------------------------------------------------------------------------------ dashboard values
#: Settings the owner may change from the dashboard (``PATCH /api/settings``): env-style name -> attribute. Left out
#: on purpose: DATABASE_URL, REDIS_URL, API_TOKEN, CORS_ORIGINS and SECRET_KEY (:data:`LOCKED_KEYS`: a wrong value
#: could lock the owner out of the dashboard, or needs a restart) and the tuning knobs (concurrency, timeouts).
DASHBOARD_KEYS: Mapping[str, str] = {
    name: name.lower() for name in (
        "OPERATOR_BUSINESS_NAME", "OPERATOR_SENDER_NAME", "OPERATOR_POSTAL_ADDRESS", "OPERATOR_REPLY_EMAIL",
        "PUBLIC_BASE_URL", "PREVIEW_BASE_URL", "DRY_RUN", "REQUIRE_APPROVAL", "DAILY_SEND_CAP", "CAL_BOOKING_URL",
        "STRIPE_PAYMENT_LINK", "LLM_PROVIDER", "LLM_MODEL", "SMTP_HOST", "SMTP_PORT", "SMTP_USER",
        "SMTP_PASSWORD", "IMAP_HOST", "IMAP_PORT", "IMAP_USER", "IMAP_PASSWORD", "RESEND_API_KEY", "BRAVE_API_KEY",
        "SERPER_API_KEY", "GOOGLE_PLACES_API_KEY",
        "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HUNTER_API_KEY", "APOLLO_API_KEY", "STRIPE_SECRET_KEY",
        "STRIPE_WEBHOOK_SECRET", "REPLY_WEBHOOK_SECRET", "TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN",
        "TWILIO_FROM_NUMBER", "CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "ALERT_WEBHOOK_URL",
    )
}
#: Dashboard values that are write-only: encrypted at rest, never returned by the API, never logged.
DASHBOARD_SECRET_KEYS = frozenset({
    "SMTP_PASSWORD", "IMAP_PASSWORD", "RESEND_API_KEY", "BRAVE_API_KEY", "SERPER_API_KEY", "GOOGLE_PLACES_API_KEY",
    "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HUNTER_API_KEY", "APOLLO_API_KEY", "STRIPE_SECRET_KEY",
    "STRIPE_WEBHOOK_SECRET",
    "REPLY_WEBHOOK_SECRET", "TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM_NUMBER", "CLOUDFLARE_API_TOKEN",
    "CLOUDFLARE_ACCOUNT_ID", "ALERT_WEBHOOK_URL",
})
#: Never editable from the dashboard (a PATCH naming one is refused with 422).
LOCKED_KEYS = frozenset({"DATABASE_URL", "REDIS_URL", "API_TOKEN", "CORS_ORIGINS", "SECRET_KEY"})
#: Longest value the dashboard stores for one setting.
DASHBOARD_VALUE_MAX = 2000


def parse_dashboard_value(key: str, raw: str) -> Any:
    """Parse one dashboard value with the same rules :meth:`Settings.from_env` applies to the variable ``key``.
    Raises ``KeyError`` for a key the dashboard may not set and ``ValueError`` (naming the key, never echoing a
    secret) for a value that does not parse."""
    if key not in DASHBOARD_KEYS:
        raise KeyError(key)
    r = _Reader({key: raw})
    if key in ("DRY_RUN", "REQUIRE_APPROVAL"):
        return r.boolean(key, True)
    if key == "DAILY_SEND_CAP":
        return r.integer(key, 25, minimum=0, maximum=MAX_DAILY_SEND_CAP)
    if key == "SMTP_PORT":
        return r.integer(key, 587, minimum=1, maximum=65535)
    if key == "IMAP_PORT":
        return r.integer(key, 993, minimum=1, maximum=65535)
    if key == "PUBLIC_BASE_URL":
        return r.url(key, "http://localhost:8000").rstrip("/")
    if key == "PREVIEW_BASE_URL":
        return r.url(key, "http://localhost:8000/preview/")
    if key == "LLM_PROVIDER":
        value = (r.opt(key) or "auto").lower()
        if value not in LLM_PROVIDERS:
            raise ValueError(f"LLM_PROVIDER must be one of {', '.join(LLM_PROVIDERS)}")
        return value
    return r.opt(key)


def apply_dashboard_values(base: Settings, values: Mapping[str, str]) -> Settings:
    """``base`` with the dashboard's values on top (the dashboard wins). Empty values are skipped (unset, as in
    ``.env``). A PUBLIC_BASE_URL from the dashboard also moves PREVIEW_BASE_URL when ``base`` derived it from its
    own PUBLIC_BASE_URL (``PUBLIC_BASE_URL + "/preview/"``, the from_env default). Raises like
    :func:`parse_dashboard_value`."""
    changes: dict[str, Any] = {}
    for key, raw in values.items():
        if raw is None or not str(raw).strip():
            continue
        changes[DASHBOARD_KEYS[key]] = parse_dashboard_value(key, str(raw))
    if not changes:
        return base
    public = changes.get("public_base_url")
    if (isinstance(public, str) and "preview_base_url" not in changes
            and base.preview_base_url == base.public_base_url.rstrip("/") + "/preview/"):
        changes["preview_base_url"] = public + "/preview/"
    return replace(base, **changes)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings, read once from the environment (see :func:`reset_settings_cache`)."""
    return Settings.from_env()


def reset_settings_cache() -> None:
    """Forget the cached settings so the next :func:`get_settings` re-reads the environment (tests)."""
    get_settings.cache_clear()

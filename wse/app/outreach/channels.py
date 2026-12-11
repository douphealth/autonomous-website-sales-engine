"""Outbound channels behind one async interface: dry run, SMTP, Resend (email) and Twilio (SMS).

Every provider is injectable (``http=`` an ``httpx.AsyncClient``, ``smtp_factory=`` an SMTP constructor), so
tests run offline. Errors never carry credentials, addresses or provider response text: only the HTTP status
and the provider's error *code*.

Provider references (checked 2026-11-30):

* Resend send email: https://resend.com/docs/api-reference/emails/send-email
  (``POST https://api.resend.com/emails``, Bearer key, JSON ``from``/``to``/``subject``/``text``/``reply_to``/
  ``headers``, ``Idempotency-Key`` header up to 256 chars, response ``{"id": ...}``).
* Twilio Messages: https://www.twilio.com/docs/messaging/api/message-resource and
  https://www.twilio.com/docs/usage/requests-to-twilio (``POST /2010-04-01/Accounts/{AccountSid}/Messages.json``,
  form ``To``/``From``/``Body``, HTTP Basic with Account SID and Auth Token, response ``sid``).
* SMTP: stdlib ``smtplib`` run in a worker thread, STARTTLS (or implicit TLS on 465) with
  ``ssl.create_default_context()``; certificate and hostname checks are never relaxed and there is no
  plaintext fallback.

Failure classes (``ChannelError``): *transient* only when nothing can have been delivered (no connection,
an explicit 429/5xx, an SMTP 4xx reply, a failure before the message was handed over); *delivery unknown* when
the request may have been accepted (read timeout, protocol error or disconnect after the request was written,
SMTP disconnect or timeout during the transaction). Twilio's Messages API has no idempotency key, and Resend's
Idempotency-Key only lasts 24 hours, so an unknown delivery is never retried automatically.

Cold outreach: each channel says whether its provider allows first-contact pitches (``cold_outreach``). Resend's
Acceptable Use Policy (https://resend.com/legal/acceptable-use, checked 2026-12-09) prohibits "unsolicited messages
of any kind, including cold outreach, purchased lists, or scraped contact data", with no exceptions, so
:class:`ResendChannel` carries only the after-sale welcome email; pitches and follow-ups need SMTP (the operator's
own mailbox). The send step enforces it (:func:`wse.app.outreach.orchestrator.send_due`).
"""
from __future__ import annotations

import asyncio
import email.message
import email.utils
import re
import smtplib
import ssl
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

import httpx

from ...text import phone_key
from ..models import Channel
from ..settings import Settings
from .errors import ChannelError, ConfigError

RESEND_API = "https://api.resend.com"
TWILIO_API = "https://api.twilio.com"
_TWILIO_SID = re.compile(r"^AC[0-9a-fA-F]{32}$")
_HEADER_UNSAFE = re.compile(r"[\r\n\x00]")


@dataclass(frozen=True, slots=True)
class OutboundMessage:
    """One rendered message, ready for a channel."""

    message_id: str
    channel: Channel
    to: str
    body: str
    subject: str | None = None
    from_email: str | None = None
    from_name: str | None = None
    reply_to: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict)
    idempotency_key: str | None = None


@dataclass(frozen=True, slots=True)
class SendResult:
    provider: str
    provider_message_id: str | None
    dry_run: bool = False


@runtime_checkable
class OutreachChannel(Protocol):
    """Async sender. ``channels`` lists the message channels it accepts."""

    provider: str
    channels: frozenset[Channel]
    #: The provider allows cold outreach (a first-contact pitch and its follow-ups) through this channel.
    cold_outreach: bool

    async def send(self, message: OutboundMessage) -> SendResult: ...


def e164(phone: str | None) -> str | None:
    """+1XXXXXXXXXX for a valid NANP number, else None."""
    digits = phone_key(phone or "")
    return "+1" + digits if digits else None


def _safe_header(value: str) -> str:
    if _HEADER_UNSAFE.search(value):
        raise ChannelError("header value contains a line break", transient=False)
    return value


def _status_error(provider: str, response: httpx.Response, code: object = None) -> ChannelError:
    transient = response.status_code == 429 or response.status_code >= 500
    suffix = f" ({code})" if code not in (None, "") else ""
    return ChannelError(f"{provider} HTTP {response.status_code}{suffix}", transient=transient,
                        status_code=response.status_code)


def _json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


class DryRunChannel:
    """Records messages and sends nothing. Used for every message while DRY_RUN is on."""

    provider = "dry_run"
    channels: frozenset[Channel] = frozenset(Channel)
    cold_outreach = True  # sends nothing

    def __init__(self) -> None:
        self.sent: list[OutboundMessage] = []

    async def send(self, message: OutboundMessage) -> SendResult:
        self.sent.append(message)
        return SendResult(provider=self.provider, provider_message_id=f"dry-run-{message.message_id}", dry_run=True)


SmtpFactory = Callable[[str, int, float, ssl.SSLContext], smtplib.SMTP]


def _default_smtp_factory(host: str, port: int, timeout: float, context: ssl.SSLContext) -> smtplib.SMTP:
    if port == 465:
        return smtplib.SMTP_SSL(host, port, timeout=timeout, context=context)
    return smtplib.SMTP(host, port, timeout=timeout)


def build_email(message: OutboundMessage) -> email.message.EmailMessage:
    """RFC 5322 message with Message-ID ``<message_id@sender-domain>`` (inbound replies are matched on it)."""
    if not message.from_email:
        raise ChannelError("no sender address configured", transient=False)
    msg = email.message.EmailMessage()
    try:
        msg["From"] = email.utils.formataddr((message.from_name or "", message.from_email))
        msg["To"] = message.to
        msg["Subject"] = _safe_header(message.subject or "")
        if message.reply_to:
            msg["Reply-To"] = message.reply_to
        domain = message.from_email.rsplit("@", 1)[-1]
        msg["Message-ID"] = f"<{message.message_id}@{domain}>"
        msg["Date"] = email.utils.formatdate(localtime=False, usegmt=True)
        for name, value in message.headers.items():
            msg[_safe_header(name)] = _safe_header(value)
    except (ValueError, TypeError) as exc:
        raise ChannelError(f"invalid email header ({type(exc).__name__})", transient=False) from None
    msg.set_content(message.body)
    return msg


class SmtpChannel:
    """stdlib SMTP in a worker thread. Port 465 uses implicit TLS; any other port requires STARTTLS."""

    provider = "smtp"
    channels: frozenset[Channel] = frozenset({Channel.EMAIL})
    cold_outreach = True  # the operator's own mailbox: their provider's terms and the law (CAN-SPAM) apply

    def __init__(self, host: str, port: int = 587, user: str | None = None, password: str | None = None, *,
                 timeout: float = 30.0, smtp_factory: SmtpFactory | None = None) -> None:
        self._host = host
        self._port = port
        self._user = user
        self._password = password
        self._timeout = timeout
        self._factory = smtp_factory or _default_smtp_factory

    def _send_sync(self, msg: email.message.EmailMessage, phase: list[str]) -> None:
        """``phase[0]``: "connect" until the message is handed to ``send_message``, then "send", then "sent"."""
        context = ssl.create_default_context()  # verifies certificates and hostnames
        try:
            with self._factory(self._host, self._port, self._timeout, context) as smtp:
                if self._port != 465:
                    smtp.starttls(context=context)  # raises SMTPNotSupportedError: never fall back to plaintext
                if self._user and self._password:
                    smtp.login(self._user, self._password)
                phase[0] = "send"
                smtp.send_message(msg)
                phase[0] = "sent"
        except (smtplib.SMTPException, OSError):
            if phase[0] == "sent":
                return  # the server accepted the message; only QUIT/close failed
            raise

    async def send(self, message: OutboundMessage) -> SendResult:
        msg = build_email(message)
        phase = ["connect"]
        try:
            await asyncio.to_thread(self._send_sync, msg, phase)
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPAuthenticationError,
                smtplib.SMTPNotSupportedError) as exc:  # explicit refusals: nothing was accepted
            raise ChannelError(f"smtp rejected the message ({type(exc).__name__})", transient=False) from None
        except smtplib.SMTPResponseException as exc:  # an explicit reply code: nothing was accepted
            raise ChannelError(f"smtp error {exc.smtp_code}", transient=400 <= exc.smtp_code < 500) from None
        except (smtplib.SMTPException, OSError) as exc:  # disconnects, timeouts, TLS and DNS failures
            name = type(exc).__name__
            if phase[0] == "send":  # the transaction had started: the server may have queued the message
                raise ChannelError(f"smtp delivery unknown ({name})", transient=False, delivery_unknown=True) from None
            if isinstance(exc, ssl.SSLError):  # certificate/handshake problems need the operator
                raise ChannelError(f"smtp rejected the message ({name})", transient=False) from None
            raise ChannelError(f"smtp unavailable ({name})", transient=True) from None
        return SendResult(provider=self.provider, provider_message_id=str(msg["Message-ID"]))


class ResendChannel:
    """Resend ``POST /emails`` with the message's idempotency key. Never used for pitches: Resend's policy
    prohibits cold outreach (see the module docstring)."""

    provider = "resend"
    channels: frozenset[Channel] = frozenset({Channel.EMAIL})
    cold_outreach = False

    def __init__(self, api_key: str, *, http: httpx.AsyncClient | None = None, base_url: str = RESEND_API,
                 timeout: float = 15.0) -> None:
        self._key = api_key
        self._http = http
        self._base = base_url.rstrip("/")
        self._timeout = timeout

    async def send(self, message: OutboundMessage) -> SendResult:
        if not message.from_email:
            raise ChannelError("no sender address configured", transient=False)
        payload: dict[str, Any] = {
            "from": email.utils.formataddr((message.from_name or "", message.from_email)),
            "to": [message.to],
            "subject": _safe_header(message.subject or ""),
            "text": message.body,
        }
        if message.reply_to:
            payload["reply_to"] = message.reply_to
        if message.headers:
            payload["headers"] = {_safe_header(k): _safe_header(v) for k, v in message.headers.items()}
        headers = {"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"}
        if message.idempotency_key:
            headers["Idempotency-Key"] = message.idempotency_key[:256]
        response = await _post(self._http, self._timeout, f"{self._base}/emails", "resend", json=payload,
                               headers=headers)
        data = _json_object(response)
        if response.status_code >= 300:
            raise _status_error("resend", response, data.get("name"))
        provider_id = data.get("id")
        if not isinstance(provider_id, str) or not provider_id:
            raise ChannelError("resend response has no id", transient=False, status_code=response.status_code)
        return SendResult(provider=self.provider, provider_message_id=provider_id)


class TwilioSmsChannel:
    """Twilio Programmable Messaging. Callers must have checked SMS consent first (see guards.sms_consent)."""

    provider = "twilio"
    channels: frozenset[Channel] = frozenset({Channel.SMS})
    cold_outreach = True  # SMS goes only to contacts with recorded consent (guards.sms_consent), never cold

    def __init__(self, account_sid: str, auth_token: str, from_number: str, *, http: httpx.AsyncClient | None = None,
                 base_url: str = TWILIO_API, timeout: float = 15.0) -> None:
        if not _TWILIO_SID.fullmatch(account_sid):
            raise ConfigError("TWILIO_ACCOUNT_SID must look like AC followed by 32 hex characters")
        self._sid = account_sid
        self._token = auth_token
        self._from = from_number
        self._http = http
        self._base = base_url.rstrip("/")
        self._timeout = timeout

    async def send(self, message: OutboundMessage) -> SendResult:
        to = e164(message.to)
        if to is None:
            raise ChannelError("recipient is not a valid US phone number", transient=False)
        url = f"{self._base}/2010-04-01/Accounts/{self._sid}/Messages.json"
        response = await _post(self._http, self._timeout, url, "twilio",
                               data={"To": to, "From": self._from, "Body": message.body},
                               auth=(self._sid, self._token))
        data = _json_object(response)
        if response.status_code >= 500:
            # Twilio takes no idempotency key and a gateway error may come after the message was created, so a
            # retry could text the business twice. Regression: 5xx was retried; now it waits for the operator's
            # check (Delivery unknown), like a timeout after the request was written.
            raise ChannelError(f"twilio delivery unknown (HTTP {response.status_code})", transient=False,
                               delivery_unknown=True, status_code=response.status_code)
        if response.status_code >= 300:
            raise _status_error("twilio", response, data.get("code"))
        sid = data.get("sid")
        if not isinstance(sid, str) or not sid:
            raise ChannelError("twilio response has no sid", transient=False, status_code=response.status_code)
        return SendResult(provider=self.provider, provider_message_id=sid)


#: httpx failures that happen before any byte of the request reached the provider: safe to retry.
NOT_SENT_ERRORS: tuple[type[httpx.HTTPError], ...] = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout,
                                                      httpx.UnsupportedProtocol, httpx.ProxyError)


async def _post(http: httpx.AsyncClient | None, limit_s: float, url: str, provider: str,
                **kwargs: Any) -> httpx.Response:
    """POST with an httpx request timeout of ``limit_s`` seconds. Connection failures become transient
    ChannelErrors; any other transport failure (read timeout, protocol error after the request was written...)
    is ``delivery_unknown``: the provider may have accepted the message."""
    try:
        if http is not None:
            return await http.post(url, timeout=limit_s, **kwargs)
        async with httpx.AsyncClient(timeout=limit_s) as client:
            return await client.post(url, **kwargs)
    except NOT_SENT_ERRORS as exc:
        raise ChannelError(f"{provider} unreachable ({type(exc).__name__})", transient=True) from None
    except httpx.HTTPError as exc:
        raise ChannelError(f"{provider} delivery unknown ({type(exc).__name__})", transient=False,
                           delivery_unknown=True) from None


def build_channels(settings: Settings, *, http: httpx.AsyncClient | None = None,
                   smtp_factory: SmtpFactory | None = None) -> dict[Channel, OutreachChannel]:
    """Channels for the current settings. DRY_RUN: one :class:`DryRunChannel` for everything. Live email: SMTP
    when SMTP_HOST is set (it may carry pitches), else Resend when RESEND_API_KEY is set (the welcome email only:
    the send step holds pitches back from it); Twilio when its SID, token and number are all set."""
    if settings.dry_run:
        dry = DryRunChannel()
        return {Channel.EMAIL: dry, Channel.SMS: dry}
    out: dict[Channel, OutreachChannel] = {}
    timeout = max(settings.http_timeout_s, 5.0)
    if settings.smtp_host:
        out[Channel.EMAIL] = SmtpChannel(settings.smtp_host, settings.smtp_port, settings.smtp_user,
                                         settings.smtp_password, timeout=max(timeout, 30.0), smtp_factory=smtp_factory)
    elif settings.resend_api_key:
        out[Channel.EMAIL] = ResendChannel(settings.resend_api_key, http=http, timeout=timeout)
    if settings.twilio_account_sid and settings.twilio_auth_token and settings.twilio_from_number:
        out[Channel.SMS] = TwilioSmsChannel(settings.twilio_account_sid, settings.twilio_auth_token,
                                            settings.twilio_from_number, http=http, timeout=timeout)
    return out


__all__ = [
    "DryRunChannel", "OutboundMessage", "OutreachChannel", "ResendChannel", "SendResult", "SmtpChannel",
    "SmtpFactory", "TwilioSmsChannel", "build_channels", "build_email", "e164",
]

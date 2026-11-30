"""Signed unsubscribe tokens for ``{public_base_url}/u/<token>`` links.

A token names one outreach message (its 32-hex id) and carries a truncated HMAC-SHA256 over it. The key is
derived from ``REPLY_WEBHOOK_SECRET`` (or, when that is unset, ``STRIPE_WEBHOOK_SECRET``) with a fixed label,
so the token never reveals the secret and cannot be replayed as a webhook signature. The token holds no
address or name: the server looks the message up to find who to suppress.

Without any secret, DRY_RUN previews get an ``unsigned.<id>`` placeholder that never verifies; live sends
re-check the link and are blocked until a secret is configured and the message is re-rendered (orchestrator.rerender).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re

from ..settings import Settings
from .errors import ConfigError

_LABEL = b"wse-unsubscribe-v1"
_MESSAGE_ID = re.compile(r"^[0-9a-f]{32}$")
_TOKEN = re.compile(r"^(?P<mid>[0-9a-f]{32})\.(?P<sig>[A-Za-z0-9_-]{22})$")
UNSIGNED_PREFIX = "unsigned."
#: Matches the token part of an unsubscribe link inside a message body.
LINK_TOKEN = re.compile(r"/u/(?P<token>(?:[0-9a-f]{32}\.[A-Za-z0-9_-]{22})|(?:unsigned\.[0-9a-f]{32}))(?![\w.-])")


class MissingSecretError(ConfigError):
    """No secret is configured to sign unsubscribe tokens (set REPLY_WEBHOOK_SECRET)."""


def _key(settings: Settings) -> bytes | None:
    secret = settings.reply_webhook_secret or settings.stripe_webhook_secret
    if not secret:
        return None
    return hmac.new(secret.encode("utf-8"), _LABEL, hashlib.sha256).digest()


def has_signing_secret(settings: Settings) -> bool:
    return _key(settings) is not None


def _sign(key: bytes, message_id: str) -> str:
    digest = hmac.new(key, message_id.encode("ascii"), hashlib.sha256).digest()[:16]
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def make_unsubscribe_token(message_id: str, settings: Settings) -> str:
    """Signed token for ``message_id`` (a 32-hex outreach message id). Raises :class:`MissingSecretError`."""
    if not _MESSAGE_ID.fullmatch(message_id):
        raise ValueError("message_id must be 32 lowercase hex characters")
    key = _key(settings)
    if key is None:
        raise MissingSecretError("set REPLY_WEBHOOK_SECRET to sign unsubscribe links")
    return f"{message_id}.{_sign(key, message_id)}"


def verify_unsubscribe_token(token: str, settings: Settings) -> str | None:
    """The message id a valid token names, else None (bad format, bad signature or no secret configured)."""
    match = _TOKEN.fullmatch(token.strip()) if isinstance(token, str) else None
    key = _key(settings)
    if match is None or key is None:
        return None
    message_id = match["mid"]
    return message_id if hmac.compare_digest(_sign(key, message_id), match["sig"]) else None


def unsubscribe_url(message_id: str, settings: Settings, *, allow_unsigned: bool = False) -> str:
    """``{public_base_url}/u/<token>``. With ``allow_unsigned`` and no secret, a placeholder that never verifies."""
    try:
        token = make_unsubscribe_token(message_id, settings)
    except MissingSecretError:
        if not allow_unsigned:
            raise
        token = UNSIGNED_PREFIX + message_id
    return f"{settings.public_base_url}/u/{token}"


def body_link_valid(body: str, message_id: str, settings: Settings) -> bool:
    """True when ``body`` holds an unsubscribe link whose token verifies for exactly this message."""
    prefix = f"{settings.public_base_url}/u/"
    for match in LINK_TOKEN.finditer(body):
        start = match.start("token") - len(prefix)
        if start < 0 or body[start:match.start("token")] != prefix:
            continue
        if verify_unsubscribe_token(match["token"], settings) == message_id:
            return True
    return False


__all__ = [
    "LINK_TOKEN", "MissingSecretError", "UNSIGNED_PREFIX", "body_link_valid", "has_signing_secret",
    "make_unsubscribe_token", "unsubscribe_url", "verify_unsubscribe_token",
]

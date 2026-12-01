"""Exceptions shared by the outreach package."""
from __future__ import annotations


class OutreachError(Exception):
    """Base class for outreach failures."""


class OutreachNotEligible(OutreachError):
    """The lead cannot be queued (wrong state, no contact, suppressed, duplicate sequence...).

    ``reason`` is a short machine-readable code; any lead state change made before raising (for example
    DISQUALIFIED/SUPPRESSED) is pending in the session and persists only if the caller commits.
    """

    def __init__(self, reason: str, message: str | None = None) -> None:
        super().__init__(message or reason)
        self.reason = reason


class ConfigError(OutreachError):
    """A required setting is missing or unsafe (for example a live Stripe key while DRY_RUN is on)."""


class WebhookAuthError(PermissionError):
    """A webhook failed authentication (missing secret, bad or stale signature). Map to HTTP 400/401."""


class ChannelError(OutreachError):
    """A provider refused or failed a send.

    ``transient``: nothing was delivered (connection never made, 429/5xx, SMTP 4xx); the message stays approved
    for a later run. ``delivery_unknown``: the request may have reached the provider (read timeout or disconnect
    after the request was written, SMTP failure after DATA); the message is never retried automatically.
    """

    def __init__(self, message: str, *, transient: bool, status_code: int | None = None,
                 delivery_unknown: bool = False) -> None:
        super().__init__(message)
        self.transient = transient and not delivery_unknown
        self.status_code = status_code
        self.delivery_unknown = delivery_unknown


__all__ = ["ChannelError", "ConfigError", "OutreachError", "OutreachNotEligible", "WebhookAuthError"]

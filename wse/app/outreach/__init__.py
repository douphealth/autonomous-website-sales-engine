"""Outreach engine: channels, pitch templates, queue/approve/send, follow-ups, inbound replies and payments.

Public entry points (see each module for details):

* :func:`queue_outreach`, :func:`approve`, :func:`send_due`, :func:`schedule_followups` (orchestrator)
* :func:`classify_reply`, :func:`handle_reply`, :func:`unsubscribe` (inbound)
* :func:`make_unsubscribe_token`, :func:`verify_unsubscribe_token` (tokens)
* :func:`create_checkout`, :func:`handle_stripe_event` (payments)
"""
from __future__ import annotations

from .channels import (
    DryRunChannel,
    OutboundMessage,
    OutreachChannel,
    ResendChannel,
    SendResult,
    SmtpChannel,
    TwilioSmsChannel,
    build_channels,
)
from .errors import ChannelError, ConfigError, OutreachError, OutreachNotEligible, WebhookAuthError
from .guards import record_sms_consent, sms_consent, suppress
from .inbound import (
    InboundReply,
    ReplyResult,
    UnsubscribeResult,
    handle_reply,
    process_reply,
    sign_generic,
    unsubscribe,
    verify_reply_signature,
)
from .intent import ReplyIntent, classify_reply, classify_reply_rules, strip_quoted
from .orchestrator import (
    SendReport,
    approve,
    cancel_pending,
    queue_outreach,
    rerender,
    schedule_followups,
    send_due,
)
from .payments import CheckoutResult, PaymentResult, create_checkout, handle_stripe_event
from .tokens import MissingSecretError, make_unsubscribe_token, unsubscribe_url, verify_unsubscribe_token

__all__ = [
    "ChannelError", "CheckoutResult", "ConfigError", "DryRunChannel", "InboundReply", "MissingSecretError",
    "OutboundMessage", "OutreachChannel", "OutreachError", "OutreachNotEligible", "PaymentResult", "ReplyIntent",
    "ReplyResult", "ResendChannel", "SendReport", "SendResult", "SmtpChannel", "TwilioSmsChannel",
    "UnsubscribeResult", "WebhookAuthError", "approve", "build_channels", "cancel_pending", "classify_reply",
    "classify_reply_rules", "create_checkout", "handle_reply", "handle_stripe_event", "make_unsubscribe_token",
    "process_reply", "queue_outreach", "record_sms_consent", "rerender", "schedule_followups", "send_due",
    "sign_generic",
    "sms_consent", "strip_quoted", "suppress", "unsubscribe", "unsubscribe_url", "verify_reply_signature",
    "verify_unsubscribe_token",
]

"""Initial campaign app schema: campaigns, leads, transitions, evidence, previews, outreach,
conversions, suppressions and the geocode cache.

Revision ID: 0001
Revises:
Create Date: 2026-11-30
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ID = sa.String(length=32)
ENUM = sa.String(length=32)
TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "campaigns",
        sa.Column("id", ID, nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("region_query", sa.String(length=500), nullable=False),
        sa.Column("region_label", sa.String(length=500), nullable=True),
        sa.Column("min_lon", sa.Float(), nullable=True),
        sa.Column("min_lat", sa.Float(), nullable=True),
        sa.Column("max_lon", sa.Float(), nullable=True),
        sa.Column("max_lat", sa.Float(), nullable=True),
        sa.Column("profession", sa.String(length=100), nullable=False),
        sa.Column("status", ENUM, nullable=False),
        sa.Column("dry_run", sa.Boolean(), nullable=False),
        sa.Column("limits", sa.JSON(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("started_at", TS, nullable=True),
        sa.Column("finished_at", TS, nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_campaigns")),
    )
    op.create_index(op.f("ix_campaigns_status"), "campaigns", ["status"], unique=False)

    op.create_table(
        "geocode_cache",
        sa.Column("query", sa.String(length=500), nullable=False),
        sa.Column("label", sa.String(length=500), nullable=True),
        sa.Column("min_lon", sa.Float(), nullable=True),
        sa.Column("min_lat", sa.Float(), nullable=True),
        sa.Column("max_lon", sa.Float(), nullable=True),
        sa.Column("max_lat", sa.Float(), nullable=True),
        sa.Column("raw", sa.JSON(), nullable=True),
        sa.Column("fetched_at", TS, nullable=False),
        sa.PrimaryKeyConstraint("query", name=op.f("pk_geocode_cache")),
    )

    op.create_table(
        "suppressions",
        sa.Column("id", ID, nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("value", sa.String(length=320), nullable=False),
        sa.Column("reason", sa.String(length=255), nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_suppressions")),
        sa.UniqueConstraint("kind", "value", name=op.f("uq_suppressions_kind_value")),
    )

    op.create_table(
        "business_leads",
        sa.Column("id", ID, nullable=False),
        sa.Column("campaign_id", ID, nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("source_id", sa.String(length=255), nullable=False),
        sa.Column("dedupe_key", sa.String(length=255), nullable=False),
        sa.Column("name", sa.String(length=300), nullable=False),
        sa.Column("slug", sa.String(length=200), nullable=False),
        sa.Column("category", sa.String(length=200), nullable=True),
        sa.Column("profession", sa.String(length=100), nullable=True),
        sa.Column("street", sa.String(length=300), nullable=True),
        sa.Column("city", sa.String(length=200), nullable=True),
        sa.Column("region", sa.String(length=200), nullable=True),
        sa.Column("postcode", sa.String(length=32), nullable=True),
        sa.Column("country", sa.String(length=8), nullable=True),
        sa.Column("lat", sa.Float(), nullable=True),
        sa.Column("lon", sa.Float(), nullable=True),
        sa.Column("phone", sa.String(length=64), nullable=True),
        sa.Column("email", sa.String(length=320), nullable=True),
        sa.Column("listed_website", sa.String(length=2048), nullable=True),
        sa.Column("socials", sa.JSON(), nullable=False),
        sa.Column("operating_status", sa.String(length=32), nullable=True),
        sa.Column("provenance", sa.JSON(), nullable=False),
        sa.Column("state", ENUM, nullable=False),
        sa.Column("state_changed_at", TS, nullable=False),
        sa.Column("reason_code", sa.String(length=64), nullable=True),
        sa.Column("retry_count", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", TS, nullable=True),
        sa.Column("website_status", ENUM, nullable=False),
        sa.Column("confidence_score", sa.Integer(), nullable=True),
        sa.Column("commercial_score", sa.Integer(), nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.CheckConstraint("confidence_score IS NULL OR (confidence_score >= 0 AND confidence_score <= 100)",
                           name=op.f("ck_business_leads_confidence_score_range")),
        sa.CheckConstraint("commercial_score IS NULL OR (commercial_score >= 0 AND commercial_score <= 100)",
                           name=op.f("ck_business_leads_commercial_score_range")),
        sa.CheckConstraint("retry_count >= 0", name=op.f("ck_business_leads_retry_count_nonnegative")),
        sa.ForeignKeyConstraint(["campaign_id"], ["campaigns.id"], ondelete="CASCADE",
                                name=op.f("fk_business_leads_campaign_id_campaigns")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_business_leads")),
        sa.UniqueConstraint("campaign_id", "dedupe_key", name=op.f("uq_business_leads_campaign_id_dedupe_key")),
        sa.UniqueConstraint("slug", name=op.f("uq_business_leads_slug")),
    )
    op.create_index(op.f("ix_business_leads_campaign_id"), "business_leads", ["campaign_id"], unique=False)
    op.create_index(op.f("ix_business_leads_state"), "business_leads", ["state"], unique=False)
    op.create_index(op.f("ix_business_leads_next_attempt_at"), "business_leads", ["next_attempt_at"], unique=False)
    op.create_index("ix_business_leads_campaign_state", "business_leads", ["campaign_id", "state"], unique=False)

    op.create_table(
        "conversion_events",
        sa.Column("id", ID, nullable=False),
        sa.Column("lead_id", ID, nullable=True),
        sa.Column("campaign_id", ID, nullable=True),
        sa.Column("kind", ENUM, nullable=False),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("external_id", sa.String(length=255), nullable=True),
        sa.Column("intent", sa.String(length=64), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.ForeignKeyConstraint(["campaign_id"], ["campaigns.id"], ondelete="SET NULL",
                                name=op.f("fk_conversion_events_campaign_id_campaigns")),
        sa.ForeignKeyConstraint(["lead_id"], ["business_leads.id"], ondelete="SET NULL",
                                name=op.f("fk_conversion_events_lead_id_business_leads")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_conversion_events")),
        sa.UniqueConstraint("external_id", name=op.f("uq_conversion_events_external_id")),
    )
    op.create_index(op.f("ix_conversion_events_campaign_id"), "conversion_events", ["campaign_id"], unique=False)
    op.create_index(op.f("ix_conversion_events_kind"), "conversion_events", ["kind"], unique=False)
    op.create_index(op.f("ix_conversion_events_lead_id"), "conversion_events", ["lead_id"], unique=False)

    op.create_table(
        "lead_transitions",
        sa.Column("id", ID, nullable=False),
        sa.Column("lead_id", ID, nullable=False),
        sa.Column("from_state", ENUM, nullable=True),
        sa.Column("to_state", ENUM, nullable=False),
        sa.Column("reason_code", sa.String(length=64), nullable=True),
        sa.Column("detail", sa.JSON(), nullable=False),
        sa.Column("at", TS, nullable=False),
        sa.ForeignKeyConstraint(["lead_id"], ["business_leads.id"], ondelete="CASCADE",
                                name=op.f("fk_lead_transitions_lead_id_business_leads")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_lead_transitions")),
    )
    op.create_index(op.f("ix_lead_transitions_lead_id"), "lead_transitions", ["lead_id"], unique=False)

    op.create_table(
        "outreach_messages",
        sa.Column("id", ID, nullable=False),
        sa.Column("lead_id", ID, nullable=False),
        sa.Column("campaign_id", ID, nullable=False),
        sa.Column("channel", sa.String(length=16), nullable=False),
        sa.Column("to_address", sa.String(length=320), nullable=False),
        sa.Column("subject", sa.String(length=500), nullable=True),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("variant", sa.String(length=64), nullable=True),
        sa.Column("touch", sa.Integer(), nullable=False),
        sa.Column("status", ENUM, nullable=False),
        sa.Column("dry_run", sa.Boolean(), nullable=False),
        sa.Column("provider", sa.String(length=64), nullable=True),
        sa.Column("provider_message_id", sa.String(length=255), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("scheduled_at", TS, nullable=True),
        sa.Column("sent_at", TS, nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.CheckConstraint("touch >= 1", name=op.f("ck_outreach_messages_touch_positive")),
        sa.ForeignKeyConstraint(["campaign_id"], ["campaigns.id"], ondelete="CASCADE",
                                name=op.f("fk_outreach_messages_campaign_id_campaigns")),
        sa.ForeignKeyConstraint(["lead_id"], ["business_leads.id"], ondelete="CASCADE",
                                name=op.f("fk_outreach_messages_lead_id_business_leads")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_outreach_messages")),
        sa.UniqueConstraint("idempotency_key", name=op.f("uq_outreach_messages_idempotency_key")),
    )
    op.create_index(op.f("ix_outreach_messages_campaign_id"), "outreach_messages", ["campaign_id"], unique=False)
    op.create_index(op.f("ix_outreach_messages_lead_id"), "outreach_messages", ["lead_id"], unique=False)
    op.create_index(op.f("ix_outreach_messages_provider_message_id"), "outreach_messages", ["provider_message_id"],
                    unique=False)
    op.create_index("ix_outreach_messages_status_scheduled", "outreach_messages", ["status", "scheduled_at"],
                    unique=False)

    op.create_table(
        "preview_sites",
        sa.Column("id", ID, nullable=False),
        sa.Column("lead_id", ID, nullable=False),
        sa.Column("slug", sa.String(length=200), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("template", sa.String(length=100), nullable=False),
        sa.Column("files", sa.JSON(), nullable=False),
        sa.Column("copy_source", sa.String(length=64), nullable=False),
        sa.Column("qa_passed", sa.Boolean(), nullable=False),
        sa.Column("qa_report", sa.JSON(), nullable=False),
        sa.Column("screenshot_desktop", sa.String(length=1024), nullable=True),
        sa.Column("screenshot_mobile", sa.String(length=1024), nullable=True),
        sa.Column("published_url", sa.String(length=2048), nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.ForeignKeyConstraint(["lead_id"], ["business_leads.id"], ondelete="CASCADE",
                                name=op.f("fk_preview_sites_lead_id_business_leads")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_preview_sites")),
        sa.UniqueConstraint("lead_id", "version", name=op.f("uq_preview_sites_lead_id_version")),
    )
    op.create_index(op.f("ix_preview_sites_lead_id"), "preview_sites", ["lead_id"], unique=False)
    op.create_index(op.f("ix_preview_sites_slug"), "preview_sites", ["slug"], unique=False)

    op.create_table(
        "verification_evidence",
        sa.Column("id", ID, nullable=False),
        sa.Column("lead_id", ID, nullable=False),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("subject", sa.String(length=2048), nullable=True),
        sa.Column("outcome", sa.String(length=64), nullable=False),
        sa.Column("detail", sa.JSON(), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("cost_usd", sa.Float(), nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.ForeignKeyConstraint(["lead_id"], ["business_leads.id"], ondelete="CASCADE",
                                name=op.f("fk_verification_evidence_lead_id_business_leads")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_verification_evidence")),
    )
    op.create_index(op.f("ix_verification_evidence_lead_id"), "verification_evidence", ["lead_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_verification_evidence_lead_id"), table_name="verification_evidence")
    op.drop_table("verification_evidence")
    op.drop_index(op.f("ix_preview_sites_slug"), table_name="preview_sites")
    op.drop_index(op.f("ix_preview_sites_lead_id"), table_name="preview_sites")
    op.drop_table("preview_sites")
    op.drop_index("ix_outreach_messages_status_scheduled", table_name="outreach_messages")
    op.drop_index(op.f("ix_outreach_messages_provider_message_id"), table_name="outreach_messages")
    op.drop_index(op.f("ix_outreach_messages_lead_id"), table_name="outreach_messages")
    op.drop_index(op.f("ix_outreach_messages_campaign_id"), table_name="outreach_messages")
    op.drop_table("outreach_messages")
    op.drop_index(op.f("ix_lead_transitions_lead_id"), table_name="lead_transitions")
    op.drop_table("lead_transitions")
    op.drop_index(op.f("ix_conversion_events_lead_id"), table_name="conversion_events")
    op.drop_index(op.f("ix_conversion_events_kind"), table_name="conversion_events")
    op.drop_index(op.f("ix_conversion_events_campaign_id"), table_name="conversion_events")
    op.drop_table("conversion_events")
    op.drop_index("ix_business_leads_campaign_state", table_name="business_leads")
    op.drop_index(op.f("ix_business_leads_next_attempt_at"), table_name="business_leads")
    op.drop_index(op.f("ix_business_leads_state"), table_name="business_leads")
    op.drop_index(op.f("ix_business_leads_campaign_id"), table_name="business_leads")
    op.drop_table("business_leads")
    op.drop_table("suppressions")
    op.drop_table("geocode_cache")
    op.drop_index(op.f("ix_campaigns_status"), table_name="campaigns")
    op.drop_table("campaigns")

"""Phase 7: dashboard-managed settings, small system state documents, the app's own event log (autopilot history,
audit rows, recent errors, backups) and the autopilot's campaign runs.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-30
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ID = sa.String(length=32)
TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "app_settings",
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("is_secret", sa.Boolean(), nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.PrimaryKeyConstraint("key", name=op.f("pk_app_settings")),
    )

    op.create_table(
        "system_state",
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("value", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.PrimaryKeyConstraint("key", name=op.f("pk_system_state")),
    )

    op.create_table(
        "app_events",
        sa.Column("id", ID, nullable=False),
        sa.Column("at", TS, nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("campaign_id", ID, nullable=True),
        sa.Column("keys", sa.JSON(), nullable=False),
        sa.Column("detail", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["campaign_id"], ["campaigns.id"], ondelete="SET NULL",
                                name=op.f("fk_app_events_campaign_id_campaigns")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_app_events")),
    )
    op.create_index("ix_app_events_source_at", "app_events", ["source", "at"], unique=False)

    op.create_table(
        "autopilot_runs",
        sa.Column("campaign_id", ID, nullable=False),
        sa.Column("region", sa.String(length=200), nullable=False),
        sa.Column("region_key", sa.String(length=200), nullable=False),
        sa.Column("profession", sa.String(length=100), nullable=False),
        sa.Column("started_at", TS, nullable=False),
        sa.Column("outcome", sa.String(length=32), nullable=True),
        sa.Column("handled_at", TS, nullable=True),
        sa.ForeignKeyConstraint(["campaign_id"], ["campaigns.id"], ondelete="CASCADE",
                                name=op.f("fk_autopilot_runs_campaign_id_campaigns")),
        sa.PrimaryKeyConstraint("campaign_id", name=op.f("pk_autopilot_runs")),
    )
    op.create_index("ix_autopilot_runs_pair", "autopilot_runs", ["region_key", "profession", "started_at"],
                    unique=False)
    op.create_index(op.f("ix_autopilot_runs_started_at"), "autopilot_runs", ["started_at"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_autopilot_runs_started_at"), table_name="autopilot_runs")
    op.drop_index("ix_autopilot_runs_pair", table_name="autopilot_runs")
    op.drop_table("autopilot_runs")
    op.drop_index("ix_app_events_source_at", table_name="app_events")
    op.drop_table("app_events")
    op.drop_table("system_state")
    op.drop_table("app_settings")

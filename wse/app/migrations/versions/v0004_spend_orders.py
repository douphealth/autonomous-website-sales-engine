"""Spend ledger (a reservation before every paid provider call) and customer orders (verified fulfilment).

Both are new tables: nothing existing changes, so the downgrade only drops them.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-12
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ID = sa.String(length=32)
TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "spend_ledger",
        sa.Column("id", ID, nullable=False),
        sa.Column("day", sa.String(length=10), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("purpose", sa.String(length=32), nullable=False),
        sa.Column("campaign_id", ID, nullable=True),
        sa.Column("autopilot", sa.Boolean(), nullable=False),
        sa.Column("amount_usd", sa.Float(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("settled_at", TS, nullable=True),
        sa.ForeignKeyConstraint(["campaign_id"], ["campaigns.id"], ondelete="SET NULL",
                                name=op.f("fk_spend_ledger_campaign_id_campaigns")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_spend_ledger")),
    )
    op.create_index("ix_spend_ledger_day_status", "spend_ledger", ["day", "status"])
    op.create_index(op.f("ix_spend_ledger_campaign_id"), "spend_ledger", ["campaign_id"])

    op.create_table(
        "orders",
        sa.Column("id", ID, nullable=False),
        sa.Column("lead_id", ID, nullable=False),
        sa.Column("campaign_id", ID, nullable=True),
        sa.Column("stage", sa.String(length=24), nullable=False),
        sa.Column("payment_ref", sa.String(length=255), nullable=True),
        sa.Column("amount_cents", sa.Integer(), nullable=True),
        sa.Column("currency", sa.String(length=3), nullable=True),
        sa.Column("build_marker", sa.String(length=32), nullable=False),
        sa.Column("final_files", sa.JSON(), nullable=False),
        sa.Column("delivered_url", sa.String(length=2048), nullable=True),
        sa.Column("steps", sa.JSON(), nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.ForeignKeyConstraint(["lead_id"], ["business_leads.id"], ondelete="CASCADE",
                                name=op.f("fk_orders_lead_id_business_leads")),
        sa.ForeignKeyConstraint(["campaign_id"], ["campaigns.id"], ondelete="SET NULL",
                                name=op.f("fk_orders_campaign_id_campaigns")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_orders")),
        sa.UniqueConstraint("lead_id", name=op.f("uq_orders_lead_id")),
    )
    op.create_index(op.f("ix_orders_campaign_id"), "orders", ["campaign_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_orders_campaign_id"), table_name="orders")
    op.drop_table("orders")
    op.drop_index(op.f("ix_spend_ledger_campaign_id"), table_name="spend_ledger")
    op.drop_index("ix_spend_ledger_day_status", table_name="spend_ledger")
    op.drop_table("spend_ledger")

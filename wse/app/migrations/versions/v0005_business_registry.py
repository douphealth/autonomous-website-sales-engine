"""Cross-campaign business registry: ``businesses``, ``business_keys`` and ``business_leads.business_id``.

Two new tables and one nullable column; nothing existing changes. Existing leads are linked by the scheduler
(:func:`wse.app.registry.link_unlinked`) after the upgrade, so this migration copies no data. The downgrade drops
the column and both tables.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-14
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ID = sa.String(length=32)
TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "businesses",
        sa.Column("id", ID, nullable=False),
        sa.Column("name", sa.String(length=300), nullable=False),
        sa.Column("city", sa.String(length=200), nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_businesses")),
    )
    op.create_table(
        "business_keys",
        sa.Column("key", sa.String(length=255), nullable=False),
        sa.Column("business_id", ID, nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.ForeignKeyConstraint(["business_id"], ["businesses.id"], ondelete="CASCADE",
                                name=op.f("fk_business_keys_business_id_businesses")),
        sa.PrimaryKeyConstraint("key", name=op.f("pk_business_keys")),
    )
    op.create_index(op.f("ix_business_keys_business_id"), "business_keys", ["business_id"])
    with op.batch_alter_table("business_leads") as batch:
        batch.add_column(sa.Column("business_id", ID, nullable=True))
        batch.create_foreign_key(op.f("fk_business_leads_business_id_businesses"), "businesses",
                                 ["business_id"], ["id"], ondelete="SET NULL")
        batch.create_index(op.f("ix_business_leads_business_id"), ["business_id"])


def downgrade() -> None:
    with op.batch_alter_table("business_leads") as batch:
        batch.drop_index(op.f("ix_business_leads_business_id"))
        batch.drop_constraint(op.f("fk_business_leads_business_id_businesses"), type_="foreignkey")
        batch.drop_column("business_id")
    op.drop_index(op.f("ix_business_keys_business_id"), table_name="business_keys")
    op.drop_table("business_keys")
    op.drop_table("businesses")

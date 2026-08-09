"""create discovery enumeration checkpoint

Revision ID: 0005_disc_enum_ckpt
Revises: 0004_create_discovery_catalog
Create Date: 2026-08-09 00:20:00
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0005_disc_enum_ckpt"
down_revision = "0004_create_discovery_catalog"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "discovery_enumeration_checkpoint",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("current_offset", sa.Integer(), nullable=False),
        sa.Column("page_size", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_progress_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completion_state", sa.Text(), nullable=False),
        sa.UniqueConstraint(
            "source", name="uq_discovery_enumeration_checkpoint_source"
        ),
    )


def downgrade() -> None:
    op.drop_table("discovery_enumeration_checkpoint")

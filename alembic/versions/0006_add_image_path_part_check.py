"""add image_path .part check constraint

Revision ID: 0006_add_image_path_part_check
Revises: 0005_create_discovery_enumeration_checkpoint
Create Date: 2026-08-10 00:00:00
"""

from __future__ import annotations

from alembic import op

revision = "0006_add_image_path_part_check"
down_revision = "0005_create_discovery_enumeration_checkpoint"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE listings "
        "ADD CONSTRAINT ck_listings_image_path_not_part "
        "CHECK (image_path IS NULL OR image_path NOT LIKE '%.part')"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE listings DROP CONSTRAINT IF EXISTS ck_listings_image_path_not_part"
    )

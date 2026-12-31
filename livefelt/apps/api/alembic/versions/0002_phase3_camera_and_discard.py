"""Phase 3: allow DISCARD zone in table_zones and add session_expires_at to camera_pairings.

Revision ID: 0002_phase3_camera_and_discard
Revises: 0001_initial_schema
Create Date: 2026-12-24 19:50:00
"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0002_phase3_camera_and_discard"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("table_zones") as batch_op:
        batch_op.drop_constraint("ck_table_zones_zone_id", type_="check")
        batch_op.create_check_constraint(
            "ck_table_zones_zone_id",
            "zone_id IN ('DEALER', 'PLAYER_1', 'PLAYER_2', 'PLAYER_3', 'PLAYER_4', 'PLAYER_5', 'DISCARD')",
        )

    with op.batch_alter_table("camera_pairings") as batch_op:
        batch_op.add_column(sa.Column("session_expires_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("camera_pairings") as batch_op:
        batch_op.drop_column("session_expires_at")

    with op.batch_alter_table("table_zones") as batch_op:
        batch_op.drop_constraint("ck_table_zones_zone_id", type_="check")
        batch_op.create_check_constraint(
            "ck_table_zones_zone_id",
            "zone_id IN ('DEALER', 'PLAYER_1', 'PLAYER_2', 'PLAYER_3', 'PLAYER_4', 'PLAYER_5')",
        )

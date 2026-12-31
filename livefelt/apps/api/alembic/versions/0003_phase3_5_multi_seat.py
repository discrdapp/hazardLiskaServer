"""Phase 3.5: multi-seat capacity (PLAYER_1..PLAYER_7), invite_code, table_seats, table_members, side_bets_json.

Revision ID: 0003_phase3_5_multi_seat
Revises: 0002_phase3_camera_and_discard
Create Date: 2026-12-28 15:15:00
"""
from __future__ import annotations

import secrets
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0003_phase3_5_multi_seat"
down_revision: str | None = "0002_phase3_camera_and_discard"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SEATS_7 = "'PLAYER_1', 'PLAYER_2', 'PLAYER_3', 'PLAYER_4', 'PLAYER_5', 'PLAYER_6', 'PLAYER_7'"
_SEATS_5 = "'PLAYER_1', 'PLAYER_2', 'PLAYER_3', 'PLAYER_4', 'PLAYER_5'"


def _gen_invite_code() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(6))


def upgrade() -> None:
    # 1. Expand tables with shareable invite_code
    with op.batch_alter_table("tables") as batch_op:
        batch_op.add_column(sa.Column("invite_code", sa.String(length=16), nullable=True))
        batch_op.create_index("ix_tables_invite_code", ["invite_code"], unique=True)

    # Backfill unique invite codes for existing tables
    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id FROM tables WHERE invite_code IS NULL")).fetchall()
    used: set[str] = set()
    for (tid,) in rows:
        code = _gen_invite_code()
        while code in used:
            code = _gen_invite_code()
        used.add(code)
        bind.execute(
            sa.text("UPDATE tables SET invite_code = :code WHERE id = :tid"),
            {"code": code, "tid": tid},
        )

    # 2. Expand rounds with backward-compatible side_bets_json (default '{}')
    with op.batch_alter_table("rounds") as batch_op:
        batch_op.add_column(
            sa.Column("side_bets_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'"))
        )

    # 3. Expand zone / seat CHECK constraints to PLAYER_1..PLAYER_7
    with op.batch_alter_table("table_zones") as batch_op:
        batch_op.drop_constraint("ck_table_zones_zone_id", type_="check")
        batch_op.create_check_constraint(
            "ck_table_zones_zone_id",
            f"zone_id IN ('DEALER', {_SEATS_7}, 'DISCARD')",
        )

    with op.batch_alter_table("hands") as batch_op:
        batch_op.drop_constraint("ck_hands_seat_id", type_="check")
        batch_op.create_check_constraint(
            "ck_hands_seat_id",
            f"seat_id IN ('DEALER', {_SEATS_7})",
        )

    with op.batch_alter_table("vision_events") as batch_op:
        batch_op.drop_constraint("ck_vision_events_zone_id", type_="check")
        batch_op.create_check_constraint(
            "ck_vision_events_zone_id",
            f"zone_id IN ('DEALER', {_SEATS_7})",
        )

    # 4. Create table_seats
    op.create_table(
        "table_seats",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("table_id", sa.String(length=36), sa.ForeignKey("tables.id", ondelete="CASCADE"), nullable=False),
        sa.Column("seat_id", sa.String(length=16), nullable=False),
        sa.Column("occupant_user_id", sa.String(length=36), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("display_name", sa.String(length=80), nullable=False),
        sa.Column("is_local_guest", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("auto_sit_out", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("joined_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("table_id", "seat_id", name="uq_table_seats_table_seat"),
        sa.CheckConstraint(f"seat_id IN ({_SEATS_7})", name="ck_table_seats_seat_id"),
    )
    op.create_index("ix_table_seats_table", "table_seats", ["table_id"])
    op.create_index("ix_table_seats_occupant_user_id", "table_seats", ["occupant_user_id"])

    # 5. Create table_members (persists invite join access across page reloads)
    op.create_table(
        "table_members",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("table_id", sa.String(length=36), sa.ForeignKey("tables.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.String(length=36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("joined_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("table_id", "user_id", name="uq_table_members_table_user"),
    )
    op.create_index("ix_table_members_table", "table_members", ["table_id"])


def downgrade() -> None:
    op.drop_index("ix_table_members_table", table_name="table_members")
    op.drop_table("table_members")

    op.drop_index("ix_table_seats_occupant_user_id", table_name="table_seats")
    op.drop_index("ix_table_seats_table", table_name="table_seats")
    op.drop_table("table_seats")

    with op.batch_alter_table("vision_events") as batch_op:
        batch_op.drop_constraint("ck_vision_events_zone_id", type_="check")
        batch_op.create_check_constraint(
            "ck_vision_events_zone_id",
            f"zone_id IN ('DEALER', {_SEATS_5})",
        )

    with op.batch_alter_table("hands") as batch_op:
        batch_op.drop_constraint("ck_hands_seat_id", type_="check")
        batch_op.create_check_constraint(
            "ck_hands_seat_id",
            f"seat_id IN ('DEALER', {_SEATS_5})",
        )

    with op.batch_alter_table("table_zones") as batch_op:
        batch_op.drop_constraint("ck_table_zones_zone_id", type_="check")
        batch_op.create_check_constraint(
            "ck_table_zones_zone_id",
            f"zone_id IN ('DEALER', {_SEATS_5}, 'DISCARD')",
        )

    with op.batch_alter_table("rounds") as batch_op:
        batch_op.drop_column("side_bets_json")

    with op.batch_alter_table("tables") as batch_op:
        batch_op.drop_index("ix_tables_invite_code")
        batch_op.drop_column("invite_code")

"""Initial schema for LiveFelt Blackjack (Phase 1).

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-20 14:15:00
"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

from app.engine.cards import ALL_CARD_CODES

# revision identifiers, used by Alembic.
revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CARD_CODE_SQL_LIST = ", ".join(f"'{code}'" for code in ALL_CARD_CODES)
_CARD_CODE_CHECK = f"card_code IN ({_CARD_CODE_SQL_LIST})"


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("display_name", sa.String(length=80), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=True),
        sa.Column("password_hash", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("role IN ('PLAYER', 'HOST', 'ADMIN')", name="ck_users_role"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("email"),
    )
    op.create_index("ix_users_email", "users", ["email"], unique=True)

    op.create_table(
        "wallets",
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("chip_balance", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("chip_balance >= 0", name="ck_wallets_non_negative_balance"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
    )

    op.create_table(
        "tables",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("owner_id", sa.String(length=36), nullable=False),
        sa.Column("rules_json", sa.JSON(), nullable=False),
        sa.Column("thresholds_json", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("status IN ('ACTIVE', 'PAUSED', 'ARCHIVED')", name="ck_tables_status"),
        sa.ForeignKeyConstraint(["owner_id"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_tables_owner_id", "tables", ["owner_id"], unique=False)

    op.create_table(
        "table_zones",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("table_id", sa.String(length=36), nullable=False),
        sa.Column("zone_id", sa.String(length=16), nullable=False),
        sa.Column("polygon_norm_json", sa.JSON(), nullable=False),
        sa.Column("homography_json", sa.JSON(), nullable=True),
        sa.Column("rotation_deg", sa.Integer(), nullable=False),
        sa.Column("mirror_x", sa.Boolean(), nullable=False),
        sa.Column("mirror_y", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "zone_id IN ('DEALER', 'PLAYER_1', 'PLAYER_2', 'PLAYER_3', 'PLAYER_4', 'PLAYER_5')",
            name="ck_table_zones_zone_id",
        ),
        sa.CheckConstraint("rotation_deg IN (0, 90, 180, 270)", name="ck_table_zones_rotation"),
        sa.ForeignKeyConstraint(["table_id"], ["tables.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("table_id", "zone_id", name="uq_table_zones_table_zone"),
    )
    op.create_index("ix_table_zones_table_id", "table_zones", ["table_id"], unique=False)

    op.create_table(
        "camera_pairings",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("table_id", sa.String(length=36), nullable=False),
        sa.Column("pairing_code", sa.String(length=16), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("session_token_hash", sa.String(length=64), nullable=True),
        sa.Column("device_label", sa.String(length=120), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("status IN ('PENDING', 'ACTIVE', 'REVOKED')", name="ck_camera_pairings_status"),
        sa.CheckConstraint("length(token_hash) = 64", name="ck_camera_pairings_token_hash_sha256"),
        sa.CheckConstraint(
            "session_token_hash IS NULL OR length(session_token_hash) = 64",
            name="ck_camera_pairings_session_hash_sha256",
        ),
        sa.ForeignKeyConstraint(["table_id"], ["tables.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("pairing_code"),
        sa.UniqueConstraint("session_token_hash"),
        sa.UniqueConstraint("token_hash"),
    )
    op.create_index("ix_camera_pairings_pairing_code", "camera_pairings", ["pairing_code"], unique=True)
    op.create_index("ix_camera_pairings_table_status", "camera_pairings", ["table_id", "status"], unique=False)

    op.create_table(
        "shoes",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("table_id", sa.String(length=36), nullable=False),
        sa.Column("deck_count", sa.Integer(), nullable=False),
        sa.Column("remaining_counts_json", sa.JSON(), nullable=False),
        sa.Column("cards_dealt", sa.Integer(), nullable=False),
        sa.Column("needs_reshuffle", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("deck_count IN (1, 2, 4, 6, 8)", name="ck_shoes_deck_count"),
        sa.CheckConstraint("cards_dealt >= 0", name="ck_shoes_cards_dealt"),
        sa.ForeignKeyConstraint(["table_id"], ["tables.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_shoes_table_id", "shoes", ["table_id"], unique=False)

    op.create_table(
        "rounds",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("table_id", sa.String(length=36), nullable=False),
        sa.Column("shoe_id", sa.String(length=36), nullable=False),
        sa.Column("round_number", sa.Integer(), nullable=False),
        sa.Column("fsm_state", sa.String(length=24), nullable=False),
        sa.Column("dealer_hole_revealed", sa.Boolean(), nullable=False),
        sa.Column("state_json", sa.JSON(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "fsm_state IN ('IDLE', 'WAITING_FOR_BETS', 'INITIAL_DEAL', 'INSURANCE_OFFER', "
            "'PLAYER_TURN', 'DEALER_TURN', 'SETTLEMENT', 'ROUND_CLEANUP')",
            name="ck_rounds_fsm_state",
        ),
        sa.ForeignKeyConstraint(["shoe_id"], ["shoes.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["table_id"], ["tables.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("table_id", "round_number", name="uq_rounds_table_number"),
    )
    op.create_index("ix_rounds_table_started", "rounds", ["table_id", "started_at"], unique=False)

    op.create_table(
        "hands",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("round_id", sa.String(length=36), nullable=False),
        sa.Column("seat_id", sa.String(length=16), nullable=False),
        sa.Column("split_index", sa.Integer(), nullable=False),
        sa.Column("owner_user_id", sa.String(length=36), nullable=True),
        sa.Column("bet_amount", sa.Integer(), nullable=False),
        sa.Column("insurance_amount", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("outcome", sa.String(length=16), nullable=True),
        sa.Column("payout_amount", sa.Integer(), nullable=False),
        sa.Column("best_total", sa.Integer(), nullable=False),
        sa.Column("is_soft", sa.Boolean(), nullable=False),
        sa.Column("is_blackjack", sa.Boolean(), nullable=False),
        sa.CheckConstraint(
            "seat_id IN ('DEALER', 'PLAYER_1', 'PLAYER_2', 'PLAYER_3', 'PLAYER_4', 'PLAYER_5')",
            name="ck_hands_seat_id",
        ),
        sa.CheckConstraint("split_index >= 0", name="ck_hands_split_index"),
        sa.CheckConstraint("bet_amount >= 0", name="ck_hands_bet_non_negative"),
        sa.CheckConstraint("insurance_amount >= 0", name="ck_hands_insurance_non_negative"),
        sa.CheckConstraint(
            "status IN ('ACTIVE', 'STOOD', 'DOUBLED', 'BUSTED', 'SURRENDERED', 'BLACKJACK', 'SETTLED')",
            name="ck_hands_status",
        ),
        sa.CheckConstraint(
            "outcome IS NULL OR outcome IN ('WIN', 'LOSS', 'PUSH', 'BLACKJACK', 'SURRENDER')",
            name="ck_hands_outcome",
        ),
        sa.ForeignKeyConstraint(["owner_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["round_id"], ["rounds.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("round_id", "seat_id", "split_index", name="uq_hands_round_seat_split"),
    )
    op.create_index("ix_hands_owner_user_id", "hands", ["owner_user_id"], unique=False)
    op.create_index("ix_hands_round_id", "hands", ["round_id"], unique=False)

    op.create_table(
        "vision_events",
        sa.Column("id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("table_id", sa.String(length=36), nullable=False),
        sa.Column("round_id", sa.String(length=36), nullable=True),
        sa.Column("camera_session_id", sa.String(length=64), nullable=False),
        sa.Column("frame_seq", sa.Integer(), nullable=False),
        sa.Column("track_id", sa.String(length=64), nullable=False),
        sa.Column("zone_id", sa.String(length=16), nullable=False),
        sa.Column("card_code", sa.String(length=8), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("bbox_norm_json", sa.JSON(), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(_CARD_CODE_CHECK, name="ck_vision_events_card_code"),
        sa.CheckConstraint(
            "zone_id IN ('DEALER', 'PLAYER_1', 'PLAYER_2', 'PLAYER_3', 'PLAYER_4', 'PLAYER_5')",
            name="ck_vision_events_zone_id",
        ),
        sa.CheckConstraint(
            "status IN ('AUTO_ACCEPTED', 'PENDING_REVIEW', 'APPROVED', 'REJECTED', 'OVERRIDDEN')",
            name="ck_vision_events_status",
        ),
        sa.CheckConstraint("confidence >= 0.0 AND confidence <= 1.0", name="ck_vision_events_confidence"),
        sa.ForeignKeyConstraint(["round_id"], ["rounds.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["table_id"], ["tables.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_vision_events_round_id", "vision_events", ["round_id"], unique=False)
    op.create_index("ix_vision_events_table_status", "vision_events", ["table_id", "status"], unique=False)

    op.create_table(
        "hand_cards",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("hand_id", sa.String(length=36), nullable=False),
        sa.Column("position_index", sa.Integer(), nullable=False),
        sa.Column("card_code", sa.String(length=8), nullable=False),
        sa.Column("is_hidden", sa.Boolean(), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("vision_event_id", sa.Uuid(as_uuid=False), nullable=True),
        sa.Column("added_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(_CARD_CODE_CHECK, name="ck_hand_cards_card_code"),
        sa.CheckConstraint("position_index >= 0", name="ck_hand_cards_position_index"),
        sa.ForeignKeyConstraint(["hand_id"], ["hands.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["vision_event_id"], ["vision_events.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_hand_cards_hand_active", "hand_cards", ["hand_id", "removed_at"], unique=False)

    op.create_table(
        "bankroll_ledger",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("round_id", sa.String(length=36), nullable=True),
        sa.Column("delta_amount", sa.Integer(), nullable=False),
        sa.Column("balance_after", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(length=20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("balance_after >= 0", name="ck_bankroll_ledger_balance_after"),
        sa.CheckConstraint(
            "reason IN ('BET', 'PAYOUT', 'INSURANCE', 'SURRENDER', 'REFUND', 'FAUCET_RESET', 'UNDO')",
            name="ck_bankroll_ledger_reason",
        ),
        sa.ForeignKeyConstraint(["round_id"], ["rounds.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_bankroll_ledger_round_id", "bankroll_ledger", ["round_id"], unique=False)
    op.create_index("ix_bankroll_ledger_user_created", "bankroll_ledger", ["user_id", "created_at"], unique=False)

    op.create_table(
        "audit_logs",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("table_id", sa.String(length=36), nullable=False),
        sa.Column("actor_user_id", sa.String(length=36), nullable=True),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("before_json", sa.JSON(), nullable=True),
        sa.Column("after_json", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["actor_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["table_id"], ["tables.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_audit_logs_table_created", "audit_logs", ["table_id", "created_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_audit_logs_table_created", table_name="audit_logs")
    op.drop_table("audit_logs")
    op.drop_index("ix_bankroll_ledger_user_created", table_name="bankroll_ledger")
    op.drop_index("ix_bankroll_ledger_round_id", table_name="bankroll_ledger")
    op.drop_table("bankroll_ledger")
    op.drop_index("ix_hand_cards_hand_active", table_name="hand_cards")
    op.drop_table("hand_cards")
    op.drop_index("ix_vision_events_table_status", table_name="vision_events")
    op.drop_index("ix_vision_events_round_id", table_name="vision_events")
    op.drop_table("vision_events")
    op.drop_index("ix_hands_round_id", table_name="hands")
    op.drop_index("ix_hands_owner_user_id", table_name="hands")
    op.drop_table("hands")
    op.drop_index("ix_rounds_table_started", table_name="rounds")
    op.drop_table("rounds")
    op.drop_index("ix_shoes_table_id", table_name="shoes")
    op.drop_table("shoes")
    op.drop_index("ix_camera_pairings_table_status", table_name="camera_pairings")
    op.drop_index("ix_camera_pairings_pairing_code", table_name="camera_pairings")
    op.drop_table("camera_pairings")
    op.drop_index("ix_table_zones_table_id", table_name="table_zones")
    op.drop_table("table_zones")
    op.drop_index("ix_tables_owner_id", table_name="tables")
    op.drop_table("tables")
    op.drop_table("wallets")
    op.drop_index("ix_users_email", table_name="users")
    op.drop_table("users")

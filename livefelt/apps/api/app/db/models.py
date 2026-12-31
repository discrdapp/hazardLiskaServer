"""SQLAlchemy 2 ORM models compatible with both SQLite and PostgreSQL."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.engine.cards import ALL_CARD_CODES

from .base import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_uuid() -> str:
    return str(uuid.uuid4())


_CARD_CODE_SQL_LIST = ", ".join(f"'{code}'" for code in ALL_CARD_CODES)
_CARD_CODE_CHECK = f"card_code IN ({_CARD_CODE_SQL_LIST})"


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("role IN ('PLAYER', 'HOST', 'ADMIN')", name="ck_users_role"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    display_name: Mapped[str] = mapped_column(String(80), nullable=False)
    hazard_id: Mapped[str | None] = mapped_column(String(24), nullable=True, unique=True, index=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="PLAYER")
    email: Mapped[str | None] = mapped_column(String(255), nullable=True, unique=True, index=True)
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    wallet: Mapped[Wallet] = relationship(back_populates="user", uselist=False, cascade="all, delete-orphan")


class Wallet(Base):
    __tablename__ = "wallets"
    __table_args__ = (
        CheckConstraint("chip_balance >= 0", name="ck_wallets_non_negative_balance"),
    )

    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    chip_balance: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utcnow,
        onupdate=utcnow,
    )

    user: Mapped[User] = relationship(back_populates="wallet")


class BlackjackTable(Base):
    __tablename__ = "tables"
    __table_args__ = (
        CheckConstraint("status IN ('ACTIVE', 'PAUSED', 'ARCHIVED')", name="ck_tables_status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    owner_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    listed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    invite_code: Mapped[str | None] = mapped_column(String(16), nullable=True, unique=True, index=True)
    rules_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    thresholds_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ACTIVE")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class TableSeat(Base):
    __tablename__ = "table_seats"
    __table_args__ = (
        UniqueConstraint("table_id", "seat_id", name="uq_table_seats_table_seat"),
        CheckConstraint(
            "seat_id IN ('PLAYER_1', 'PLAYER_2', 'PLAYER_3', 'PLAYER_4', 'PLAYER_5', 'PLAYER_6', 'PLAYER_7')",
            name="ck_table_seats_seat_id",
        ),
        Index("ix_table_seats_table", "table_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    table_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("tables.id", ondelete="CASCADE"),
        nullable=False,
    )
    seat_id: Mapped[str] = mapped_column(String(16), nullable=False)
    occupant_user_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    display_name: Mapped[str] = mapped_column(String(80), nullable=False)
    is_local_guest: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    auto_sit_out: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class TableMember(Base):
    __tablename__ = "table_members"
    __table_args__ = (
        UniqueConstraint("table_id", "user_id", name="uq_table_members_table_user"),
        Index("ix_table_members_table", "table_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    table_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("tables.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class TableZone(Base):
    __tablename__ = "table_zones"
    __table_args__ = (
        UniqueConstraint("table_id", "zone_id", name="uq_table_zones_table_zone"),
        CheckConstraint(
            "zone_id IN ('DEALER', 'PLAYER_1', 'PLAYER_2', 'PLAYER_3', 'PLAYER_4', 'PLAYER_5', 'PLAYER_6', 'PLAYER_7', 'DISCARD')",
            name="ck_table_zones_zone_id",
        ),
        CheckConstraint("rotation_deg IN (0, 90, 180, 270)", name="ck_table_zones_rotation"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    table_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("tables.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    zone_id: Mapped[str] = mapped_column(String(16), nullable=False)
    polygon_norm_json: Mapped[list[list[float]]] = mapped_column(JSON, nullable=False)
    homography_json: Mapped[list[list[float]] | None] = mapped_column(JSON, nullable=True)
    rotation_deg: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    mirror_x: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    mirror_y: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utcnow,
        onupdate=utcnow,
    )


class CameraPairing(Base):
    __tablename__ = "camera_pairings"
    __table_args__ = (
        CheckConstraint("status IN ('PENDING', 'ACTIVE', 'REVOKED')", name="ck_camera_pairings_status"),
        CheckConstraint("length(token_hash) = 64", name="ck_camera_pairings_token_hash_sha256"),
        CheckConstraint(
            "session_token_hash IS NULL OR length(session_token_hash) = 64",
            name="ck_camera_pairings_session_hash_sha256",
        ),
        Index("ix_camera_pairings_table_status", "table_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    table_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("tables.id", ondelete="CASCADE"),
        nullable=False,
    )
    pairing_code: Mapped[str] = mapped_column(String(16), nullable=False, unique=True, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    session_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    device_label: Mapped[str | None] = mapped_column(String(120), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    session_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class Shoe(Base):
    __tablename__ = "shoes"
    __table_args__ = (
        CheckConstraint("deck_count IN (1, 2, 4, 6, 8)", name="ck_shoes_deck_count"),
        CheckConstraint("cards_dealt >= 0", name="ck_shoes_cards_dealt"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    table_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("tables.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    deck_count: Mapped[int] = mapped_column(Integer, nullable=False, default=6)
    remaining_counts_json: Mapped[dict[str, int]] = mapped_column(JSON, nullable=False)
    cards_dealt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    needs_reshuffle: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class Round(Base):
    __tablename__ = "rounds"
    __table_args__ = (
        UniqueConstraint("table_id", "round_number", name="uq_rounds_table_number"),
        CheckConstraint(
            "fsm_state IN ('IDLE', 'WAITING_FOR_BETS', 'INITIAL_DEAL', 'INSURANCE_OFFER', "
            "'PLAYER_TURN', 'DEALER_TURN', 'SETTLEMENT', 'ROUND_CLEANUP')",
            name="ck_rounds_fsm_state",
        ),
        Index("ix_rounds_table_started", "table_id", "started_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    table_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("tables.id", ondelete="CASCADE"),
        nullable=False,
    )
    shoe_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("shoes.id", ondelete="RESTRICT"),
        nullable=False,
    )
    round_number: Mapped[int] = mapped_column(Integer, nullable=False)
    fsm_state: Mapped[str] = mapped_column(String(24), nullable=False, default="WAITING_FOR_BETS")
    dealer_hole_revealed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    state_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    side_bets_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Hand(Base):
    __tablename__ = "hands"
    __table_args__ = (
        UniqueConstraint("round_id", "seat_id", "split_index", name="uq_hands_round_seat_split"),
        CheckConstraint(
            "seat_id IN ('DEALER', 'PLAYER_1', 'PLAYER_2', 'PLAYER_3', 'PLAYER_4', 'PLAYER_5', 'PLAYER_6', 'PLAYER_7')",
            name="ck_hands_seat_id",
        ),
        CheckConstraint("split_index >= 0", name="ck_hands_split_index"),
        CheckConstraint("bet_amount >= 0", name="ck_hands_bet_non_negative"),
        CheckConstraint("insurance_amount >= 0", name="ck_hands_insurance_non_negative"),
        CheckConstraint(
            "status IN ('ACTIVE', 'STOOD', 'DOUBLED', 'BUSTED', 'SURRENDERED', 'BLACKJACK', 'SETTLED')",
            name="ck_hands_status",
        ),
        CheckConstraint(
            "outcome IS NULL OR outcome IN ('WIN', 'LOSS', 'PUSH', 'BLACKJACK', 'SURRENDER')",
            name="ck_hands_outcome",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    round_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("rounds.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    seat_id: Mapped[str] = mapped_column(String(16), nullable=False)
    split_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    owner_user_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    bet_amount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    insurance_amount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ACTIVE")
    outcome: Mapped[str | None] = mapped_column(String(16), nullable=True)
    payout_amount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    best_total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_soft: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_blackjack: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class VisionEvent(Base):
    __tablename__ = "vision_events"
    __table_args__ = (
        CheckConstraint(_CARD_CODE_CHECK, name="ck_vision_events_card_code"),
        CheckConstraint(
            "zone_id IN ('DEALER', 'PLAYER_1', 'PLAYER_2', 'PLAYER_3', 'PLAYER_4', 'PLAYER_5', 'PLAYER_6', 'PLAYER_7')",
            name="ck_vision_events_zone_id",
        ),
        CheckConstraint(
            "status IN ('AUTO_ACCEPTED', 'PENDING_REVIEW', 'APPROVED', 'REJECTED', 'OVERRIDDEN')",
            name="ck_vision_events_status",
        ),
        CheckConstraint("confidence >= 0.0 AND confidence <= 1.0", name="ck_vision_events_confidence"),
        Index("ix_vision_events_table_status", "table_id", "status"),
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True, default=new_uuid)
    table_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("tables.id", ondelete="CASCADE"),
        nullable=False,
    )
    round_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("rounds.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    camera_session_id: Mapped[str] = mapped_column(String(64), nullable=False)
    frame_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    track_id: Mapped[str] = mapped_column(String(64), nullable=False)
    zone_id: Mapped[str] = mapped_column(String(16), nullable=False)
    card_code: Mapped[str] = mapped_column(String(8), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    bbox_norm_json: Mapped[list[float]] = mapped_column(JSON, nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="YOLO")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="PENDING_REVIEW")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class HandCard(Base):
    __tablename__ = "hand_cards"
    __table_args__ = (
        CheckConstraint(_CARD_CODE_CHECK, name="ck_hand_cards_card_code"),
        CheckConstraint("position_index >= 0", name="ck_hand_cards_position_index"),
        Index("ix_hand_cards_hand_active", "hand_id", "removed_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    hand_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("hands.id", ondelete="CASCADE"),
        nullable=False,
    )
    position_index: Mapped[int] = mapped_column(Integer, nullable=False)
    card_code: Mapped[str] = mapped_column(String(8), nullable=False)
    is_hidden: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="MANUAL")
    vision_event_id: Mapped[str | None] = mapped_column(
        Uuid(as_uuid=False),
        ForeignKey("vision_events.id", ondelete="SET NULL"),
        nullable=True,
    )
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class BankrollLedger(Base):
    __tablename__ = "bankroll_ledger"
    __table_args__ = (
        CheckConstraint("balance_after >= 0", name="ck_bankroll_ledger_balance_after"),
        CheckConstraint(
            "reason IN ('BET', 'PAYOUT', 'INSURANCE', 'SURRENDER', 'REFUND', 'FAUCET_RESET', 'UNDO')",
            name="ck_bankroll_ledger_reason",
        ),
        Index("ix_bankroll_ledger_user_created", "user_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    round_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("rounds.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    delta_amount: Mapped[int] = mapped_column(Integer, nullable=False)
    balance_after: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(20), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("ix_audit_logs_table_created", "table_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    table_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("tables.id", ondelete="CASCADE"),
        nullable=False,
    )
    actor_user_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    before_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    after_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

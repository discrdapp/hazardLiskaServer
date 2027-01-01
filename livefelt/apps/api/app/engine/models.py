"""Pure data models and enums for the LiveFelt Blackjack engine."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from .cards import InvalidRuleError, SEAT_ID_SET, SEAT_IDS

VALID_DECK_COUNTS: frozenset[int] = frozenset({1, 2, 4, 6, 8})
VALID_BLACKJACK_PAYOUTS: frozenset[str] = frozenset({"3:2", "6:5"})
VALID_TURN_ORDERS: frozenset[str] = frozenset({"LEFT_TO_RIGHT", "RIGHT_TO_LEFT"})
VALID_SIDE_BET_TYPES: frozenset[str] = frozenset({"PLAYER_PAIR", "21_PLUS_3", "BET_BEHIND"})


class FSMState(str, Enum):
    IDLE = "IDLE"
    WAITING_FOR_BETS = "WAITING_FOR_BETS"
    INITIAL_DEAL = "INITIAL_DEAL"
    INSURANCE_OFFER = "INSURANCE_OFFER"
    PLAYER_TURN = "PLAYER_TURN"
    DEALER_TURN = "DEALER_TURN"
    SETTLEMENT = "SETTLEMENT"
    ROUND_CLEANUP = "ROUND_CLEANUP"


class PlayerAction(str, Enum):
    HIT = "HIT"
    STAND = "STAND"
    DOUBLE = "DOUBLE"
    SPLIT = "SPLIT"
    SURRENDER = "SURRENDER"
    INSURANCE_ACCEPT = "INSURANCE_ACCEPT"
    INSURANCE_DECLINE = "INSURANCE_DECLINE"
    REVEAL_HOLE_CARD = "REVEAL_HOLE_CARD"
    NEXT_ROUND = "NEXT_ROUND"


class HandStatus(str, Enum):
    ACTIVE = "ACTIVE"
    STOOD = "STOOD"
    DOUBLED = "DOUBLED"
    BUSTED = "BUSTED"
    SURRENDERED = "SURRENDERED"
    BLACKJACK = "BLACKJACK"
    SETTLED = "SETTLED"


class HandOutcome(str, Enum):
    WIN = "WIN"
    LOSS = "LOSS"
    PUSH = "PUSH"
    BLACKJACK = "BLACKJACK"
    SURRENDER = "SURRENDER"


@dataclass(frozen=True, slots=True)
class TableRules:
    deck_count: int = 6
    dealer_hits_soft_17: bool = False
    blackjack_payout: str = "3:2"
    allow_das: bool = True
    max_splits: int = 3
    allow_late_surrender: bool = True
    allow_insurance: bool = True
    penetration_threshold: float = 0.75
    min_bet: int = 10
    max_bet: int = 1000
    active_seats: tuple[str, ...] = ("PLAYER_1",)
    max_seats: int = 5
    allow_multiple_seats: bool = True
    allow_side_bets: bool = False
    allow_bet_behind: bool = False
    turn_order: str = "LEFT_TO_RIGHT"
    betting_timer_seconds: int | None = None
    decision_timer_seconds: int = 20
    host_override: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.deck_count, bool) or self.deck_count not in VALID_DECK_COUNTS:
            raise InvalidRuleError(f"deck_count must be one of {sorted(VALID_DECK_COUNTS)}.")
        if not isinstance(self.dealer_hits_soft_17, bool):
            raise InvalidRuleError("dealer_hits_soft_17 must be a boolean.")
        if self.blackjack_payout not in VALID_BLACKJACK_PAYOUTS:
            raise InvalidRuleError("blackjack_payout must be '3:2' or '6:5'.")
        if not isinstance(self.allow_das, bool):
            raise InvalidRuleError("allow_das must be a boolean.")
        if isinstance(self.max_splits, bool) or not (0 <= self.max_splits <= 3):
            raise InvalidRuleError("max_splits must be an integer between 0 and 3.")
        if not isinstance(self.allow_late_surrender, bool):
            raise InvalidRuleError("allow_late_surrender must be a boolean.")
        if not isinstance(self.allow_insurance, bool):
            raise InvalidRuleError("allow_insurance must be a boolean.")
        if (
            isinstance(self.penetration_threshold, bool)
            or not (0.0 < float(self.penetration_threshold) <= 1.0)
        ):
            raise InvalidRuleError("penetration_threshold must be in (0, 1].")
        if isinstance(self.min_bet, bool) or not isinstance(self.min_bet, int) or self.min_bet < 1:
            raise InvalidRuleError("min_bet must be an integer >= 1.")
        if (
            isinstance(self.max_bet, bool)
            or not isinstance(self.max_bet, int)
            or self.max_bet < self.min_bet
        ):
            raise InvalidRuleError("max_bet must be an integer >= min_bet.")

        if not self.active_seats or len(self.active_seats) > len(SEAT_IDS):
            raise InvalidRuleError(f"active_seats must contain 1 to {len(SEAT_IDS)} seat IDs.")
        if len(set(self.active_seats)) != len(self.active_seats):
            raise InvalidRuleError("active_seats must not contain duplicates.")
        for seat_id in self.active_seats:
            if seat_id not in SEAT_ID_SET:
                raise InvalidRuleError(f"Unknown seat ID in active_seats: {seat_id!r}.")
        if isinstance(self.max_seats, bool) or not (1 <= self.max_seats <= len(SEAT_IDS)):
            raise InvalidRuleError(f"max_seats must be an integer between 1 and {len(SEAT_IDS)}.")
        if not isinstance(self.allow_side_bets, bool):
            raise InvalidRuleError("allow_side_bets must be a boolean.")
        if not isinstance(self.allow_bet_behind, bool):
            raise InvalidRuleError("allow_bet_behind must be a boolean.")
        if self.turn_order not in VALID_TURN_ORDERS:
            raise InvalidRuleError("turn_order must be 'LEFT_TO_RIGHT' or 'RIGHT_TO_LEFT'.")
        if self.betting_timer_seconds is not None and (
            isinstance(self.betting_timer_seconds, bool)
            or not (5 <= self.betting_timer_seconds <= 120)
        ):
            raise InvalidRuleError("betting_timer_seconds must be null or an integer between 5 and 120.")
        if type(self.decision_timer_seconds) is not int or not 5 <= self.decision_timer_seconds <= 120:
            raise InvalidRuleError("Decision timer must be between 5 and 120 seconds.")
        if not isinstance(self.host_override, bool):
            raise InvalidRuleError("host_override must be a boolean.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "deck_count": self.deck_count,
            "dealer_hits_soft_17": self.dealer_hits_soft_17,
            "blackjack_payout": self.blackjack_payout,
            "allow_das": self.allow_das,
            "max_splits": self.max_splits,
            "allow_late_surrender": self.allow_late_surrender,
            "allow_insurance": self.allow_insurance,
            "penetration_threshold": float(self.penetration_threshold),
            "min_bet": self.min_bet,
            "max_bet": self.max_bet,
            "active_seats": list(self.active_seats),
            "max_seats": self.max_seats,
            "allow_multiple_seats": self.allow_multiple_seats,
            "allow_side_bets": self.allow_side_bets,
            "allow_bet_behind": self.allow_bet_behind,
            "turn_order": self.turn_order,
            "betting_timer_seconds": self.betting_timer_seconds,
            "decision_timer_seconds": self.decision_timer_seconds,
            "host_override": self.host_override,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TableRules:
        seats = data.get("active_seats", ("PLAYER_1",))
        raw_timer = data.get("betting_timer_seconds")
        return cls(
            deck_count=data.get("deck_count", 6),
            dealer_hits_soft_17=data.get("dealer_hits_soft_17", False),
            blackjack_payout=data.get("blackjack_payout", "3:2"),
            allow_das=data.get("allow_das", True),
            max_splits=data.get("max_splits", 3),
            allow_late_surrender=data.get("allow_late_surrender", True),
            allow_insurance=data.get("allow_insurance", True),
            penetration_threshold=float(data.get("penetration_threshold", 0.75)),
            min_bet=data.get("min_bet", 10),
            max_bet=data.get("max_bet", 1000),
            active_seats=tuple(seats),
            max_seats=int(data.get("max_seats", 5)),
            allow_multiple_seats=bool(data.get("allow_multiple_seats", True)),
            allow_side_bets=bool(data.get("allow_side_bets", False)),
            allow_bet_behind=bool(data.get("allow_bet_behind", False)),
            turn_order=str(data.get("turn_order", "LEFT_TO_RIGHT")),
            betting_timer_seconds=int(raw_timer) if raw_timer is not None else None,
            host_override=bool(data.get("host_override", False)),
        )


@dataclass(frozen=True, slots=True)
class HandScore:
    best_total: int
    hard_total: int
    soft_total: int | None
    is_soft: bool
    is_blackjack: bool
    is_bust: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "best_total": self.best_total,
            "hard_total": self.hard_total,
            "soft_total": self.soft_total,
            "is_soft": self.is_soft,
            "is_blackjack": self.is_blackjack,
            "is_bust": self.is_bust,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HandScore:
        return cls(
            best_total=int(data["best_total"]),
            hard_total=int(data["hard_total"]),
            soft_total=int(data["soft_total"]) if data.get("soft_total") is not None else None,
            is_soft=bool(data["is_soft"]),
            is_blackjack=bool(data["is_blackjack"]),
            is_bust=bool(data["is_bust"]),
        )


@dataclass(slots=True)
class CardInHand:
    card_code: str
    position_index: int
    is_hidden: bool = False
    source: str = "MANUAL"

    def to_dict(self) -> dict[str, Any]:
        return {
            "card_code": self.card_code,
            "position_index": self.position_index,
            "is_hidden": self.is_hidden,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CardInHand:
        return cls(
            card_code=str(data["card_code"]),
            position_index=int(data["position_index"]),
            is_hidden=bool(data.get("is_hidden", False)),
            source=str(data.get("source", "MANUAL")),
        )


@dataclass(slots=True)
class HandState:
    seat_id: str
    split_index: int
    bet_amount: int
    owner_user_id: str | None = None
    insurance_amount: int = 0
    insurance_decided: bool = False
    is_split_hand: bool = False
    is_split_aces: bool = False
    is_doubled: bool = False
    awaiting_double_card: bool = False
    cards: list[CardInHand] = field(default_factory=list)
    status: HandStatus = HandStatus.ACTIVE
    outcome: HandOutcome | None = None
    payout_amount: int = 0
    total_return: int = 0
    insurance_payout_amount: int = 0
    insurance_return: int = 0
    score: HandScore = field(
        default_factory=lambda: HandScore(
            best_total=0,
            hard_total=0,
            soft_total=None,
            is_soft=False,
            is_blackjack=False,
            is_bust=False,
        )
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "split_index": self.split_index,
            "owner_user_id": self.owner_user_id,
            "bet_amount": self.bet_amount,
            "insurance_amount": self.insurance_amount,
            "insurance_decided": self.insurance_decided,
            "is_split_hand": self.is_split_hand,
            "is_split_aces": self.is_split_aces,
            "is_doubled": self.is_doubled,
            "awaiting_double_card": self.awaiting_double_card,
            "cards": [c.to_dict() for c in self.cards],
            "status": self.status.value,
            "outcome": self.outcome.value if self.outcome is not None else None,
            "payout_amount": self.payout_amount,
            "total_return": self.total_return,
            "insurance_payout_amount": self.insurance_payout_amount,
            "insurance_return": self.insurance_return,
            "score": self.score.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HandState:
        outcome_raw = data.get("outcome")
        return cls(
            seat_id=str(data["seat_id"]),
            split_index=int(data["split_index"]),
            owner_user_id=data.get("owner_user_id"),
            bet_amount=int(data["bet_amount"]),
            insurance_amount=int(data.get("insurance_amount", 0)),
            insurance_decided=bool(data.get("insurance_decided", False)),
            is_split_hand=bool(data.get("is_split_hand", False)),
            is_split_aces=bool(data.get("is_split_aces", False)),
            is_doubled=bool(data.get("is_doubled", False)),
            awaiting_double_card=bool(data.get("awaiting_double_card", False)),
            cards=[CardInHand.from_dict(c) for c in data.get("cards", [])],
            status=HandStatus(data.get("status", HandStatus.ACTIVE.value)),
            outcome=HandOutcome(outcome_raw) if outcome_raw is not None else None,
            payout_amount=int(data.get("payout_amount", 0)),
            total_return=int(data.get("total_return", 0)),
            insurance_payout_amount=int(data.get("insurance_payout_amount", 0)),
            insurance_return=int(data.get("insurance_return", 0)),
            score=HandScore.from_dict(data["score"]) if "score" in data else HandScore(0, 0, None, False, False, False),
        )


@dataclass(slots=True)
class SeatState:
    seat_id: str
    active: bool = False
    hands: list[HandState] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "active": self.active,
            "hands": [h.to_dict() for h in self.hands],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SeatState:
        return cls(
            seat_id=str(data["seat_id"]),
            active=bool(data.get("active", False)),
            hands=[HandState.from_dict(h) for h in data.get("hands", [])],
        )


@dataclass(slots=True)
class DealerState:
    cards: list[CardInHand] = field(default_factory=list)
    hole_revealed: bool = False
    score: HandScore = field(
        default_factory=lambda: HandScore(
            best_total=0,
            hard_total=0,
            soft_total=None,
            is_soft=False,
            is_blackjack=False,
            is_bust=False,
        )
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "cards": [c.to_dict() for c in self.cards],
            "hole_revealed": self.hole_revealed,
            "score": self.score.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DealerState:
        return cls(
            cards=[CardInHand.from_dict(c) for c in data.get("cards", [])],
            hole_revealed=bool(data.get("hole_revealed", False)),
            score=HandScore.from_dict(data["score"]) if "score" in data else HandScore(0, 0, None, False, False, False),
        )


@dataclass(slots=True)
class SideBetRecord:
    id: str
    seat_id: str
    bet_type: str  # "PLAYER_PAIR" | "21_PLUS_3" | "BET_BEHIND"
    amount: int
    owner_user_id: str | None = None
    owner_display_name: str | None = None
    status: str = "ACTIVE"  # "ACTIVE" | "WON" | "LOST" | "PUSH"
    outcome_label: str | None = None
    multiplier: int | None = None
    payout_amount: int = 0
    total_return: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "seat_id": self.seat_id,
            "bet_type": self.bet_type,
            "amount": self.amount,
            "owner_user_id": self.owner_user_id,
            "owner_display_name": self.owner_display_name,
            "status": self.status,
            "outcome_label": self.outcome_label,
            "multiplier": self.multiplier,
            "payout_amount": self.payout_amount,
            "total_return": self.total_return,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SideBetRecord:
        return cls(
            id=str(data["id"]),
            seat_id=str(data["seat_id"]),
            bet_type=str(data["bet_type"]),
            amount=int(data["amount"]),
            owner_user_id=data.get("owner_user_id"),
            owner_display_name=data.get("owner_display_name"),
            status=str(data.get("status", "ACTIVE")),
            outcome_label=data.get("outcome_label"),
            multiplier=int(data["multiplier"]) if data.get("multiplier") is not None else None,
            payout_amount=int(data.get("payout_amount", 0)),
            total_return=int(data.get("total_return", 0)),
        )


@dataclass(slots=True)
class RoundState:
    round_number: int = 0
    fsm_state: FSMState = FSMState.IDLE
    seats: list[SeatState] = field(
        default_factory=lambda: [SeatState(seat_id=s, active=(s == "PLAYER_1")) for s in SEAT_IDS]
    )
    dealer: DealerState = field(default_factory=DealerState)
    active_seat_index: int | None = None
    active_hand_index: int | None = None
    awaiting_hit: bool = False
    bets_closed: bool = False
    side_bets: list[SideBetRecord] = field(default_factory=list)
    undo_stack: list[dict[str, Any]] = field(default_factory=list)

    @property
    def active_seat_id(self) -> str | None:
        if self.active_seat_index is None or not (0 <= self.active_seat_index < len(self.seats)):
            return None
        return self.seats[self.active_seat_index].seat_id

    @property
    def active_split_index(self) -> int | None:
        if self.active_seat_index is None or self.active_hand_index is None:
            return None
        return self.active_hand_index

    def get_seat(self, seat_id: str) -> SeatState:
        for seat in self.seats:
            if seat.seat_id == seat_id:
                return seat
        raise ValueError(f"Seat {seat_id!r} not found.")

    def seat_index(self, seat_id: str) -> int:
        for idx, seat in enumerate(self.seats):
            if seat.seat_id == seat_id:
                return idx
        raise ValueError(f"Seat {seat_id!r} not found.")

    def to_snapshot(self) -> dict[str, Any]:
        """Serialize state excluding undo_stack (used for undo checkpoints)."""
        return {
            "round_number": self.round_number,
            "fsm_state": self.fsm_state.value,
            "seats": [s.to_dict() for s in self.seats],
            "dealer": self.dealer.to_dict(),
            "active_seat_index": self.active_seat_index,
            "active_hand_index": self.active_hand_index,
            "active_seat_id": self.active_seat_id,
            "active_split_index": self.active_split_index,
            "awaiting_hit": self.awaiting_hit,
            "bets_closed": self.bets_closed,
            "side_bets": [sb.to_dict() for sb in self.side_bets],
        }

    def to_dict(self) -> dict[str, Any]:
        data = self.to_snapshot()
        data["undo_stack"] = self.undo_stack
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RoundState:
        raw_seats = [SeatState.from_dict(s) for s in data.get("seats", [])]
        if raw_seats:
            # Backward compat: ensure newly added seats (PLAYER_6, PLAYER_7) exist on legacy round JSONs
            existing_ids = {s.seat_id for s in raw_seats}
            for sid in SEAT_IDS:
                if sid not in existing_ids:
                    raw_seats.append(SeatState(seat_id=sid, active=False))
        else:
            raw_seats = [SeatState(seat_id=s, active=(s == "PLAYER_1")) for s in SEAT_IDS]
        return cls(
            round_number=int(data.get("round_number", 0)),
            fsm_state=FSMState(data.get("fsm_state", FSMState.IDLE.value)),
            seats=raw_seats,
            dealer=DealerState.from_dict(data["dealer"]) if "dealer" in data else DealerState(),
            active_seat_index=data.get("active_seat_index"),
            active_hand_index=data.get("active_hand_index"),
            awaiting_hit=bool(data.get("awaiting_hit", False)),
            bets_closed=bool(data.get("bets_closed", False)),
            side_bets=[SideBetRecord.from_dict(sb) for sb in data.get("side_bets", [])],
            undo_stack=list(data.get("undo_stack", [])),
        )

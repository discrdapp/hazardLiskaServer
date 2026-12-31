"""Canonical card definitions and validation helpers loaded from shared-types."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Final


def _locate_cards_json() -> Path:
    current = Path(__file__).resolve()
    for parent in current.parents:
        candidate = parent / "packages" / "shared-types" / "cards.json"
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        "Could not locate packages/shared-types/cards.json from " + str(current)
    )


_CARDS_DATA: dict[str, object] = json.loads(_locate_cards_json().read_text(encoding="utf-8"))

HIDDEN_CARD: Final[str] = str(_CARDS_DATA["hidden_code"])
SUITS: Final[tuple[str, ...]] = tuple(str(s) for s in _CARDS_DATA["suits"])  # type: ignore[union-attr]
RANKS: Final[tuple[str, ...]] = tuple(str(r) for r in _CARDS_DATA["ranks"])  # type: ignore[union-attr]
CANONICAL_CARDS: Final[tuple[str, ...]] = tuple(str(c) for c in _CARDS_DATA["cards"])  # type: ignore[union-attr]
ALL_CARD_CODES: Final[tuple[str, ...]] = tuple(str(c) for c in _CARDS_DATA["all_codes"])  # type: ignore[union-attr]
SEAT_IDS: Final[tuple[str, ...]] = tuple(str(s) for s in _CARDS_DATA["seats"])  # type: ignore[union-attr]
DEALER_ZONE: Final[str] = str(_CARDS_DATA["dealer_zone"])
DISCARD_ZONE: Final[str] = "DISCARD"

CANONICAL_CARD_SET: Final[frozenset[str]] = frozenset(CANONICAL_CARDS)
ALL_CARD_CODE_SET: Final[frozenset[str]] = frozenset(ALL_CARD_CODES)
SEAT_ID_SET: Final[frozenset[str]] = frozenset(SEAT_IDS)
ZONE_ID_SET: Final[frozenset[str]] = frozenset((*SEAT_IDS, DEALER_ZONE))
DETECTION_ZONE_ID_SET: Final[frozenset[str]] = frozenset((*SEAT_IDS, DEALER_ZONE, DISCARD_ZONE))

if len(CANONICAL_CARDS) != 52 or len(CANONICAL_CARD_SET) != 52:
    raise RuntimeError("cards.json must define exactly 52 unique canonical cards.")
if HIDDEN_CARD != "HIDDEN":
    raise RuntimeError("cards.json hidden_code must be 'HIDDEN'.")
if len(ALL_CARD_CODE_SET) != 53:
    raise RuntimeError("cards.json must define exactly 53 unique codes including HIDDEN.")


class EngineError(Exception):
    """Base error for deterministic Blackjack engine violations."""


class InvalidCardError(EngineError):
    """Raised when an unknown or disallowed card code is supplied."""


class InvalidRuleError(EngineError):
    """Raised when table rules violate canonical schema constraints."""


class InvalidStateTransitionError(EngineError):
    """Raised when an operation is invalid for the current FSM state."""


class IllegalActionError(EngineError):
    """Raised when a player/dealer action is illegal for the current hand."""


class DuplicateCardError(EngineError):
    """Raised when dealing a card whose remaining shoe count is zero."""


class BetValidationError(EngineError):
    """Raised when a bet violates seat, limit, or duplicate-bet rules."""


class UndoError(EngineError):
    """Raised when there is no card operation available to undo."""


def validate_card_code(card_code: str, *, allow_hidden: bool = False) -> str:
    """Strictly validate a canonical card code (case-sensitive)."""
    if not isinstance(card_code, str):
        raise InvalidCardError(f"Card code must be a string, got {type(card_code).__name__}.")
    if card_code == HIDDEN_CARD:
        if allow_hidden:
            return card_code
        raise InvalidCardError("Card code 'HIDDEN' is not allowed in this context.")
    if card_code not in CANONICAL_CARD_SET:
        raise InvalidCardError(f"Unknown card code: {card_code!r}.")
    return card_code


def validate_zone_id(zone_id: str) -> str:
    """Validate that a zone identifier is DEALER or PLAYER_1..PLAYER_7."""
    if not isinstance(zone_id, str) or zone_id not in ZONE_ID_SET:
        raise IllegalActionError(f"Unknown zone_id: {zone_id!r}.")
    return zone_id


def validate_detection_zone_id(zone_id: str) -> str:
    """Validate that a zone identifier is DEALER, PLAYER_1..PLAYER_7, or DISCARD."""
    if not isinstance(zone_id, str) or zone_id not in DETECTION_ZONE_ID_SET:
        raise IllegalActionError(f"Unknown detection zone_id: {zone_id!r}.")
    return zone_id


def validate_seat_id(seat_id: str) -> str:
    """Validate that a seat identifier is PLAYER_1..PLAYER_7."""
    if not isinstance(seat_id, str) or seat_id not in SEAT_ID_SET:
        raise IllegalActionError(f"Unknown seat_id: {seat_id!r}.")
    return seat_id


def card_suit(card_code: str) -> str:
    """Return suit code ('C', 'D', 'H', 'S') for a canonical non-hidden card."""
    validate_card_code(card_code, allow_hidden=False)
    return card_code[-1]


def card_rank(card_code: str) -> str:
    """Return rank code ('2'..'10', 'J', 'Q', 'K', 'A') for a canonical non-hidden card."""
    validate_card_code(card_code, allow_hidden=False)
    return card_code[:-1]


def is_ace(card_code: str) -> bool:
    return card_rank(card_code) == "A"


def card_base_value(card_code: str) -> int:
    """Return hard Blackjack point value (Ace=1, 2..9=face, 10/J/Q/K=10)."""
    rank = card_rank(card_code)
    if rank == "A":
        return 1
    if rank in {"10", "J", "Q", "K"}:
        return 10
    return int(rank)


def card_pair_value(card_code: str) -> int:
    """Return split-equality value (Ace=11, 2..9=face, 10/J/Q/K=10)."""
    rank = card_rank(card_code)
    if rank == "A":
        return 11
    if rank in {"10", "J", "Q", "K"}:
        return 10
    return int(rank)

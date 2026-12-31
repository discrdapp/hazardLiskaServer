"""Shoe composition tracker with penetration threshold and duplicate-card guard."""

from __future__ import annotations

import random
from typing import Any

from .cards import CANONICAL_CARDS, DuplicateCardError, InvalidCardError, validate_card_code
from .models import VALID_DECK_COUNTS


class ShoeTracker:
    """Tracks exact remaining counts for all 52 canonical cards in a multi-deck shoe."""

    def __init__(
        self,
        deck_count: int = 6,
        penetration_threshold: float = 0.75,
        remaining_counts: dict[str, int] | None = None,
    ) -> None:
        if isinstance(deck_count, bool) or deck_count not in VALID_DECK_COUNTS:
            raise ValueError(f"deck_count must be one of {sorted(VALID_DECK_COUNTS)}.")
        if not (0.0 < float(penetration_threshold) <= 1.0):
            raise ValueError("penetration_threshold must be in (0, 1].")

        self.deck_count = int(deck_count)
        self.penetration_threshold = float(penetration_threshold)
        self.total_cards = self.deck_count * 52

        if remaining_counts is None:
            self.remaining_counts: dict[str, int] = {c: self.deck_count for c in CANONICAL_CARDS}
        else:
            validated: dict[str, int] = {}
            for code in CANONICAL_CARDS:
                if code not in remaining_counts:
                    raise InvalidCardError(f"Missing card code in remaining_counts: {code!r}.")
                count = remaining_counts[code]
                if isinstance(count, bool) or not isinstance(count, int) or not (0 <= count <= self.deck_count):
                    raise ValueError(f"Invalid count {count!r} for card {code!r} (expected 0..{self.deck_count}).")
                validated[code] = count
            extra = set(remaining_counts.keys()) - set(CANONICAL_CARDS)
            if extra:
                raise InvalidCardError(f"Unknown card codes in remaining_counts: {sorted(extra)!r}.")
            self.remaining_counts = validated

    @property
    def cards_remaining(self) -> int:
        return sum(self.remaining_counts.values())

    @property
    def cards_dealt(self) -> int:
        return self.total_cards - self.cards_remaining

    @property
    def penetration(self) -> float:
        return self.cards_dealt / self.total_cards

    @property
    def needs_reshuffle(self) -> bool:
        return self.penetration >= self.penetration_threshold

    def can_deal_card(self, card_code: str) -> bool:
        """Return True iff the canonical card still has at least 1 copy remaining in the shoe."""
        validate_card_code(card_code, allow_hidden=False)
        return self.remaining_counts[card_code] > 0

    def remove_card(self, card_code: str) -> None:
        """Remove one copy of card_code from the shoe, raising DuplicateCardError if exhausted."""
        validate_card_code(card_code, allow_hidden=False)
        if self.remaining_counts[card_code] <= 0:
            raise DuplicateCardError(
                f"Impossible duplicate card {card_code!r}: 0 copies remaining in {self.deck_count}-deck shoe."
            )
        self.remaining_counts[card_code] -= 1

    def restore_card(self, card_code: str) -> None:
        """Return one copy of card_code to the shoe (used during undo rollback)."""
        validate_card_code(card_code, allow_hidden=False)
        if self.remaining_counts[card_code] >= self.deck_count:
            raise ValueError(
                f"Cannot restore {card_code!r}: count already at deck_count ({self.deck_count})."
            )
        self.remaining_counts[card_code] += 1

    def reshuffle(self, deck_count: int | None = None, penetration_threshold: float | None = None) -> None:
        """Reset shoe to full deck composition."""
        if deck_count is not None:
            if isinstance(deck_count, bool) or deck_count not in VALID_DECK_COUNTS:
                raise ValueError(f"deck_count must be one of {sorted(VALID_DECK_COUNTS)}.")
            self.deck_count = int(deck_count)
            self.total_cards = self.deck_count * 52
        if penetration_threshold is not None:
            if not (0.0 < float(penetration_threshold) <= 1.0):
                raise ValueError("penetration_threshold must be in (0, 1].")
            self.penetration_threshold = float(penetration_threshold)
        self.remaining_counts = {c: self.deck_count for c in CANONICAL_CARDS}

    def draw_deterministic(self, rng: random.Random) -> str:
        """Draw and remove one card deterministically using a caller-supplied PRNG."""
        pool: list[str] = []
        for code in CANONICAL_CARDS:
            count = self.remaining_counts[code]
            if count > 0:
                pool.extend([code] * count)
        if not pool:
            raise DuplicateCardError("Shoe is empty; reshuffle required.")
        chosen = rng.choice(pool)
        self.remove_card(chosen)
        return chosen

    def to_dict(self) -> dict[str, Any]:
        return {
            "deck_count": self.deck_count,
            "penetration_threshold": self.penetration_threshold,
            "total_cards": self.total_cards,
            "cards_remaining": self.cards_remaining,
            "cards_dealt": self.cards_dealt,
            "penetration": round(self.penetration, 6),
            "needs_reshuffle": self.needs_reshuffle,
            "remaining_counts": dict(self.remaining_counts),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ShoeTracker:
        return cls(
            deck_count=int(data["deck_count"]),
            penetration_threshold=float(data.get("penetration_threshold", 0.75)),
            remaining_counts=dict(data["remaining_counts"]),
        )

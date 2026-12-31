"""Pure Blackjack hand scoring logic (including multi-Ace soft/hard handling)."""

from __future__ import annotations

from collections.abc import Sequence

from .cards import HIDDEN_CARD, card_base_value, is_ace, validate_card_code
from .models import CardInHand, HandScore, TableRules


def score_card_codes(
    card_codes: Sequence[str],
    *,
    is_split_hand: bool = False,
    allow_hidden: bool = True,
) -> HandScore:
    """Compute canonical Blackjack score from card codes.

    Multi-Ace behavior:
      - A + A + 9 => hard=11, soft=21, best=21, is_soft=True, is_blackjack=False
      - A + A + 9 + K => hard=21, soft=None, best=21, is_soft=False, is_blackjack=False
      - A + K (non-split) => hard=11, soft=21, best=21, is_soft=True, is_blackjack=True
      - A + K (split hand) => hard=11, soft=21, best=21, is_soft=True, is_blackjack=False
    """
    hard_total = 0
    ace_count = 0
    visible_count = 0

    for code in card_codes:
        validate_card_code(code, allow_hidden=allow_hidden)
        if code == HIDDEN_CARD:
            continue
        visible_count += 1
        hard_total += card_base_value(code)
        if is_ace(code):
            ace_count += 1

    soft_total: int | None = None
    if ace_count > 0 and hard_total + 10 <= 21:
        soft_total = hard_total + 10

    is_soft = soft_total is not None
    best_total = soft_total if soft_total is not None else hard_total
    is_bust = best_total > 21
    is_blackjack = (not is_split_hand) and visible_count == 2 and best_total == 21

    return HandScore(
        best_total=best_total,
        hard_total=hard_total,
        soft_total=soft_total,
        is_soft=is_soft,
        is_blackjack=is_blackjack,
        is_bust=is_bust,
    )


def score_hand_cards(
    cards: Sequence[CardInHand],
    *,
    is_split_hand: bool = False,
    include_hidden: bool = False,
) -> HandScore:
    """Score a sequence of CardInHand entries, hiding face-down cards unless requested."""
    visible_codes: list[str] = []
    for card in cards:
        if card.is_hidden and not include_hidden:
            continue
        if card.card_code == HIDDEN_CARD:
            continue
        visible_codes.append(card.card_code)
    return score_card_codes(visible_codes, is_split_hand=is_split_hand, allow_hidden=False)


def dealer_should_hit(score: HandScore, rules: TableRules) -> bool:
    """Determine if the dealer must draw another card under S17 or H17 rules."""
    if score.is_bust:
        return False
    if score.best_total < 17:
        return True
    if score.best_total == 17 and score.is_soft and rules.dealer_hits_soft_17:
        return True
    return False

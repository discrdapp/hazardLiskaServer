"""Pure, deterministic Blackjack side-bet evaluators (Perfect Pairs, 21+3, Bet Behind)."""

from __future__ import annotations

from dataclasses import dataclass

from .cards import card_rank, card_suit, validate_card_code
from .models import HandOutcome
from .payouts import blackjack_profit, surrender_refund_amount

_RED_SUITS: frozenset[str] = frozenset({"H", "D"})
_RANK_ORDER: dict[str, int] = {
    "2": 2,
    "3": 3,
    "4": 4,
    "5": 5,
    "6": 6,
    "7": 7,
    "8": 8,
    "9": 9,
    "10": 10,
    "J": 11,
    "Q": 12,
    "K": 13,
    "A": 14,
}


@dataclass(frozen=True, slots=True)
class SideBetEvalResult:
    won: bool
    status: str  # "WON" | "LOST" | "PUSH"
    outcome_label: str | None
    multiplier: int | None
    profit: int  # Net profit/loss relative to wager (negative on loss)
    total_return: int  # Chips returned to wallet (0 on loss, bet on push, bet + profit on win)


def _is_red(suit: str) -> bool:
    return suit in _RED_SUITS


def evaluate_player_pair(card1: str, card2: str, bet_amount: int) -> SideBetEvalResult:
    """Evaluate Perfect Pairs side bet on a seat's initial 2 cards.

    Payouts:
      - Perfect Pair (same rank, same suit): 25:1
      - Colored Pair (same rank, same color, different suit): 12:1
      - Mixed Pair (same rank, different color): 6:1
    """
    validate_card_code(card1, allow_hidden=False)
    validate_card_code(card2, allow_hidden=False)
    if bet_amount <= 0:
        raise ValueError("bet_amount must be positive.")

    r1, s1 = card_rank(card1), card_suit(card1)
    r2, s2 = card_rank(card2), card_suit(card2)

    if r1 != r2:
        return SideBetEvalResult(
            won=False,
            status="LOST",
            outcome_label="No Pair",
            multiplier=0,
            profit=-bet_amount,
            total_return=0,
        )

    if s1 == s2:
        mult, label = 25, "Perfect Pair"
    elif _is_red(s1) == _is_red(s2):
        mult, label = 12, "Colored Pair"
    else:
        mult, label = 6, "Mixed Pair"

    profit = bet_amount * mult
    return SideBetEvalResult(
        won=True,
        status="WON",
        outcome_label=label,
        multiplier=mult,
        profit=profit,
        total_return=bet_amount + profit,
    )


def _is_straight_3(r1: str, r2: str, r3: str) -> bool:
    """Check if 3 ranks form a consecutive sequence (supports A-2-3 and Q-K-A)."""
    vals = sorted((_RANK_ORDER[r1], _RANK_ORDER[r2], _RANK_ORDER[r3]))
    if len(set(vals)) != 3:
        return False
    # Standard sequence (e.g., 5-6-7 or Q-K-A = 12,13,14)
    if vals[1] == vals[0] + 1 and vals[2] == vals[1] + 1:
        return True
    # Ace-low sequence: A-2-3 => sorted values [2, 3, 14]
    if vals == [2, 3, 14]:
        return True
    return False


def evaluate_21_plus_3(
    card1: str,
    card2: str,
    dealer_up_card: str,
    bet_amount: int,
) -> SideBetEvalResult:
    """Evaluate 21+3 side bet on player's initial 2 cards + dealer's face-up card.

    Payouts (checked in descending order):
      - Suited Trips (3 same rank, same suit): 100:1
      - Straight Flush (3 sequential ranks, same suit): 40:1
      - Three of a Kind (3 same rank): 30:1
      - Straight (3 sequential ranks): 10:1
      - Flush (3 same suit): 5:1
    """
    validate_card_code(card1, allow_hidden=False)
    validate_card_code(card2, allow_hidden=False)
    validate_card_code(dealer_up_card, allow_hidden=False)
    if bet_amount <= 0:
        raise ValueError("bet_amount must be positive.")

    r1, s1 = card_rank(card1), card_suit(card1)
    r2, s2 = card_rank(card2), card_suit(card2)
    r3, s3 = card_rank(dealer_up_card), card_suit(dealer_up_card)

    is_flush = s1 == s2 == s3
    is_trips = r1 == r2 == r3
    is_straight = _is_straight_3(r1, r2, r3)

    if is_trips and is_flush:
        mult, label = 100, "Suited Trips"
    elif is_straight and is_flush:
        mult, label = 40, "Straight Flush"
    elif is_trips:
        mult, label = 30, "Three of a Kind"
    elif is_straight:
        mult, label = 10, "Straight"
    elif is_flush:
        mult, label = 5, "Flush"
    else:
        return SideBetEvalResult(
            won=False,
            status="LOST",
            outcome_label="No 21+3",
            multiplier=0,
            profit=-bet_amount,
            total_return=0,
        )

    profit = bet_amount * mult
    return SideBetEvalResult(
        won=True,
        status="WON",
        outcome_label=label,
        multiplier=mult,
        profit=profit,
        total_return=bet_amount + profit,
    )


def evaluate_bet_behind(
    outcome: HandOutcome | None,
    behind_amount: int,
    *,
    blackjack_payout: str = "3:2",
) -> SideBetEvalResult:
    """Mirror the followed seat's primary hand outcome ratio onto a Bet Behind wager."""
    if behind_amount <= 0:
        raise ValueError("behind_amount must be positive.")

    if outcome == HandOutcome.BLACKJACK:
        profit = blackjack_profit(behind_amount, blackjack_payout)
        return SideBetEvalResult(
            won=True,
            status="WON",
            outcome_label=f"BJ {blackjack_payout}",
            multiplier=None,
            profit=profit,
            total_return=behind_amount + profit,
        )
    if outcome == HandOutcome.WIN:
        return SideBetEvalResult(
            won=True,
            status="WON",
            outcome_label="Win 1:1",
            multiplier=1,
            profit=behind_amount,
            total_return=behind_amount * 2,
        )
    if outcome == HandOutcome.PUSH:
        return SideBetEvalResult(
            won=False,
            status="PUSH",
            outcome_label="Push",
            multiplier=0,
            profit=0,
            total_return=behind_amount,
        )
    if outcome == HandOutcome.SURRENDER:
        refund = surrender_refund_amount(behind_amount)
        return SideBetEvalResult(
            won=False,
            status="LOST",
            outcome_label="Surrender",
            multiplier=0,
            profit=refund - behind_amount,
            total_return=refund,
        )
    return SideBetEvalResult(
        won=False,
        status="LOST",
        outcome_label="Loss",
        multiplier=0,
        profit=-behind_amount,
        total_return=0,
    )

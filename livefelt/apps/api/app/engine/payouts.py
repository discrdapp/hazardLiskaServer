"""Pure integer-chip Blackjack payout calculations."""

from __future__ import annotations

from dataclasses import dataclass

from .models import HandOutcome, HandScore, HandState, HandStatus, TableRules


@dataclass(frozen=True, slots=True)
class HandSettlement:
    outcome: HandOutcome
    payout_amount: int  # Net profit/loss relative to main bet
    total_return: int  # Total chips returned to wallet for main bet
    insurance_payout_amount: int  # Net profit/loss relative to insurance bet
    insurance_return: int  # Total chips returned to wallet for insurance bet


def blackjack_profit(bet_amount: int, ratio: str) -> int:
    """Compute integer chip profit for a natural blackjack (floor avoids minting fractional chips)."""
    if ratio == "3:2":
        return (bet_amount * 3) // 2
    if ratio == "6:5":
        return (bet_amount * 6) // 5
    raise ValueError(f"Unsupported blackjack payout ratio: {ratio!r}.")


def surrender_refund_amount(bet_amount: int) -> int:
    """Compute 50% late-surrender refund in integer chips."""
    return bet_amount // 2


def settle_hand(hand: HandState, dealer_score: HandScore, rules: TableRules) -> HandSettlement:
    """Settle a single player hand against the revealed dealer score."""
    bet = hand.bet_amount
    dealer_bj = dealer_score.is_blackjack

    if hand.insurance_amount > 0:
        if dealer_bj:
            ins_net = hand.insurance_amount * 2
            ins_return = hand.insurance_amount * 3
        else:
            ins_net = -hand.insurance_amount
            ins_return = 0
    else:
        ins_net = 0
        ins_return = 0

    if hand.status == HandStatus.SURRENDERED:
        refund = surrender_refund_amount(bet)
        return HandSettlement(
            outcome=HandOutcome.SURRENDER,
            payout_amount=refund - bet,
            total_return=refund,
            insurance_payout_amount=ins_net,
            insurance_return=ins_return,
        )

    if hand.status == HandStatus.BUSTED or hand.score.is_bust:
        return HandSettlement(
            outcome=HandOutcome.LOSS,
            payout_amount=-bet,
            total_return=0,
            insurance_payout_amount=ins_net,
            insurance_return=ins_return,
        )

    if hand.score.is_blackjack:
        if dealer_bj:
            return HandSettlement(
                outcome=HandOutcome.PUSH,
                payout_amount=0,
                total_return=bet,
                insurance_payout_amount=ins_net,
                insurance_return=ins_return,
            )
        profit = blackjack_profit(bet, rules.blackjack_payout)
        return HandSettlement(
            outcome=HandOutcome.BLACKJACK,
            payout_amount=profit,
            total_return=bet + profit,
            insurance_payout_amount=ins_net,
            insurance_return=ins_return,
        )

    if dealer_bj:
        return HandSettlement(
            outcome=HandOutcome.LOSS,
            payout_amount=-bet,
            total_return=0,
            insurance_payout_amount=ins_net,
            insurance_return=ins_return,
        )

    if dealer_score.is_bust or hand.score.best_total > dealer_score.best_total:
        return HandSettlement(
            outcome=HandOutcome.WIN,
            payout_amount=bet,
            total_return=bet * 2,
            insurance_payout_amount=ins_net,
            insurance_return=ins_return,
        )

    if hand.score.best_total < dealer_score.best_total:
        return HandSettlement(
            outcome=HandOutcome.LOSS,
            payout_amount=-bet,
            total_return=0,
            insurance_payout_amount=ins_net,
            insurance_return=ins_return,
        )

    return HandSettlement(
        outcome=HandOutcome.PUSH,
        payout_amount=0,
        total_return=bet,
        insurance_payout_amount=ins_net,
        insurance_return=ins_return,
    )

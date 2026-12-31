"""Comprehensive unit tests for the pure deterministic Blackjack engine."""

from __future__ import annotations

import pytest

from app.engine import (
    CANONICAL_CARDS,
    DEALER_ZONE,
    HIDDEN_CARD,
    BetValidationError,
    BlackjackEngine,
    DuplicateCardError,
    FSMState,
    HandOutcome,
    HandStatus,
    IllegalActionError,
    InvalidCardError,
    InvalidRuleError,
    InvalidStateTransitionError,
    PlayerAction,
    ShoeTracker,
    TableRules,
    UndoError,
    dealer_should_hit,
    score_card_codes,
    validate_card_code,
)


def _deal_initial(
    engine: BlackjackEngine,
    p1: tuple[str, str],
    dealer: tuple[str, str],
    *,
    bet: int = 100,
    dealer_hole_hidden: bool = False,
) -> None:
    engine.start_round()
    engine.place_bet("PLAYER_1", bet)
    engine.deal_card("PLAYER_1", p1[0])
    engine.deal_card(DEALER_ZONE, dealer[0])
    engine.deal_card("PLAYER_1", p1[1])
    if dealer[1] == HIDDEN_CARD:
        engine.deal_card(DEALER_ZONE, HIDDEN_CARD)
    else:
        engine.deal_card(DEALER_ZONE, dealer[1], is_hidden=dealer_hole_hidden)


def test_canonical_cards_and_validation() -> None:
    assert len(CANONICAL_CARDS) == 52
    assert len(set(CANONICAL_CARDS)) == 52
    assert validate_card_code("10S") == "10S"
    assert validate_card_code("AC") == "AC"
    assert validate_card_code(HIDDEN_CARD, allow_hidden=True) == "HIDDEN"

    with pytest.raises(InvalidCardError):
        validate_card_code(HIDDEN_CARD, allow_hidden=False)
    for bad in ("as", "10c", "TC", "1S", "XX", "JOKER", "", " 2C", "2C "):
        with pytest.raises(InvalidCardError):
            validate_card_code(bad, allow_hidden=True)


def test_multi_ace_scoring() -> None:
    s1 = score_card_codes(["AS", "AH", "9C"])
    assert (s1.best_total, s1.hard_total, s1.soft_total, s1.is_soft, s1.is_blackjack, s1.is_bust) == (
        21, 11, 21, True, False, False
    )

    s2 = score_card_codes(["AS", "AH", "9C", "KD"])
    assert (s2.best_total, s2.hard_total, s2.soft_total, s2.is_soft, s2.is_blackjack, s2.is_bust) == (
        21, 21, None, False, False, False
    )

    s3 = score_card_codes(["AS", "AH", "9C", "KD", "2S"])
    assert (s3.best_total, s3.hard_total, s3.is_soft, s3.is_bust) == (23, 23, False, True)

    s4 = score_card_codes(["AC", "6D"])
    assert (s4.best_total, s4.hard_total, s4.soft_total, s4.is_soft) == (17, 7, 17, True)

    bj = score_card_codes(["AH", "KH"])
    assert bj.is_blackjack is True
    assert bj.best_total == 21

    split_21 = score_card_codes(["AH", "KH"], is_split_hand=True)
    assert split_21.is_blackjack is False
    assert split_21.best_total == 21
    assert split_21.is_soft is True


def test_table_rules_validation() -> None:
    default = TableRules()
    assert default.deck_count == 6
    assert default.dealer_hits_soft_17 is False
    assert default.blackjack_payout == "3:2"
    assert default.active_seats == ("PLAYER_1",)

    with pytest.raises(InvalidRuleError):
        TableRules(deck_count=3)
    with pytest.raises(InvalidRuleError):
        TableRules(blackjack_payout="2:1")
    with pytest.raises(InvalidRuleError):
        TableRules(max_splits=4)
    with pytest.raises(InvalidRuleError):
        TableRules(min_bet=100, max_bet=50)
    with pytest.raises(InvalidRuleError):
        TableRules(active_seats=("PLAYER_1", "PLAYER_1"))
    with pytest.raises(InvalidRuleError):
        TableRules(active_seats=("PLAYER_8",))


@pytest.mark.parametrize("ratio,expected_profit,expected_return", [("3:2", 150, 250), ("6:5", 120, 220)])
def test_natural_blackjack_payouts(ratio: str, expected_profit: int, expected_return: int) -> None:
    engine = BlackjackEngine(rules=TableRules(blackjack_payout=ratio))
    _deal_initial(engine, ("AS", "KC"), ("10H", "8D"), bet=100)
    assert engine.state.fsm_state == FSMState.SETTLEMENT
    hand = engine.state.get_seat("PLAYER_1").hands[0]
    assert hand.outcome == HandOutcome.BLACKJACK
    assert hand.payout_amount == expected_profit
    assert hand.total_return == expected_return


def test_blackjack_vs_blackjack_push() -> None:
    engine = BlackjackEngine()
    _deal_initial(engine, ("AS", "KC"), ("10H", "AD"), bet=100)
    assert engine.state.fsm_state == FSMState.SETTLEMENT
    hand = engine.state.get_seat("PLAYER_1").hands[0]
    assert hand.outcome == HandOutcome.PUSH
    assert hand.payout_amount == 0
    assert hand.total_return == 100


def test_regular_win_loss_push_and_bust() -> None:
    # Win
    eng = BlackjackEngine()
    _deal_initial(eng, ("10C", "9D"), ("10H", "7D"), bet=100)
    eng.apply_action(PlayerAction.STAND)
    assert eng.state.fsm_state == FSMState.SETTLEMENT
    assert eng.state.get_seat("PLAYER_1").hands[0].outcome == HandOutcome.WIN
    assert eng.state.get_seat("PLAYER_1").hands[0].payout_amount == 100
    assert eng.state.get_seat("PLAYER_1").hands[0].total_return == 200

    # Push
    eng = BlackjackEngine()
    _deal_initial(eng, ("10C", "8D"), ("10H", "8C"), bet=100)
    eng.apply_action(PlayerAction.STAND)
    assert eng.state.get_seat("PLAYER_1").hands[0].outcome == HandOutcome.PUSH
    assert eng.state.get_seat("PLAYER_1").hands[0].payout_amount == 0
    assert eng.state.get_seat("PLAYER_1").hands[0].total_return == 100

    # Bust
    eng = BlackjackEngine()
    _deal_initial(eng, ("10C", "6D"), ("10H", "7D"), bet=100)
    eng.apply_action(PlayerAction.HIT, card_code="9S")
    assert eng.state.fsm_state == FSMState.SETTLEMENT
    hand = eng.state.get_seat("PLAYER_1").hands[0]
    assert hand.outcome == HandOutcome.LOSS
    assert hand.payout_amount == -100
    assert hand.total_return == 0


def test_s17_vs_h17_dealer_loop() -> None:
    soft_17 = score_card_codes(["AS", "6D"])
    hard_17 = score_card_codes(["10S", "7D"])
    assert dealer_should_hit(soft_17, TableRules(dealer_hits_soft_17=False)) is False
    assert dealer_should_hit(soft_17, TableRules(dealer_hits_soft_17=True)) is True
    assert dealer_should_hit(hard_17, TableRules(dealer_hits_soft_17=True)) is False

    # S17 stops immediately on A+6.
    s17 = BlackjackEngine(rules=TableRules(dealer_hits_soft_17=False, allow_insurance=False))
    _deal_initial(s17, ("10C", "8D"), ("AC", "6D"), bet=100)
    s17.apply_action(PlayerAction.STAND)
    assert s17.state.fsm_state == FSMState.SETTLEMENT
    assert s17.state.get_seat("PLAYER_1").hands[0].outcome == HandOutcome.WIN

    # H17 requires dealer to hit soft 17.
    h17 = BlackjackEngine(rules=TableRules(dealer_hits_soft_17=True, allow_insurance=False))
    _deal_initial(h17, ("10C", "8D"), ("AC", "6D"), bet=100)
    h17.apply_action(PlayerAction.STAND)
    assert h17.state.fsm_state == FSMState.DEALER_TURN
    assert h17.dealer_needs_card() is True
    h17.deal_card(DEALER_ZONE, "3H")  # A+6+3 = soft 20
    assert h17.state.fsm_state == FSMState.SETTLEMENT
    assert h17.state.dealer.score.best_total == 20
    assert h17.state.get_seat("PLAYER_1").hands[0].outcome == HandOutcome.LOSS


def test_double_down_and_das_enforcement() -> None:
    # Regular double locks to 1 card and auto-stands.
    eng = BlackjackEngine()
    _deal_initial(eng, ("5C", "6D"), ("10H", "7S"), bet=100)
    res = eng.apply_action(PlayerAction.DOUBLE)
    assert res.wallet_delta == -100
    assert eng.state.fsm_state == FSMState.PLAYER_TURN
    assert eng.get_legal_actions() == []  # waiting for single double card
    eng.deal_card("PLAYER_1", "9S")  # 20 total -> auto-stand -> dealer settles
    assert eng.state.fsm_state == FSMState.SETTLEMENT
    hand = eng.state.get_seat("PLAYER_1").hands[0]
    assert hand.bet_amount == 200
    assert hand.outcome == HandOutcome.WIN
    assert hand.payout_amount == 200
    assert hand.total_return == 400

    # Double after split allowed when allow_das=True.
    das_on = BlackjackEngine(rules=TableRules(allow_das=True))
    _deal_initial(das_on, ("8C", "8D"), ("10H", "7S"), bet=100)
    das_on.apply_action(PlayerAction.SPLIT)
    das_on.deal_card("PLAYER_1", "3H")
    assert PlayerAction.DOUBLE in das_on.get_legal_actions()
    assert PlayerAction.SURRENDER not in das_on.get_legal_actions()
    das_on.apply_action(PlayerAction.DOUBLE, card_code="10S")
    assert das_on.state.active_hand_index == 1  # auto-advanced after double

    # Double after split disallowed when allow_das=False.
    das_off = BlackjackEngine(rules=TableRules(allow_das=False))
    _deal_initial(das_off, ("8C", "8D"), ("10H", "7S"), bet=100)
    das_off.apply_action(PlayerAction.SPLIT)
    das_off.deal_card("PLAYER_1", "3H")
    assert PlayerAction.DOUBLE not in das_off.get_legal_actions()
    with pytest.raises(IllegalActionError):
        das_off.apply_action(PlayerAction.DOUBLE, card_code="10S")


def test_split_aces_one_card_cap_and_not_blackjack() -> None:
    eng = BlackjackEngine()
    _deal_initial(eng, ("AS", "AH"), ("10D", "7C"), bet=100)
    eng.apply_action(PlayerAction.SPLIT)
    eng.deal_card("PLAYER_1", "KC")  # AS+KC => 21, NOT blackjack, auto-stands!
    assert eng.state.active_hand_index == 1
    h0 = eng.state.get_seat("PLAYER_1").hands[0]
    assert h0.score.best_total == 21
    assert h0.score.is_blackjack is False
    assert h0.status == HandStatus.STOOD

    eng.deal_card("PLAYER_1", "5S")  # AH+5S => 16, auto-stands -> settles
    assert eng.state.fsm_state == FSMState.SETTLEMENT
    h0 = eng.state.get_seat("PLAYER_1").hands[0]
    h1 = eng.state.get_seat("PLAYER_1").hands[1]
    assert h0.outcome == HandOutcome.WIN  # 21 vs 17 pays 1:1 (NOT 3:2!)
    assert h0.payout_amount == 100
    assert h0.total_return == 200
    assert h1.outcome == HandOutcome.LOSS


def test_split_mixed_tens_and_max_splits_cap() -> None:
    # Mixed 10-value pair is splittable.
    mixed = BlackjackEngine()
    _deal_initial(mixed, ("10C", "KH"), ("9D", "8S"), bet=100)
    assert PlayerAction.SPLIT in mixed.get_legal_actions()
    mixed.apply_action(PlayerAction.SPLIT)
    assert len(mixed.state.get_seat("PLAYER_1").hands) == 2

    # Max 3 splits => 4 hands max; 4th split must fail.
    eng = BlackjackEngine(rules=TableRules(max_splits=3))
    _deal_initial(eng, ("8C", "8D"), ("9H", "7S"), bet=100)
    eng.apply_action(PlayerAction.SPLIT)  # 2 hands
    eng.deal_card("PLAYER_1", "8H")
    eng.apply_action(PlayerAction.SPLIT)  # 3 hands
    eng.deal_card("PLAYER_1", "8S")
    eng.apply_action(PlayerAction.SPLIT)  # 4 hands (cap reached!)
    assert len(eng.state.get_seat("PLAYER_1").hands) == 4
    # Verify cap with another 8 on hand 0 (would be splittable if not capped):
    eng.deal_card("PLAYER_1", "8C")
    assert PlayerAction.SPLIT not in eng.get_legal_actions()
    with pytest.raises(IllegalActionError):
        eng.apply_action(PlayerAction.SPLIT)


def test_late_surrender() -> None:
    eng = BlackjackEngine(rules=TableRules(allow_late_surrender=True))
    _deal_initial(eng, ("10C", "6D"), ("10H", "7S"), bet=100)
    res = eng.apply_action(PlayerAction.SURRENDER)
    assert res.wallet_delta == 50
    assert res.wallet_reason == "SURRENDER"
    assert eng.state.fsm_state == FSMState.SETTLEMENT
    hand = eng.state.get_seat("PLAYER_1").hands[0]
    assert hand.outcome == HandOutcome.SURRENDER
    assert hand.payout_amount == -50
    assert hand.total_return == 50

    # Disallowed after hitting
    eng2 = BlackjackEngine(rules=TableRules(allow_late_surrender=True))
    _deal_initial(eng2, ("5C", "6D"), ("10H", "7S"), bet=100)
    eng2.apply_action(PlayerAction.HIT, card_code="4S")
    assert PlayerAction.SURRENDER not in eng2.get_legal_actions()
    with pytest.raises(IllegalActionError):
        eng2.apply_action(PlayerAction.SURRENDER)


def test_insurance_win_and_loss() -> None:
    # Insurance win with pre-dealt hidden hole card forming dealer BJ.
    win_eng = BlackjackEngine(rules=TableRules(allow_insurance=True))
    _deal_initial(win_eng, ("10C", "9D"), ("AS", "KH"), bet=100, dealer_hole_hidden=True)
    assert win_eng.state.fsm_state == FSMState.INSURANCE_OFFER
    assert set(win_eng.get_legal_actions()) == {
        PlayerAction.INSURANCE_ACCEPT,
        PlayerAction.INSURANCE_DECLINE,
    }
    ins_res = win_eng.apply_action(PlayerAction.INSURANCE_ACCEPT)
    assert ins_res.wallet_delta == -50
    assert ins_res.settled is True
    assert win_eng.state.fsm_state == FSMState.SETTLEMENT
    hand = win_eng.state.get_seat("PLAYER_1").hands[0]
    assert hand.outcome == HandOutcome.LOSS
    assert hand.insurance_payout_amount == 100  # 2:1 on 50
    assert hand.insurance_return == 150

    # Insurance win via unknown HIDDEN + peek REVEAL_HOLE_CARD.
    peek_eng = BlackjackEngine(rules=TableRules(allow_insurance=True))
    _deal_initial(peek_eng, ("10C", "9D"), ("AS", HIDDEN_CARD), bet=100)
    assert peek_eng.state.fsm_state == FSMState.INSURANCE_OFFER
    peek_eng.apply_action(PlayerAction.INSURANCE_ACCEPT)
    assert peek_eng.state.fsm_state == FSMState.PLAYER_TURN
    peek_eng.apply_action(PlayerAction.REVEAL_HOLE_CARD, card_code="QD")
    assert peek_eng.state.fsm_state == FSMState.SETTLEMENT
    assert peek_eng.state.get_seat("PLAYER_1").hands[0].insurance_payout_amount == 100

    # Insurance loss when dealer has no BJ.
    loss_eng = BlackjackEngine(rules=TableRules(allow_insurance=True))
    _deal_initial(loss_eng, ("10C", "9D"), ("AS", "7D"), bet=100, dealer_hole_hidden=True)
    loss_eng.apply_action(PlayerAction.INSURANCE_ACCEPT)
    assert loss_eng.state.fsm_state == FSMState.PLAYER_TURN
    loss_eng.apply_action(PlayerAction.STAND)
    loss_eng.apply_action(PlayerAction.REVEAL_HOLE_CARD)
    assert loss_eng.state.fsm_state == FSMState.SETTLEMENT
    hand = loss_eng.state.get_seat("PLAYER_1").hands[0]
    assert hand.outcome == HandOutcome.WIN
    assert hand.insurance_payout_amount == -50
    assert hand.insurance_return == 0


def test_shoe_penetration_duplicate_guard_and_reshuffle() -> None:
    shoe = ShoeTracker(deck_count=1, penetration_threshold=0.75)
    assert shoe.total_cards == 52
    assert shoe.needs_reshuffle is False

    for code in CANONICAL_CARDS[:38]:
        shoe.remove_card(code)
    assert shoe.cards_dealt == 38
    assert shoe.needs_reshuffle is False

    shoe.remove_card(CANONICAL_CARDS[38])  # 39 / 52 = 0.75
    assert shoe.needs_reshuffle is True

    assert shoe.can_deal_card("2C") is False
    with pytest.raises(DuplicateCardError):
        shoe.remove_card("2C")

    shoe.reshuffle()
    assert shoe.cards_dealt == 0
    assert shoe.needs_reshuffle is False
    assert shoe.can_deal_card("2C") is True


def test_duplicate_card_guard_in_engine_does_not_corrupt_undo_stack() -> None:
    eng = BlackjackEngine(rules=TableRules(deck_count=1))
    _deal_initial(eng, ("AS", "9D"), ("10H", "7S"), bet=100)
    undo_len_before = len(eng.state.undo_stack)
    with pytest.raises(DuplicateCardError):
        eng.apply_action(PlayerAction.HIT, card_code="AS")
    assert len(eng.state.undo_stack) == undo_len_before
    assert eng.state.get_seat("PLAYER_1").hands[0].score.best_total == 20


def test_undo_rollback_including_hidden_reveal_and_settlement() -> None:
    eng = BlackjackEngine()
    _deal_initial(eng, ("10C", "8D"), ("10H", HIDDEN_CARD), bet=100)
    eng.apply_action(PlayerAction.STAND)
    assert eng.state.fsm_state == FSMState.DEALER_TURN
    assert eng.shoe.cards_dealt == 3

    eng.apply_action(PlayerAction.REVEAL_HOLE_CARD, card_code="5S")
    assert eng.state.dealer.hole_revealed is True
    assert eng.shoe.cards_dealt == 4

    eng.deal_card(DEALER_ZONE, "4C")  # 19 -> settles
    assert eng.state.fsm_state == FSMState.SETTLEMENT
    assert eng.shoe.cards_dealt == 5

    # Undo settling hit card
    info1 = eng.undo_last_card()
    assert info1["card_code"] == "4C"
    assert eng.state.fsm_state == FSMState.DEALER_TURN
    assert eng.state.dealer.score.best_total == 15
    assert eng.shoe.cards_dealt == 4
    assert eng.shoe.can_deal_card("4C") is True

    # Undo hole card reveal
    info2 = eng.undo_last_card()
    assert info2["kind"] == "HOLE_REVEALED"
    assert eng.state.dealer.hole_revealed is False
    assert eng.state.dealer.cards[1].card_code == HIDDEN_CARD
    assert eng.shoe.cards_dealt == 3

    # Clear all undo entries then expect UndoError
    while eng.state.undo_stack:
        eng.undo_last_card()
    with pytest.raises(UndoError):
        eng.undo_last_card()


def test_multi_seat_betting_and_turn_order() -> None:
    eng = BlackjackEngine(rules=TableRules(active_seats=("PLAYER_1", "PLAYER_2")))
    eng.start_round()
    eng.place_bet("PLAYER_1", 50)
    assert eng.state.fsm_state == FSMState.WAITING_FOR_BETS
    with pytest.raises(BetValidationError):
        eng.place_bet("PLAYER_1", 50)
    with pytest.raises(BetValidationError):
        eng.place_bet("PLAYER_3", 50)

    eng.place_bet("PLAYER_2", 75)
    assert eng.state.fsm_state == FSMState.INITIAL_DEAL

    eng.deal_card("PLAYER_1", "10C")
    eng.deal_card("PLAYER_2", "9H")
    eng.deal_card(DEALER_ZONE, "10S")
    eng.deal_card("PLAYER_1", "7C")
    eng.deal_card("PLAYER_2", "8D")
    eng.deal_card(DEALER_ZONE, "8S")
    assert eng.state.fsm_state == FSMState.PLAYER_TURN
    assert eng.current_hand().seat_id == "PLAYER_1"

    eng.apply_action(PlayerAction.STAND)
    assert eng.current_hand().seat_id == "PLAYER_2"
    eng.apply_action(PlayerAction.STAND)
    assert eng.state.fsm_state == FSMState.SETTLEMENT
    assert eng.state.get_seat("PLAYER_1").hands[0].outcome == HandOutcome.LOSS
    assert eng.state.get_seat("PLAYER_2").hands[0].outcome == HandOutcome.LOSS


def test_next_round_lifecycle_and_invalid_transitions() -> None:
    eng = BlackjackEngine()
    with pytest.raises(InvalidStateTransitionError):
        eng.place_bet("PLAYER_1", 100)
    _deal_initial(eng, ("10C", "9D"), ("10H", "7D"), bet=100)
    eng.apply_action(PlayerAction.STAND)
    assert eng.state.fsm_state == FSMState.SETTLEMENT
    eng.apply_action(PlayerAction.NEXT_ROUND)
    assert eng.state.fsm_state == FSMState.ROUND_CLEANUP
    eng.start_round()
    assert eng.state.fsm_state == FSMState.WAITING_FOR_BETS
    assert eng.state.round_number == 2

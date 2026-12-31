"""Pure, deterministic Blackjack FSM engine decoupled from HTTP, DB, and WebSockets."""

from __future__ import annotations

from dataclasses import dataclass
import uuid
from typing import Any

from .cards import (
    DEALER_ZONE,
    HIDDEN_CARD,
    SEAT_IDS,
    BetValidationError,
    DuplicateCardError,
    IllegalActionError,
    InvalidCardError,
    InvalidStateTransitionError,
    UndoError,
    card_pair_value,
    card_rank,
    is_ace,
    validate_card_code,
    validate_seat_id,
    validate_zone_id,
)
from .models import (
    VALID_SIDE_BET_TYPES,
    CardInHand,
    DealerState,
    FSMState,
    HandState,
    HandStatus,
    PlayerAction,
    RoundState,
    SeatState,
    SideBetRecord,
    TableRules,
)
from .payouts import settle_hand
from .scoring import dealer_should_hit, score_hand_cards
from .shoe import ShoeTracker
from .side_bets import evaluate_21_plus_3, evaluate_bet_behind, evaluate_player_pair


@dataclass(frozen=True, slots=True)
class ActionResult:
    """Side-effect descriptor returned by engine mutations for atomic DB/ledger handling."""

    event_type: str
    wallet_delta: int = 0  # Relative delta for caller's wallet (negative = wager, positive = refund)
    wallet_reason: str | None = None
    seat_id: str | None = None
    split_index: int | None = None
    card_code: str | None = None
    revealed_hole_card: bool = False
    settled: bool = False


class BlackjackEngine:
    """Authoritative Blackjack state machine operating purely on (rules, shoe, round_state)."""

    def __init__(
        self,
        rules: TableRules | None = None,
        shoe: ShoeTracker | None = None,
        round_state: RoundState | None = None,
    ) -> None:
        self.rules = rules or TableRules()
        self.shoe = shoe or ShoeTracker(
            deck_count=self.rules.deck_count,
            penetration_threshold=self.rules.penetration_threshold,
        )
        self.state = round_state or self._build_initial_round_state(round_number=0)

    def _build_initial_round_state(self, round_number: int) -> RoundState:
        active_set = set(self.rules.active_seats)
        seats = [SeatState(seat_id=s, active=(s in active_set)) for s in SEAT_IDS]
        return RoundState(
            round_number=round_number,
            fsm_state=FSMState.IDLE,
            seats=seats,
            dealer=DealerState(),
            active_seat_index=None,
            active_hand_index=None,
            undo_stack=[],
        )

    def _active_seat_indices(self) -> list[int]:
        indices = [i for i, seat in enumerate(self.state.seats) if seat.active]
        if self.rules.turn_order == "RIGHT_TO_LEFT":
            return list(reversed(indices))
        return indices

    def _betting_seat_indices(self) -> list[int]:
        """Seat indices that actually hold a hand/bet in the current round (in turn order)."""
        return [i for i in self._active_seat_indices() if self.state.seats[i].hands]

    def expected_initial_zone(self) -> str | None:
        """Expected next zone during INITIAL_DEAL: 1st card each betting seat -> DEALER -> 2nd card each -> DEALER."""
        if self.state.fsm_state != FSMState.INITIAL_DEAL:
            return None
        betting = [i for i, seat in enumerate(self.state.seats) if seat.active and seat.hands]
        if not betting:
            return None
        # Pass 1: 1st card to each betting seat left-to-right
        for idx in betting:
            if len(self.state.seats[idx].hands[0].cards) < 1:
                return self.state.seats[idx].seat_id
        # Dealer up-card
        if len(self.state.dealer.cards) < 1:
            return DEALER_ZONE
        # Pass 2: 2nd card to each betting seat left-to-right
        for idx in betting:
            if len(self.state.seats[idx].hands[0].cards) < 2:
                return self.state.seats[idx].seat_id
        # Dealer hole card
        if len(self.state.dealer.cards) < 2:
            return DEALER_ZONE
        return None

    def _dealer_up_card(self) -> CardInHand | None:
        if not self.state.dealer.cards:
            return None
        first = self.state.dealer.cards[0]
        if first.is_hidden or first.card_code == HIDDEN_CARD:
            return None
        return first

    def _rescore_hand(self, hand: HandState) -> None:
        hand.score = score_hand_cards(
            hand.cards,
            is_split_hand=hand.is_split_hand,
            include_hidden=False,
        )

    def _rescore_dealer(self) -> None:
        self.state.dealer.score = score_hand_cards(
            self.state.dealer.cards,
            is_split_hand=False,
            include_hidden=self.state.dealer.hole_revealed,
        )

    def _save_undo_checkpoint(
        self,
        *,
        kind: str,
        zone_id: str,
        seat_id: str | None,
        split_index: int | None,
        position_index: int,
        card_code: str,
        shoe_decremented: bool,
        previous_hidden_code: str | None = None,
    ) -> None:
        checkpoint = {
            "kind": kind,
            "zone_id": zone_id,
            "seat_id": seat_id,
            "split_index": split_index,
            "position_index": position_index,
            "card_code": card_code,
            "shoe_decremented": shoe_decremented,
            "previous_hidden_code": previous_hidden_code,
            "snapshot": self.state.to_snapshot(),
            "shoe_remaining": dict(self.shoe.remaining_counts),
        }
        self.state.undo_stack.append(checkpoint)

    def _get_current_hand(self) -> HandState:
        if self.state.active_seat_index is None or self.state.active_hand_index is None:
            raise IllegalActionError("There is no active player hand.")
        seat = self.state.seats[self.state.active_seat_index]
        return seat.hands[self.state.active_hand_index]

    def current_hand(self) -> HandState | None:
        if self.state.active_seat_index is None or self.state.active_hand_index is None:
            return None
        seat = self.state.seats[self.state.active_seat_index]
        if self.state.active_hand_index >= len(seat.hands):
            return None
        return seat.hands[self.state.active_hand_index]

    # ------------------------------------------------------------------
    # Public inspection helpers
    # ------------------------------------------------------------------
    def get_legal_actions(self) -> list[PlayerAction]:
        fsm = self.state.fsm_state
        if fsm == FSMState.INSURANCE_OFFER:
            hand = self.current_hand()
            if hand is None or hand.insurance_decided:
                return []
            return [PlayerAction.INSURANCE_ACCEPT, PlayerAction.INSURANCE_DECLINE]

        if fsm == FSMState.PLAYER_TURN:
            hand = self.current_hand()
            if hand is None or hand.status not in {HandStatus.ACTIVE, HandStatus.DOUBLED}:
                return []
            if self.state.awaiting_hit or hand.awaiting_double_card or len(hand.cards) < 2:
                return []
            actions: list[PlayerAction] = [PlayerAction.STAND]
            if not hand.is_split_aces and not hand.score.is_bust and hand.score.best_total < 21:
                actions.append(PlayerAction.HIT)
            can_double = (
                len(hand.cards) == 2
                and not hand.is_split_aces
                and not hand.is_doubled
                and (not hand.is_split_hand or self.rules.allow_das)
            )
            if can_double:
                actions.append(PlayerAction.DOUBLE)

            seat = self.state.seats[self.state.active_seat_index]  # type: ignore[index]
            splits_used = len(seat.hands) - 1
            if (
                len(hand.cards) == 2
                and not hand.is_split_aces
                and splits_used < self.rules.max_splits
                and card_pair_value(hand.cards[0].card_code) == card_pair_value(hand.cards[1].card_code)
            ):
                actions.append(PlayerAction.SPLIT)

            if (
                self.rules.allow_late_surrender
                and len(hand.cards) == 2
                and not hand.is_split_hand
            ):
                actions.append(PlayerAction.SURRENDER)
            return actions

        if fsm == FSMState.DEALER_TURN:
            if not self.state.dealer.hole_revealed and len(self.state.dealer.cards) >= 2:
                return [PlayerAction.REVEAL_HOLE_CARD]
            return []

        if fsm == FSMState.SETTLEMENT:
            return [PlayerAction.NEXT_ROUND]

        return []

    def dealer_needs_card(self) -> bool:
        """True if dealer's hole card is revealed and dealer must hit under S17/H17."""
        if self.state.fsm_state != FSMState.DEALER_TURN:
            return False
        if not self.state.dealer.hole_revealed:
            return False
        if not self._any_hand_needs_dealer_draw():
            return False
        return dealer_should_hit(self.state.dealer.score, self.rules)

    def _any_hand_needs_dealer_draw(self) -> bool:
        for seat in self.state.seats:
            for hand in seat.hands:
                if hand.status in {HandStatus.STOOD, HandStatus.DOUBLED}:
                    return True
        return False

    def _all_initial_hands_have_cards(self) -> bool:
        betting_indices = self._betting_seat_indices()
        if not betting_indices:
            return False
        for idx in betting_indices:
            seat = self.state.seats[idx]
            if not seat.hands or len(seat.hands[0].cards) < 2:
                return False
        return len(self.state.dealer.cards) >= 2

    def _dealer_might_have_blackjack(self) -> bool:
        up = self._dealer_up_card()
        if up is None:
            return False
        rank = card_rank(up.card_code)
        return rank in {"A", "10", "J", "Q", "K"}

    # ------------------------------------------------------------------
    # Round lifecycle
    # ------------------------------------------------------------------
    def update_rules(self, new_rules: TableRules) -> None:
        if self.state.fsm_state not in {FSMState.IDLE, FSMState.WAITING_FOR_BETS, FSMState.ROUND_CLEANUP}:
            raise InvalidStateTransitionError(
                f"Cannot update table rules during state {self.state.fsm_state.value}."
            )
        if self.state.fsm_state == FSMState.WAITING_FOR_BETS and (
            self.state.side_bets or any(s.hands for s in self.state.seats)
        ):
            raise InvalidStateTransitionError(
                "Cannot update table rules after bets have been placed in the current round."
            )
        deck_changed = new_rules.deck_count != self.rules.deck_count
        self.rules = new_rules
        self.shoe.penetration_threshold = new_rules.penetration_threshold
        if deck_changed:
            self.shoe.reshuffle(deck_count=new_rules.deck_count)
        active_set = set(new_rules.active_seats)
        for seat in self.state.seats:
            seat.active = seat.seat_id in active_set

    def reshuffle_shoe(self) -> None:
        if self.state.fsm_state not in {FSMState.IDLE, FSMState.WAITING_FOR_BETS, FSMState.ROUND_CLEANUP}:
            raise InvalidStateTransitionError(
                f"Cannot reshuffle shoe during state {self.state.fsm_state.value}."
            )
        self.shoe.reshuffle(
            deck_count=self.rules.deck_count,
            penetration_threshold=self.rules.penetration_threshold,
        )

    def start_round(self, round_number: int | None = None) -> RoundState:
        if self.state.fsm_state not in {FSMState.IDLE, FSMState.ROUND_CLEANUP}:
            raise InvalidStateTransitionError(
                f"Cannot start a new round from state {self.state.fsm_state.value}."
            )
        next_number = round_number if round_number is not None else self.state.round_number + 1
        self.state = self._build_initial_round_state(round_number=next_number)
        self.state.fsm_state = FSMState.WAITING_FOR_BETS
        return self.state

    def place_bet(
        self,
        seat_id: str,
        amount: int,
        *,
        owner_user_id: str | None = None,
        auto_advance: bool = True,
        increment: bool = False,
    ) -> ActionResult:
        if self.state.fsm_state != FSMState.WAITING_FOR_BETS:
            raise InvalidStateTransitionError(
                f"Cannot place bets during state {self.state.fsm_state.value}."
            )
        validate_seat_id(seat_id)
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            raise BetValidationError("Bet amount must be a positive integer.")
        seat = self.state.get_seat(seat_id)
        if increment and seat.active and seat.hands:
            hand = seat.hands[0]
            if not owner_user_id or hand.owner_user_id != owner_user_id:
                raise BetValidationError("Only the wager owner can add chips.")
            amount = min(amount, self.rules.max_bet - hand.bet_amount)
            if amount <= 0:
                raise BetValidationError("Main bet is at the table limit.")
            hand.bet_amount += amount
            return ActionResult(event_type="BET_PLACED", wallet_delta=-amount,
                                wallet_reason="BET", seat_id=seat_id, split_index=0)
        if amount < self.rules.min_bet or amount > self.rules.max_bet:
            raise BetValidationError(
                f"Bet amount {amount} outside table limits [{self.rules.min_bet}, {self.rules.max_bet}]."
            )

        if not seat.active:
            raise BetValidationError(f"Seat {seat_id} is not active on this table.")
        if seat.hands:
            raise BetValidationError(f"Seat {seat_id} already has a bet for this round.")

        seat.hands.append(
            HandState(
                seat_id=seat_id,
                split_index=0,
                owner_user_id=owner_user_id,
                bet_amount=amount,
            )
        )

        # Once all active seats have placed bets, advance to INITIAL_DEAL (when auto_advance is enabled).
        if auto_advance and all(self.state.seats[i].hands for i in self._active_seat_indices()):
            self.state.bets_closed = True
            self.state.fsm_state = FSMState.INITIAL_DEAL

        return ActionResult(
            event_type="BET_PLACED",
            wallet_delta=-amount,
            wallet_reason="BET",
            seat_id=seat_id,
            split_index=0,
        )

    def place_side_bet(
        self,
        seat_id: str,
        bet_type: str,
        amount: int,
        *,
        owner_user_id: str | None = None,
        owner_display_name: str | None = None,
    ) -> ActionResult:
        if self.state.fsm_state != FSMState.WAITING_FOR_BETS:
            raise InvalidStateTransitionError(
                f"Cannot place side bets during state {self.state.fsm_state.value}."
            )
        validate_seat_id(seat_id)
        if bet_type not in VALID_SIDE_BET_TYPES:
            raise BetValidationError(f"Unknown side bet type: {bet_type!r}.")
        if bet_type in {"PLAYER_PAIR", "21_PLUS_3"} and not self.rules.allow_side_bets:
            raise IllegalActionError("Side bets are disabled on this table.")
        if bet_type == "BET_BEHIND" and not self.rules.allow_bet_behind:
            raise IllegalActionError("Bet Behind is disabled on this table.")
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            raise BetValidationError("Side bet amount must be a positive integer.")
        if amount > self.rules.max_bet:
            raise BetValidationError(
                f"Side bet amount {amount} exceeds table max_bet {self.rules.max_bet}."
            )

        seat = self.state.get_seat(seat_id)
        if not seat.active:
            raise BetValidationError(f"Seat {seat_id} is not active on this table.")

        # Stack onto an existing identical side bet for the same user+seat+type if present.
        for existing in self.state.side_bets:
            if (
                existing.seat_id == seat_id
                and existing.bet_type == bet_type
                and existing.owner_user_id == owner_user_id
                and existing.status == "ACTIVE"
            ):
                amount = min(amount, self.rules.max_bet - existing.amount)
                if amount <= 0:
                    raise BetValidationError("Side bet is at the table limit.")
                existing.amount += amount
                return ActionResult(
                    event_type="SIDE_BET_PLACED",
                    wallet_delta=-amount,
                    wallet_reason="BET",
                    seat_id=seat_id,
                    split_index=0,
                )

        self.state.side_bets.append(
            SideBetRecord(
                id=str(uuid.uuid4()),
                seat_id=seat_id,
                bet_type=bet_type,
                amount=amount,
                owner_user_id=owner_user_id,
                owner_display_name=owner_display_name,
            )
        )
        return ActionResult(
            event_type="SIDE_BET_PLACED",
            wallet_delta=-amount,
            wallet_reason="BET",
            seat_id=seat_id,
            split_index=0,
        )

    def close_bets(self) -> ActionResult:
        """Lock betting and advance WAITING_FOR_BETS -> INITIAL_DEAL using only seats with bets."""
        if self.state.fsm_state != FSMState.WAITING_FOR_BETS:
            raise InvalidStateTransitionError(
                f"Cannot close bets during state {self.state.fsm_state.value}."
            )
        betting = [seat for seat in self.state.seats if seat.active and seat.hands]
        if not betting:
            raise BetValidationError("At least one seat must place a bet before dealing.")
        # Skip active seats that did not place a bet for this round.
        for seat in self.state.seats:
            if not seat.hands:
                seat.active = False
        self.state.bets_closed = True
        self.state.fsm_state = FSMState.INITIAL_DEAL
        return ActionResult(event_type="BETS_CLOSED")

    # ------------------------------------------------------------------
    # Card dealing & progression
    # ------------------------------------------------------------------
    def deal_card(
        self,
        zone_id: str,
        card_code: str,
        *,
        is_hidden: bool = False,
        source: str = "MANUAL",
        hand_index: int | None = None,
    ) -> ActionResult:
        validate_zone_id(zone_id)
        fsm = self.state.fsm_state

        if fsm == FSMState.INITIAL_DEAL:
            return self._deal_initial_card(zone_id, card_code, is_hidden=is_hidden, source=source)

        if fsm == FSMState.PLAYER_TURN:
            if zone_id == DEALER_ZONE:
                raise IllegalActionError("Cannot deal to DEALER during PLAYER_TURN.")
            return self._deal_player_turn_card(zone_id, card_code, source=source, hand_index=hand_index)

        if fsm == FSMState.DEALER_TURN:
            if zone_id != DEALER_ZONE:
                raise IllegalActionError("Only DEALER can receive cards during DEALER_TURN.")
            return self._deal_dealer_turn_card(card_code, source=source)

        raise InvalidStateTransitionError(
            f"Cannot deal cards during state {fsm.value}."
        )

    def _deal_initial_card(
        self,
        zone_id: str,
        card_code: str,
        *,
        is_hidden: bool,
        source: str,
    ) -> ActionResult:
        if zone_id == DEALER_ZONE:
            dealer = self.state.dealer
            if len(dealer.cards) >= 2:
                raise IllegalActionError("Dealer already has 2 initial cards.")
            if len(dealer.cards) == 0:
                validate_card_code(card_code, allow_hidden=False)
                if is_hidden:
                    raise InvalidCardError("Dealer up-card cannot be hidden.")
                if not self.shoe.can_deal_card(card_code):
                    raise DuplicateCardError(
                        f"Impossible duplicate card {card_code!r}: 0 copies remaining in {self.shoe.deck_count}-deck shoe."
                    )
                self._save_undo_checkpoint(
                    kind="CARD_ADDED",
                    zone_id=DEALER_ZONE,
                    seat_id=None,
                    split_index=None,
                    position_index=0,
                    card_code=card_code,
                    shoe_decremented=True,
                )
                self.shoe.remove_card(card_code)
                dealer.cards.append(
                    CardInHand(card_code=card_code, position_index=0, is_hidden=False, source=source)
                )
            else:
                # Dealer hole card (2nd card)
                if card_code == HIDDEN_CARD:
                    validate_card_code(card_code, allow_hidden=True)
                    self._save_undo_checkpoint(
                        kind="CARD_ADDED",
                        zone_id=DEALER_ZONE,
                        seat_id=None,
                        split_index=None,
                        position_index=1,
                        card_code=HIDDEN_CARD,
                        shoe_decremented=False,
                    )
                    dealer.cards.append(
                        CardInHand(card_code=HIDDEN_CARD, position_index=1, is_hidden=True, source=source)
                    )
                    dealer.hole_revealed = False
                else:
                    validate_card_code(card_code, allow_hidden=False)
                    if not self.shoe.can_deal_card(card_code):
                        raise DuplicateCardError(
                            f"Impossible duplicate card {card_code!r}: 0 copies remaining in {self.shoe.deck_count}-deck shoe."
                        )
                    self._save_undo_checkpoint(
                        kind="CARD_ADDED",
                        zone_id=DEALER_ZONE,
                        seat_id=None,
                        split_index=None,
                        position_index=1,
                        card_code=card_code,
                        shoe_decremented=True,
                    )
                    self.shoe.remove_card(card_code)
                    dealer.cards.append(
                        CardInHand(
                            card_code=card_code,
                            position_index=1,
                            is_hidden=is_hidden,
                            source=source,
                        )
                    )
                    dealer.hole_revealed = not is_hidden
            self._rescore_dealer()
            result = ActionResult(
                event_type="CARD_DEALT",
                seat_id=None,
                split_index=None,
                card_code=card_code,
            )
        else:
            seat = self.state.get_seat(zone_id)
            if not seat.active or not seat.hands:
                raise IllegalActionError(f"Seat {zone_id} does not have an active bet.")
            hand = seat.hands[0]
            if len(hand.cards) >= 2:
                raise IllegalActionError(f"Seat {zone_id} already has 2 initial cards.")
            validate_card_code(card_code, allow_hidden=False)
            if not self.shoe.can_deal_card(card_code):
                raise DuplicateCardError(
                    f"Impossible duplicate card {card_code!r}: 0 copies remaining in {self.shoe.deck_count}-deck shoe."
                )
            pos = len(hand.cards)
            self._save_undo_checkpoint(
                kind="CARD_ADDED",
                zone_id=zone_id,
                seat_id=zone_id,
                split_index=0,
                position_index=pos,
                card_code=card_code,
                shoe_decremented=True,
            )
            self.shoe.remove_card(card_code)
            hand.cards.append(
                CardInHand(card_code=card_code, position_index=pos, is_hidden=False, source=source)
            )
            self._rescore_hand(hand)
            result = ActionResult(
                event_type="CARD_DEALT",
                seat_id=zone_id,
                split_index=0,
                card_code=card_code,
            )

        if self._all_initial_hands_have_cards():
            self._after_initial_deal()
        return result

    def _after_initial_deal(self) -> None:
        # Identify natural blackjacks for all betting hands.
        betting_indices = self._betting_seat_indices()
        for idx in betting_indices:
            hand = self.state.seats[idx].hands[0]
            self._rescore_hand(hand)
            if hand.score.is_blackjack:
                hand.status = HandStatus.BLACKJACK

        # Preview side-bet evaluations (PLAYER_PAIR & 21_PLUS_3) immediately once initial cards are down.
        self._evaluate_initial_side_bets(settle_status=False)

        self._rescore_dealer()
        up = self._dealer_up_card()

        # Offer insurance first when dealer up-card is Ace.
        if up is not None and is_ace(up.card_code) and self.rules.allow_insurance and betting_indices:
            self.state.fsm_state = FSMState.INSURANCE_OFFER
            first_idx = betting_indices[0]
            self.state.active_seat_index = first_idx
            self.state.active_hand_index = 0
            return

        # If dealer hole card is already revealed and dealer has natural BJ, settle immediately.
        if self.state.dealer.hole_revealed and self.state.dealer.score.is_blackjack:
            self._settle_round()
            return

        self._begin_player_turn_or_dealer_turn()

    def _begin_player_turn_or_dealer_turn(self) -> None:
        for seat_idx in self._betting_seat_indices():
            seat = self.state.seats[seat_idx]
            for hand_idx, hand in enumerate(seat.hands):
                if hand.status == HandStatus.ACTIVE:
                    self.state.fsm_state = FSMState.PLAYER_TURN
                    self.state.active_seat_index = seat_idx
                    self.state.active_hand_index = hand_idx
                    return
        self._enter_dealer_turn()

    def _deal_player_turn_card(
        self,
        zone_id: str,
        card_code: str,
        *,
        source: str,
        hand_index: int | None,
    ) -> ActionResult:
        validate_card_code(card_code, allow_hidden=False)
        current = self._get_current_hand()
        if zone_id != current.seat_id:
            raise IllegalActionError(
                f"Expected card for active seat {current.seat_id}, got {zone_id}."
            )
        target_hand_idx = self.state.active_hand_index if hand_index is None else hand_index
        if target_hand_idx != self.state.active_hand_index:
            raise IllegalActionError(
                f"Expected card for active hand index {self.state.active_hand_index}, got {target_hand_idx}."
            )
        if current.is_split_aces and len(current.cards) >= 2:
            raise IllegalActionError("Split Aces may only receive 1 additional card.")
        if current.status == HandStatus.DOUBLED and not current.awaiting_double_card:
            raise IllegalActionError("Doubled hand has already received its single card.")
        if current.status not in {HandStatus.ACTIVE, HandStatus.DOUBLED}:
            raise IllegalActionError(f"Hand is not accepting cards in status {current.status.value}.")

        pos = len(current.cards)
        if not self.shoe.can_deal_card(card_code):
            raise DuplicateCardError(
                f"Impossible duplicate card {card_code!r}: 0 copies remaining in {self.shoe.deck_count}-deck shoe."
            )
        self._save_undo_checkpoint(
            kind="CARD_ADDED",
            zone_id=zone_id,
            seat_id=current.seat_id,
            split_index=current.split_index,
            position_index=pos,
            card_code=card_code,
            shoe_decremented=True,
        )
        self.shoe.remove_card(card_code)
        current.cards.append(
            CardInHand(card_code=card_code, position_index=pos, is_hidden=False, source=source)
        )
        self._rescore_hand(current)

        self.state.awaiting_hit = False
        if current.awaiting_double_card:
            current.awaiting_double_card = False
            if current.score.is_bust:
                current.status = HandStatus.BUSTED
            else:
                current.status = HandStatus.DOUBLED
            self._advance_to_next_hand()
        elif current.is_split_aces:
            # Split Aces strictly receive 1 card and auto-stand (never blackjack).
            current.status = HandStatus.STOOD
            self._advance_to_next_hand()
        elif current.score.is_bust:
            current.status = HandStatus.BUSTED
            self._advance_to_next_hand()
        elif current.score.best_total == 21:
            current.status = HandStatus.STOOD
            self._advance_to_next_hand()

        return ActionResult(
            event_type="CARD_DEALT",
            seat_id=current.seat_id,
            split_index=current.split_index,
            card_code=card_code,
        )

    def _deal_dealer_turn_card(self, card_code: str, *, source: str) -> ActionResult:
        validate_card_code(card_code, allow_hidden=False)
        dealer = self.state.dealer
        if not dealer.hole_revealed:
            raise IllegalActionError("Dealer hole card must be revealed before drawing more cards.")
        if not self.dealer_needs_card():
            raise IllegalActionError("Dealer does not need another card.")

        pos = len(dealer.cards)
        if not self.shoe.can_deal_card(card_code):
            raise DuplicateCardError(
                f"Impossible duplicate card {card_code!r}: 0 copies remaining in {self.shoe.deck_count}-deck shoe."
            )
        self._save_undo_checkpoint(
            kind="CARD_ADDED",
            zone_id=DEALER_ZONE,
            seat_id=None,
            split_index=None,
            position_index=pos,
            card_code=card_code,
            shoe_decremented=True,
        )
        self.shoe.remove_card(card_code)
        dealer.cards.append(
            CardInHand(card_code=card_code, position_index=pos, is_hidden=False, source=source)
        )
        self._rescore_dealer()

        settled = False
        if not dealer_should_hit(dealer.score, self.rules):
            self._settle_round()
            settled = True

        return ActionResult(
            event_type="CARD_DEALT",
            seat_id=None,
            split_index=None,
            card_code=card_code,
            settled=settled,
        )

    def _advance_to_next_hand(self) -> None:
        ordered_indices = self._betting_seat_indices()
        cur_seat_idx = self.state.active_seat_index
        cur_hand_idx = self.state.active_hand_index

        if cur_seat_idx is None or cur_hand_idx is None:
            self._enter_dealer_turn()
            return

        # Check remaining hands on current seat first.
        seat = self.state.seats[cur_seat_idx]
        for next_h in range(cur_hand_idx + 1, len(seat.hands)):
            if seat.hands[next_h].status == HandStatus.ACTIVE:
                self.state.active_hand_index = next_h
                return

        # Then subsequent betting seats in configured turn_order.
        try:
            pos = ordered_indices.index(cur_seat_idx)
        except ValueError:
            pos = -1
        for s_idx in ordered_indices[pos + 1 :]:
            next_seat = self.state.seats[s_idx]
            for next_h, hand in enumerate(next_seat.hands):
                if hand.status == HandStatus.ACTIVE:
                    self.state.active_seat_index = s_idx
                    self.state.active_hand_index = next_h
                    return

        self._enter_dealer_turn()

    def _enter_dealer_turn(self) -> None:
        self.state.fsm_state = FSMState.DEALER_TURN
        self.state.active_seat_index = None
        self.state.active_hand_index = None
        self._rescore_dealer()

        if self.state.dealer.hole_revealed:
            if not self._any_hand_needs_dealer_draw() or not dealer_should_hit(
                self.state.dealer.score, self.rules
            ):
                self._settle_round()

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def apply_action(
        self,
        action: PlayerAction,
        *,
        card_code: str | None = None,
        insurance_amount: int | None = None,
        source: str = "MANUAL",
    ) -> ActionResult:
        if action == PlayerAction.REVEAL_HOLE_CARD:
            return self._action_reveal_hole_card(card_code=card_code, source=source)

        if action == PlayerAction.NEXT_ROUND:
            return self._action_next_round()

        if action in {PlayerAction.INSURANCE_ACCEPT, PlayerAction.INSURANCE_DECLINE}:
            return self._action_insurance(action, insurance_amount=insurance_amount)

        if self.state.fsm_state != FSMState.PLAYER_TURN:
            raise InvalidStateTransitionError(
                f"Action {action.value} is not valid during state {self.state.fsm_state.value}."
            )

        legal = self.get_legal_actions()
        if action not in legal:
            raise IllegalActionError(
                f"Action {action.value} is not legal right now. Legal actions: {[a.value for a in legal]}."
            )

        if action == PlayerAction.HIT:
            if card_code is None:
                self.state.awaiting_hit = True
                return ActionResult(event_type="HIT_REQUESTED", seat_id=self._get_current_hand().seat_id)
            return self._deal_player_turn_card(
                self._get_current_hand().seat_id,
                card_code,
                source=source,
                hand_index=self.state.active_hand_index,
            )

        if action == PlayerAction.STAND:
            hand = self._get_current_hand()
            hand.status = HandStatus.STOOD
            self._advance_to_next_hand()
            return ActionResult(
                event_type="PLAYER_STAND",
                seat_id=hand.seat_id,
                split_index=hand.split_index,
            )

        if action == PlayerAction.DOUBLE:
            if card_code is not None:
                validate_card_code(card_code, allow_hidden=False)
                if not self.shoe.can_deal_card(card_code):
                    raise DuplicateCardError(
                        f"Impossible duplicate card {card_code!r}: 0 copies remaining in {self.shoe.deck_count}-deck shoe."
                    )
            hand = self._get_current_hand()
            extra_bet = hand.bet_amount
            hand.bet_amount += extra_bet
            hand.is_doubled = True
            hand.awaiting_double_card = True
            hand.status = HandStatus.DOUBLED
            if card_code is not None:
                self._deal_player_turn_card(
                    hand.seat_id,
                    card_code,
                    source=source,
                    hand_index=self.state.active_hand_index,
                )
            return ActionResult(
                event_type="PLAYER_DOUBLE",
                wallet_delta=-extra_bet,
                wallet_reason="BET",
                seat_id=hand.seat_id,
                split_index=hand.split_index,
                card_code=card_code,
            )

        if action == PlayerAction.SPLIT:
            return self._action_split()

        if action == PlayerAction.SURRENDER:
            hand = self._get_current_hand()
            refund = hand.bet_amount // 2
            hand.status = HandStatus.SURRENDERED
            self._advance_to_next_hand()
            return ActionResult(
                event_type="PLAYER_SURRENDER",
                wallet_delta=refund,
                wallet_reason="SURRENDER",
                seat_id=hand.seat_id,
                split_index=hand.split_index,
            )

        raise IllegalActionError(f"Unsupported action: {action!r}.")

    def _action_insurance(
        self,
        action: PlayerAction,
        *,
        insurance_amount: int | None,
    ) -> ActionResult:
        if self.state.fsm_state != FSMState.INSURANCE_OFFER:
            raise InvalidStateTransitionError(
                f"Insurance action is not valid during state {self.state.fsm_state.value}."
            )
        hand = self._get_current_hand()
        if hand.insurance_decided:
            raise IllegalActionError("Insurance has already been decided for this hand.")

        if action == PlayerAction.INSURANCE_ACCEPT:
            max_insurance = hand.bet_amount // 2
            if max_insurance <= 0:
                raise IllegalActionError("Bet amount is too small to place integer-chip insurance.")
            chosen = max_insurance if insurance_amount is None else insurance_amount
            if isinstance(chosen, bool) or not isinstance(chosen, int) or not (1 <= chosen <= max_insurance):
                raise BetValidationError(
                    f"Insurance amount must be an integer between 1 and {max_insurance}."
                )
            hand.insurance_amount = chosen
            hand.insurance_decided = True
            wallet_delta = -chosen
            wallet_reason: str | None = "INSURANCE"
            event_type = "INSURANCE_ACCEPTED"
        else:
            hand.insurance_amount = 0
            hand.insurance_decided = True
            wallet_delta = 0
            wallet_reason = None
            event_type = "INSURANCE_DECLINED"

        # Advance to next undecided betting seat for insurance (in configured turn_order).
        ordered_indices = self._betting_seat_indices()
        cur_seat_idx = self.state.active_seat_index if self.state.active_seat_index is not None else -1
        try:
            pos = ordered_indices.index(cur_seat_idx)
        except ValueError:
            pos = -1
        for s_idx in ordered_indices[pos + 1 :]:
            next_hand = self.state.seats[s_idx].hands[0]
            if not next_hand.insurance_decided:
                self.state.active_seat_index = s_idx
                self.state.active_hand_index = 0
                return ActionResult(
                    event_type=event_type,
                    wallet_delta=wallet_delta,
                    wallet_reason=wallet_reason,
                    seat_id=hand.seat_id,
                    split_index=hand.split_index,
                )

        # All active seats decided insurance.
        # If dealer's hole card is already known in memory (pre-dealt hidden card) and forms BJ, reveal & settle now.
        hole = self.state.dealer.cards[1]
        if hole.card_code != HIDDEN_CARD:
            full_dealer_score = score_hand_cards(self.state.dealer.cards, include_hidden=True)
            if full_dealer_score.is_blackjack:
                hole.is_hidden = False
                self.state.dealer.hole_revealed = True
                self._rescore_dealer()
                self._settle_round()
                return ActionResult(
                    event_type=event_type,
                    wallet_delta=wallet_delta,
                    wallet_reason=wallet_reason,
                    seat_id=hand.seat_id,
                    split_index=hand.split_index,
                    revealed_hole_card=True,
                    settled=True,
                )

        self._begin_player_turn_or_dealer_turn()
        return ActionResult(
            event_type=event_type,
            wallet_delta=wallet_delta,
            wallet_reason=wallet_reason,
            seat_id=hand.seat_id,
            split_index=hand.split_index,
        )

    def _action_split(self) -> ActionResult:
        seat_idx = self.state.active_seat_index
        hand_idx = self.state.active_hand_index
        assert seat_idx is not None and hand_idx is not None
        seat = self.state.seats[seat_idx]
        hand = seat.hands[hand_idx]

        first_card, second_card = hand.cards[0], hand.cards[1]
        splitting_aces = is_ace(first_card.card_code) and is_ace(second_card.card_code)
        extra_bet = hand.bet_amount

        hand.cards = [
            CardInHand(
                card_code=first_card.card_code,
                position_index=0,
                is_hidden=False,
                source=first_card.source,
            )
        ]
        hand.is_split_hand = True
        hand.is_split_aces = splitting_aces
        self._rescore_hand(hand)

        new_hand = HandState(
            seat_id=seat.seat_id,
            split_index=len(seat.hands),
            owner_user_id=hand.owner_user_id,
            bet_amount=extra_bet,
            is_split_hand=True,
            is_split_aces=splitting_aces,
            cards=[
                CardInHand(
                    card_code=second_card.card_code,
                    position_index=0,
                    is_hidden=False,
                    source=second_card.source,
                )
            ],
        )
        self._rescore_hand(new_hand)
        seat.hands.insert(hand_idx + 1, new_hand)
        # Re-index split_index deterministically in play order.
        for idx, h in enumerate(seat.hands):
            h.split_index = idx

        return ActionResult(
            event_type="PLAYER_SPLIT",
            wallet_delta=-extra_bet,
            wallet_reason="BET",
            seat_id=seat.seat_id,
            split_index=hand.split_index,
        )

    def _action_reveal_hole_card(
        self,
        *,
        card_code: str | None,
        source: str,
    ) -> ActionResult:
        dealer = self.state.dealer
        if len(dealer.cards) < 2:
            raise InvalidStateTransitionError("Dealer does not have a hole card to reveal.")
        if dealer.hole_revealed:
            raise IllegalActionError("Dealer hole card is already revealed.")

        hole = dealer.cards[1]
        is_peek_during_player_turn = self.state.fsm_state == FSMState.PLAYER_TURN

        if self.state.fsm_state not in {FSMState.DEALER_TURN, FSMState.PLAYER_TURN}:
            raise InvalidStateTransitionError(
                f"Cannot reveal hole card during state {self.state.fsm_state.value}."
            )

        if hole.card_code == HIDDEN_CARD:
            if card_code is None:
                raise InvalidCardError("Revealing a HIDDEN hole card requires card_code.")
            validate_card_code(card_code, allow_hidden=False)
            if is_peek_during_player_turn:
                if not self._dealer_might_have_blackjack():
                    raise IllegalActionError("Dealer peek is only allowed when up-card is Ace or 10-value.")
                peek_score = score_hand_cards(
                    [dealer.cards[0], CardInHand(card_code=card_code, position_index=1, is_hidden=False)],
                    include_hidden=True,
                )
                if not peek_score.is_blackjack:
                    raise IllegalActionError(
                        "Cannot reveal non-blackjack hole card during PLAYER_TURN; finish player actions first."
                    )
            if not self.shoe.can_deal_card(card_code):
                raise DuplicateCardError(
                    f"Impossible duplicate card {card_code!r}: 0 copies remaining in {self.shoe.deck_count}-deck shoe."
                )
            self._save_undo_checkpoint(
                kind="HOLE_REVEALED",
                zone_id=DEALER_ZONE,
                seat_id=None,
                split_index=None,
                position_index=1,
                card_code=card_code,
                shoe_decremented=True,
                previous_hidden_code=HIDDEN_CARD,
            )
            self.shoe.remove_card(card_code)
            hole.card_code = card_code
            hole.is_hidden = False
            hole.source = source
            revealed_code = card_code
        else:
            if card_code is not None and card_code != hole.card_code:
                raise InvalidCardError(
                    f"Provided card_code {card_code!r} does not match pre-dealt hole card."
                )
            if is_peek_during_player_turn:
                peek_score = score_hand_cards(dealer.cards, include_hidden=True)
                if not (self._dealer_might_have_blackjack() and peek_score.is_blackjack):
                    raise IllegalActionError(
                        "Cannot reveal non-blackjack hole card during PLAYER_TURN; finish player actions first."
                    )
            self._save_undo_checkpoint(
                kind="HOLE_REVEALED",
                zone_id=DEALER_ZONE,
                seat_id=None,
                split_index=None,
                position_index=1,
                card_code=hole.card_code,
                shoe_decremented=False,
                previous_hidden_code=hole.card_code,
            )
            hole.is_hidden = False
            revealed_code = hole.card_code

        dealer.hole_revealed = True
        self._rescore_dealer()

        settled = False
        if (
            dealer.score.is_blackjack
            or not self._any_hand_needs_dealer_draw()
            or not dealer_should_hit(dealer.score, self.rules)
        ):
            self._settle_round()
            settled = True

        return ActionResult(
            event_type="HOLE_CARD_REVEALED",
            card_code=revealed_code,
            revealed_hole_card=True,
            settled=settled,
        )

    def _evaluate_initial_side_bets(self, *, settle_status: bool) -> None:
        up = self._dealer_up_card()
        for sb in self.state.side_bets:
            if sb.bet_type not in {"PLAYER_PAIR", "21_PLUS_3"}:
                continue
            seat = self.state.get_seat(sb.seat_id)
            if not seat.hands and settle_status:
                sb.status, sb.outcome_label, sb.total_return = "PUSH", "No hand (refund)", sb.amount
            if not seat.hands or len(seat.hands[0].cards) < 2:
                continue
            c1 = seat.hands[0].cards[0].card_code
            c2 = seat.hands[0].cards[1].card_code
            if c1 == HIDDEN_CARD or c2 == HIDDEN_CARD:
                continue
            if sb.bet_type == "PLAYER_PAIR":
                res = evaluate_player_pair(c1, c2, sb.amount)
            else:
                if up is None or up.card_code == HIDDEN_CARD:
                    continue
                res = evaluate_21_plus_3(c1, c2, up.card_code, sb.amount)
            sb.outcome_label = res.outcome_label
            sb.multiplier = res.multiplier
            sb.payout_amount = res.profit
            sb.total_return = res.total_return
            if settle_status:
                sb.status = res.status

    def _settle_round(self) -> None:
        self._rescore_dealer()
        for seat in self.state.seats:
            for hand in seat.hands:
                self._rescore_hand(hand)
                result = settle_hand(hand, self.state.dealer.score, self.rules)
                hand.outcome = result.outcome
                hand.payout_amount = result.payout_amount
                hand.total_return = result.total_return
                hand.insurance_payout_amount = result.insurance_payout_amount
                hand.insurance_return = result.insurance_return
                hand.status = HandStatus.SETTLED
        # Settle initial side bets (PLAYER_PAIR, 21_PLUS_3) atomically alongside main hands
        self._evaluate_initial_side_bets(settle_status=True)
        # Settle BET_BEHIND wagers mirroring each target seat's primary hand outcome
        for sb in self.state.side_bets:
            if sb.bet_type != "BET_BEHIND":
                continue
            seat = self.state.get_seat(sb.seat_id)
            primary = seat.hands[0] if seat.hands else None
            if primary is None:
                sb.status = "PUSH"
                sb.outcome_label = "No hand (refund)"
                sb.multiplier = 0
                sb.payout_amount = 0
                sb.total_return = sb.amount
            else:
                res = evaluate_bet_behind(
                    primary.outcome,
                    sb.amount,
                    blackjack_payout=self.rules.blackjack_payout,
                )
                sb.status = res.status
                sb.outcome_label = res.outcome_label
                sb.multiplier = res.multiplier
                sb.payout_amount = res.profit
                sb.total_return = res.total_return
        self.state.fsm_state = FSMState.SETTLEMENT
        self.state.active_seat_index = None
        self.state.active_hand_index = None

    def _action_next_round(self) -> ActionResult:
        if self.state.fsm_state != FSMState.SETTLEMENT:
            raise InvalidStateTransitionError(
                f"NEXT_ROUND is only valid from SETTLEMENT, got {self.state.fsm_state.value}."
            )
        self.state.fsm_state = FSMState.ROUND_CLEANUP
        return ActionResult(event_type="ROUND_CLEANUP")

    # ------------------------------------------------------------------
    # Deterministic undo
    # ------------------------------------------------------------------
    def undo_last_card(self) -> dict[str, Any]:
        """Undo the most recent card deal or hole-card reveal deterministically."""
        if not self.state.undo_stack:
            raise UndoError("No dealt card available to undo in the current round.")

        checkpoint = self.state.undo_stack.pop()
        remaining_stack = self.state.undo_stack

        self.state = RoundState.from_dict(checkpoint["snapshot"])
        self.state.undo_stack = remaining_stack
        self.shoe.remaining_counts = {
            k: int(v) for k, v in checkpoint["shoe_remaining"].items()
        }

        return {
            "kind": checkpoint["kind"],
            "zone_id": checkpoint["zone_id"],
            "seat_id": checkpoint["seat_id"],
            "split_index": checkpoint["split_index"],
            "position_index": checkpoint["position_index"],
            "card_code": checkpoint["card_code"],
            "shoe_decremented": checkpoint["shoe_decremented"],
            "previous_hidden_code": checkpoint["previous_hidden_code"],
        }

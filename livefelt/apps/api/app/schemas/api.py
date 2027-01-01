"""Strict Pydantic v2 schemas for LiveFelt Blackjack REST API."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.engine.cards import (
    EngineError,
    validate_card_code,
    validate_detection_zone_id,
    validate_seat_id,
    validate_zone_id,
)
from app.engine.models import FSMState, HandOutcome, HandStatus, PlayerAction


def _check_canonical_card(value: str) -> str:
    try:
        return validate_card_code(value, allow_hidden=False)
    except EngineError as exc:
        raise ValueError(str(exc)) from exc


def _check_card_or_hidden(value: str) -> str:
    try:
        return validate_card_code(value, allow_hidden=True)
    except EngineError as exc:
        raise ValueError(str(exc)) from exc


def _check_seat_id(value: str) -> str:
    try:
        return validate_seat_id(value)
    except EngineError as exc:
        raise ValueError(str(exc)) from exc


def _check_zone_id(value: str) -> str:
    try:
        return validate_zone_id(value)
    except EngineError as exc:
        raise ValueError(str(exc)) from exc


def _check_detection_zone_id(value: str) -> str:
    try:
        return validate_detection_zone_id(value)
    except EngineError as exc:
        raise ValueError(str(exc)) from exc


CanonicalCardCode = Annotated[str, AfterValidator(_check_canonical_card)]
CardCodeOrHidden = Annotated[str, AfterValidator(_check_card_or_hidden)]
SeatId = Annotated[str, AfterValidator(_check_seat_id)]
ZoneId = Annotated[str, AfterValidator(_check_zone_id)]
DetectionZoneId = Annotated[str, AfterValidator(_check_detection_zone_id)]


# ---------------------------------------------------------------------------
# Rules & Calibration
# ---------------------------------------------------------------------------
class TableRulesSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deck_count: Literal[1, 2, 4, 6, 8] = 6
    dealer_hits_soft_17: bool = False
    blackjack_payout: Literal["3:2", "6:5"] = "3:2"
    allow_das: bool = True
    max_splits: int = Field(default=3, ge=0, le=3)
    allow_late_surrender: bool = True
    allow_insurance: bool = True
    penetration_threshold: float = Field(default=0.75, gt=0.0, le=1.0)
    min_bet: int = Field(default=10, ge=1)
    max_bet: int = Field(default=1000, ge=1)
    active_seats: list[SeatId] = Field(default_factory=lambda: ["PLAYER_1"], min_length=1, max_length=7)
    max_seats: int = Field(default=5, ge=1, le=7)
    allow_multiple_seats: bool = True
    allow_side_bets: bool = False
    allow_bet_behind: bool = False
    turn_order: Literal["LEFT_TO_RIGHT", "RIGHT_TO_LEFT"] = "LEFT_TO_RIGHT"
    betting_timer_seconds: int | None = Field(default=None, ge=5, le=120)
    decision_timer_seconds: int = Field(default=20, ge=5, le=120)
    host_override: bool = False

    @model_validator(mode="after")
    def _validate_consistency(self) -> TableRulesSchema:
        if self.max_bet < self.min_bet:
            raise ValueError("max_bet must be >= min_bet.")
        if len(set(self.active_seats)) != len(self.active_seats):
            raise ValueError("active_seats must not contain duplicates.")
        return self


class TableRulesPatchSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deck_count: Literal[1, 2, 4, 6, 8] | None = None
    dealer_hits_soft_17: bool | None = None
    blackjack_payout: Literal["3:2", "6:5"] | None = None
    allow_das: bool | None = None
    max_splits: int | None = Field(default=None, ge=0, le=3)
    allow_late_surrender: bool | None = None
    allow_insurance: bool | None = None
    penetration_threshold: float | None = Field(default=None, gt=0.0, le=1.0)
    min_bet: int | None = Field(default=None, ge=1)
    max_bet: int | None = Field(default=None, ge=1)
    active_seats: list[SeatId] | None = Field(default=None, min_length=1, max_length=7)
    max_seats: int | None = Field(default=None, ge=1, le=7)
    allow_multiple_seats: bool | None = None
    allow_side_bets: bool | None = None
    allow_bet_behind: bool | None = None
    turn_order: Literal["LEFT_TO_RIGHT", "RIGHT_TO_LEFT"] | None = None
    betting_timer_seconds: int | None = Field(default=None, ge=5, le=120)
    decision_timer_seconds: int | None = Field(default=None, ge=5, le=120)
    host_override: bool | None = None


class ZoneCalibrationSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    zone_id: DetectionZoneId
    polygon_norm: list[list[float]] = Field(min_length=3, max_length=16)
    homography: list[list[float]] | None = None
    rotation_deg: Literal[0, 90, 180, 270] = 0
    mirror_x: bool = False
    mirror_y: bool = False

    @field_validator("polygon_norm")
    @classmethod
    def _validate_polygon(cls, value: list[list[float]]) -> list[list[float]]:
        for pt in value:
            if len(pt) != 2:
                raise ValueError("Each polygon point must be [x, y].")
            x, y = pt
            if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
                raise ValueError("Polygon coordinates must be normalized in [0, 1].")
        return value

    @field_validator("homography")
    @classmethod
    def _validate_homography(cls, value: list[list[float]] | None) -> list[list[float]] | None:
        if value is None:
            return None
        if len(value) != 3 or any(len(row) != 3 for row in value):
            raise ValueError("homography must be a 3x3 matrix.")
        return value


def validate_vision_thresholds(values):
    if values is None:
        return values
    limits = {
        "glareThreshold": (0, 1), "blurThreshold": (0, 1e6),
        "reviewThreshold": (0, 1), "autoAcceptThreshold": (0, 1),
        "review_confidence": (0, 1), "auto_accept_confidence": (0, 1),
        "temporal_frames": (1, 120), "debounceFrames": (1, 120),
        "debounceMs": (1, 60000), "cornerSpan": (0, 2), "nmsIou": (.01, 1),
    }
    for key, (low, high) in limits.items():
        value = values.get(key, low)
        if type(value) not in (int, float) or not low <= value <= high:
            raise ValueError(f"{key} must be a number in [{low}, {high}]")
    return values


class CalibrationUpdateRequest(BaseModel):
    _thresholds = field_validator("thresholds")(validate_vision_thresholds)
    model_config = ConfigDict(extra="forbid")

    zones: list[ZoneCalibrationSchema] = Field(min_length=1, max_length=9)
    thresholds: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _validate_unique_zones(self) -> CalibrationUpdateRequest:
        zone_ids = [z.zone_id for z in self.zones]
        if len(set(zone_ids)) != len(zone_ids):
            raise ValueError("Duplicate zone_id entries are not allowed.")
        return self


class CalibrationResponse(BaseModel):
    table_id: str
    zones: list[ZoneCalibrationSchema]
    thresholds: dict[str, Any]


# ---------------------------------------------------------------------------
# Auth & Users
# ---------------------------------------------------------------------------
class GuestAuthRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(default="Guest Player", min_length=1, max_length=80)


class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(min_length=1, max_length=80)
    email: str = Field(min_length=5, max_length=255)
    password: str = Field(min_length=8, max_length=128)

    @field_validator("email")
    @classmethod
    def _validate_email(cls, value: str) -> str:
        normalized = value.strip().lower()
        if "@" not in normalized or "." not in normalized.split("@", 1)[1]:
            raise ValueError("Invalid email address.")
        return normalized


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=5, max_length=255)
    password: str = Field(min_length=1, max_length=128)

    @field_validator("email")
    @classmethod
    def _normalize_email(cls, value: str) -> str:
        return value.strip().lower()


class UserProfileResponse(BaseModel):
    id: str
    display_name: str
    role: str
    email: str | None
    chip_balance: int
    created_at: datetime


# ---------------------------------------------------------------------------
# Tables & Gameplay
# ---------------------------------------------------------------------------
class CreateTableRequest(BaseModel):
    _thresholds = field_validator("thresholds")(validate_vision_thresholds)
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    rules: TableRulesSchema = Field(
        default_factory=lambda: TableRulesSchema(
            allow_side_bets=True,
            allow_bet_behind=True,
        )
    )
    thresholds: dict[str, Any] = Field(
        default_factory=lambda: {
            "auto_accept_confidence": 0.80,
            "review_confidence": 0.55,
            "temporal_frames": 5,
        }
    )


class JoinTableRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invite_code: str = Field(min_length=3, max_length=16)


class SitSeatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(default=None, min_length=1, max_length=80)
    is_local_guest: bool = False
    invite_code: str | None = Field(default=None, max_length=16)


class LeaveSeatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sit_out_next_round: bool = True


class SideBetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    round_id: str | None = None
    timed: bool = False
    seat_id: SeatId
    bet_type: Literal["PLAYER_PAIR", "21_PLUS_3", "BET_BEHIND"]
    amount: int = Field(gt=0)


class TableSeatInfoView(BaseModel):
    seat_id: str
    occupant_user_id: str | None
    display_name: str
    is_local_guest: bool
    joined_at: datetime
    auto_sit_out: bool
    chip_balance: int | None = None
    is_host: bool = False


class SideBetView(BaseModel):
    id: str
    seat_id: str
    owner_user_id: str | None
    owner_display_name: str | None
    bet_type: Literal["PLAYER_PAIR", "21_PLUS_3", "BET_BEHIND"]
    amount: int
    status: Literal["ACTIVE", "SETTLED", "WON", "LOST", "PUSH"]
    outcome_label: str | None
    multiplier: int | None
    payout_amount: int
    total_return: int


class BetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    round_id: str | None = None
    increment: bool = False
    timed: bool = False
    seat_id: SeatId = "PLAYER_1"
    amount: int = Field(gt=0)


class ReduceBetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    round_id: str | None = None
    seat_id: SeatId
    bet_type: Literal["MAIN", "PLAYER_PAIR", "21_PLUS_3", "BET_BEHIND"]
    amount: int = Field(gt=0, strict=True)


class PlayerActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: PlayerAction
    card_code: CanonicalCardCode | None = None
    insurance_amount: int | None = Field(default=None, gt=0)


class ManualCardRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    zone_id: ZoneId
    card_code: CardCodeOrHidden
    is_hidden: bool = False
    hand_index: int | None = Field(default=None, ge=0, le=3)


class VisionEventReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["APPROVE", "REJECT", "OVERRIDE"]
    replacement_card_code: CardCodeOrHidden | None = None
    replacement_zone_id: ZoneId | None = None
    apply_to_round: bool = True

    @model_validator(mode="after")
    def _validate_override(self) -> VisionEventReviewRequest:
        if self.decision == "OVERRIDE" and self.replacement_card_code is None:
            raise ValueError("OVERRIDE requires replacement_card_code.")
        return self


class CardView(BaseModel):
    card_code: str
    position_index: int
    is_hidden: bool
    source: str


class ScoreView(BaseModel):
    best_total: int
    hard_total: int
    soft_total: int | None
    is_soft: bool
    is_blackjack: bool
    is_bust: bool


class HandView(BaseModel):
    seat_id: str
    split_index: int
    owner_user_id: str | None
    bet_amount: int
    insurance_amount: int
    is_split_hand: bool
    is_split_aces: bool
    is_doubled: bool
    status: HandStatus
    outcome: HandOutcome | None
    payout_amount: int
    total_return: int
    insurance_payout_amount: int
    insurance_return: int
    score: ScoreView
    cards: list[CardView]


class SeatView(BaseModel):
    seat_id: str
    active: bool
    hands: list[HandView]


class DealerView(BaseModel):
    hole_revealed: bool
    needs_card: bool
    score: ScoreView
    cards: list[CardView]


class ShoeView(BaseModel):
    id: str
    deck_count: int
    total_cards: int
    cards_remaining: int
    cards_dealt: int
    penetration: float
    penetration_threshold: float
    needs_reshuffle: bool
    remaining_counts: dict[str, int]


class RoundView(BaseModel):
    id: str
    round_number: int
    fsm_state: FSMState
    dealer_hole_revealed: bool
    active_seat_index: int | None
    active_hand_index: int | None
    active_seat_id: str | None = None
    active_split_index: int | None = None
    bets_closed: bool = False
    awaiting_hit: bool = False
    decision_closes_at: datetime | None = None
    betting_closes_at: datetime | None = None
    deal_lanes: list[list[tuple[float, float]]] = Field(default_factory=list)
    expected_initial_zone: str | None = None
    side_bets: list[SideBetView] = Field(default_factory=list)
    legal_actions: list[PlayerAction]
    dealer: DealerView
    seats: list[SeatView]
    started_at: datetime
    settled_at: datetime | None


class TableSummaryResponse(BaseModel):
    listed: bool = False
    camera_live: bool = False
    occupied: list[str] = Field(default_factory=list)
    my_seats: list[str] = Field(default_factory=list)
    id: str
    name: str
    owner_id: str
    status: str
    invite_code: str | None = None
    max_seats: int = 5
    rules: TableRulesSchema
    thresholds: dict[str, Any]
    created_at: datetime


class TableDetailResponse(BaseModel):
    id: str
    name: str
    owner_id: str
    status: str
    invite_code: str | None = None
    max_seats: int = 5
    rules: TableRulesSchema
    thresholds: dict[str, Any]
    shoe: ShoeView
    current_round: RoundView | None
    table_seats: list[TableSeatInfoView] = Field(default_factory=list)
    owner_chip_balance: int
    viewer_user_id: str | None = None
    viewer_display_name: str | None = None
    viewer_chip_balance: int | None = None
    viewer_is_host: bool = False
    created_at: datetime


class HistoryRoundItem(BaseModel):
    id: str
    round_number: int
    shoe_id: str
    fsm_state: str
    dealer_hole_revealed: bool
    started_at: datetime
    settled_at: datetime | None
    dealer_cards: list[CardView]
    dealer_total: int
    hands: list[dict[str, Any]]
    removed_cards_count: int
    net_delta: int = 0
    ending_balance: int | None = None


class TableHistoryResponse(BaseModel):
    table_id: str
    page: int
    page_size: int
    total: int
    items: list[HistoryRoundItem]
    telemetry: dict[str, Any]


class VisionEventResponse(BaseModel):
    id: str
    table_id: str
    round_id: str | None
    zone_id: str
    card_code: str
    confidence: float
    status: str
    applied_to_round: bool


class UndoResponse(BaseModel):
    undone: dict[str, Any]
    table: TableDetailResponse


class FaucetResetResponse(BaseModel):
    user_id: str
    previous_balance: int
    chip_balance: int


class ModelInfoResponse(BaseModel):
    mode: Literal["SIMULATOR_ONLY", "MODEL_AVAILABLE"]
    model_path: str
    weights_present: bool
    comparison_available: bool = False
    enable_simulator: bool
    model_size_bytes: int | None = None
    message: str


# ---------------------------------------------------------------------------
# Camera Pairing & Mobile Session Schemas (Phase 3)
# ---------------------------------------------------------------------------
class CameraPairingCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deviceLabel: str | None = Field(
        default=None,
        max_length=120,
        validation_alias=AliasChoices("deviceLabel", "device_label"),
    )


class CameraPairingCreateResponse(BaseModel):
    pairingId: str
    pairingCode: str
    pairingUrl: str
    expiresAt: datetime


class CameraPairingSummary(BaseModel):
    pairingId: str
    tableId: str
    pairingCode: str
    status: str
    deviceLabel: str | None
    expiresAt: datetime
    sessionExpiresAt: datetime | None
    lastSeenAt: datetime | None
    createdAt: datetime


class CameraPairingActiveResponse(BaseModel):
    active: CameraPairingSummary | None
    pending: CameraPairingSummary | None
    phoneStatus: dict[str, Any]


class CameraPairingRevokeResponse(BaseModel):
    pairingId: str
    status: str
    wsClosed: bool


class CameraPairingClaimRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    pairingCode: str | None = Field(
        default=None,
        min_length=4,
        max_length=16,
        validation_alias=AliasChoices("pairingCode", "pairing_code", "code"),
    )
    pairingToken: str | None = Field(
        default=None,
        min_length=8,
        max_length=256,
        validation_alias=AliasChoices("pairingToken", "pairing_token", "token"),
    )
    deviceLabel: str | None = Field(
        default=None,
        max_length=120,
        validation_alias=AliasChoices("deviceLabel", "device_label"),
    )

    @model_validator(mode="after")
    def _require_code_or_token(self) -> CameraPairingClaimRequest:
        if not (self.pairingCode and self.pairingCode.strip()) and not (
            self.pairingToken and self.pairingToken.strip()
        ):
            raise ValueError("Provide pairingCode or pairingToken to claim a camera pairing.")
        return self


class CameraPairingClaimResponse(BaseModel):
    cameraSessionToken: str
    tableId: str
    pairingId: str
    tableName: str
    zones: list[ZoneCalibrationSchema]
    thresholds: dict[str, Any]
    wsUrl: str
    expiresAt: datetime
    targetFps: int


class CameraOverlayResponse(BaseModel):
    tableId: str
    zones: list[ZoneCalibrationSchema]
    thresholds: dict[str, Any]
    targetFps: int

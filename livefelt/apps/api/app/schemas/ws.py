"""Strict Pydantic v2 schemas for WebSocket protocol and VisionDetectionEvent intake."""

from __future__ import annotations

import uuid
from typing import Any, Literal

from pydantic import AfterValidator, AliasChoices, BaseModel, ConfigDict, Field, field_validator
from typing import Annotated

from app.engine.cards import EngineError, validate_card_code, validate_zone_id
from app.engine.models import PlayerAction


def _check_card_or_hidden(value: str) -> str:
    try:
        return validate_card_code(value, allow_hidden=True)
    except EngineError as exc:
        raise ValueError(str(exc)) from exc


def _check_card_canonical(value: str) -> str:
    try:
        return validate_card_code(value, allow_hidden=False)
    except EngineError as exc:
        raise ValueError(str(exc)) from exc


def _check_detection_zone(value: str) -> str:
    if value == "DISCARD":
        return value
    try:
        return validate_zone_id(value)
    except EngineError as exc:
        raise ValueError(str(exc)) from exc


DetectionCardCode = Annotated[str, AfterValidator(_check_card_or_hidden)]
CanonicalCardCodeWS = Annotated[str, AfterValidator(_check_card_canonical)]
DetectionZoneId = Annotated[str, AfterValidator(_check_detection_zone)]


class VisionDetectionEvent(BaseModel):
    """Canonical vision card detection event routed through confidence thresholds."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    event_id: str = Field(
        default_factory=lambda: str(uuid.uuid4()),
        validation_alias=AliasChoices("event_id", "eventId"),
    )
    table_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("table_id", "tableId"),
    )
    camera_session_id: str = Field(
        default="simulator",
        min_length=1,
        max_length=64,
        validation_alias=AliasChoices("camera_session_id", "cameraSessionId"),
    )
    frame_seq: int = Field(
        default=0,
        ge=0,
        validation_alias=AliasChoices("frame_seq", "frameSeq"),
    )
    track_id: str = Field(
        default="sim-track",
        min_length=1,
        max_length=64,
        validation_alias=AliasChoices("track_id", "trackId"),
    )
    zone_id: DetectionZoneId = Field(
        validation_alias=AliasChoices("zone_id", "zoneId"),
    )
    card_code: DetectionCardCode = Field(
        validation_alias=AliasChoices("card_code", "cardCode"),
    )
    confidence: float = Field(ge=0.0, le=1.0)
    bbox_norm: list[float] = Field(
        default_factory=lambda: [0.35, 0.35, 0.65, 0.65],
        min_length=4,
        max_length=4,
        validation_alias=AliasChoices("bbox_norm", "bboxNorm"),
    )
    is_hidden: bool = Field(
        default=False,
        validation_alias=AliasChoices("is_hidden", "isHidden"),
    )
    source: str = Field(default="SIMULATOR", min_length=1, max_length=32)
    hand_index: int | None = Field(
        default=None,
        ge=0,
        le=3,
        validation_alias=AliasChoices("hand_index", "handIndex"),
    )

    @field_validator("event_id")
    @classmethod
    def _validate_uuid(cls, value: str) -> str:
        try:
            return str(uuid.UUID(value))
        except ValueError as exc:
            raise ValueError("event_id must be a valid UUID string.") from exc

    @field_validator("bbox_norm")
    @classmethod
    def _validate_bbox(cls, value: list[float]) -> list[float]:
        for coord in value:
            if not (0.0 <= float(coord) <= 1.0):
                raise ValueError("bbox_norm coordinates must be within [0, 1].")
        return [float(c) for c in value]


class PendingVisionEventView(BaseModel):
    crop_url: str | None = None
    id: str
    table_id: str
    round_id: str | None
    zone_id: str
    card_code: str
    confidence: float
    bbox_norm: list[float]
    source: str
    status: str
    reason: str
    message: str
    frame_seq: int
    track_id: str
    created_at: str


class WSServerEnvelope(BaseModel):
    type: Literal[
        "TABLE_SNAPSHOT",
        "STATE_UPDATED",
        "VISION_OVERLAY",
        "CARD_COMMITTED",
        "RECONCILIATION_REQUIRED",
        "PHONE_STATUS",
        "PHONE_FRAME",
        "ERROR",
        "PONG",
    ]
    seq: int
    ts: int
    payload: dict[str, Any]


class WSClientPingPayload(BaseModel):
    model_config = ConfigDict(extra="allow")
    client_ts: int | None = Field(default=None, validation_alias=AliasChoices("client_ts", "clientTs"))


class WSRequestSnapshotPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    last_seq: int | None = Field(default=None, ge=0, validation_alias=AliasChoices("last_seq", "lastSeq"))


class WSPlayerActionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    action: PlayerAction
    card_code: CanonicalCardCodeWS | None = Field(
        default=None, validation_alias=AliasChoices("card_code", "cardCode")
    )
    insurance_amount: int | None = Field(
        default=None, gt=0, validation_alias=AliasChoices("insurance_amount", "insuranceAmount")
    )


class WSClientMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["PING", "REQUEST_SNAPSHOT", "SIMULATE_DETECTION", "PLAYER_ACTION"]
    payload: dict[str, Any] = Field(default_factory=dict)

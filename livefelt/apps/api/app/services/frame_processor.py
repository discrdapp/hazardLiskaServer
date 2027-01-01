"""Server-side JPEG decode, quality diagnostics and detector hook."""

from __future__ import annotations

import logging
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import cv2
import numpy as np

from services.vision.detector import (
    StubSimulatorDetector,
    detect_calibrated,
    load_detector,
)
from services.vision.quality import diagnose
from services.vision.tracker import associate_faces, projected


@dataclass(slots=True)
class FrameProcessResult:
    width: int | None
    height: int | None
    byte_size: int
    format_valid: bool
    inference_ms: float
    glare_zones: list[dict[str, Any]] = field(default_factory=list)
    blur_score: float | None = None
    shifted: bool = False
    warnings: list[str] = field(default_factory=list)
    stats: list[dict] = field(default_factory=list)
    image: Any = field(default=None, repr=False)
    detections: list[dict[str, Any]] = field(default_factory=list)


FrameProcessorFn = Callable[[bytes, dict[str, Any] | None], FrameProcessResult]


def parse_jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    """Parse (width, height) from a JPEG byte buffer using pure stdlib."""
    size = len(data)
    if size < 4 or data[0] != 0xFF or data[1] != 0xD8:
        return None

    idx = 2
    sof_markers = {
        0xC0,
        0xC1,
        0xC2,
        0xC3,
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCD,
        0xCE,
        0xCF,
    }
    while idx < size:
        # Skip fill bytes (0xFF)
        while idx < size and data[idx] == 0xFF:
            idx += 1
        if idx >= size:
            break
        marker = data[idx]
        idx += 1

        # Standalone markers without length field
        if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
            continue
        if marker == 0xDA:  # Start of Scan — headers are finished
            break

        if idx + 2 > size:
            break
        seg_len = struct.unpack(">H", data[idx : idx + 2])[0]
        if seg_len < 2 or idx + seg_len > size:
            break

        if marker in sof_markers and seg_len >= 7:
            # segment layout: length(2), precision(1), height(2), width(2), components(1)
            height, width = struct.unpack(">HH", data[idx + 3 : idx + 7])
            if width > 0 and height > 0:
                return (width, height)
            return None

        idx += seg_len
    return None


detector = StubSimulatorDetector()
logger = logging.getLogger(__name__)


def configure_detector(path):
    global detector
    cv2.setNumThreads(1)
    try:
        detector = load_detector(path)
    except Exception:
        logger.exception("Card model could not start, using manual mode")
        detector = StubSimulatorDetector()


def available():
    return not isinstance(detector, StubSimulatorDetector)


def default_process_frame(jpeg_bytes, calibration=None):
    cal = calibration or {}
    start = time.perf_counter()
    dims = parse_jpeg_dimensions(jpeg_bytes)
    result = FrameProcessResult(*(dims or (None, None)), len(jpeg_bytes), False, 0)
    if not dims or max(dims) > 4096 or dims[0] * dims[1] > 4_194_304:
        return result
    image = cv2.imdecode(
        np.frombuffer(jpeg_bytes, np.uint8),
        cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION,
    )
    if image is None:
        return result
    result.format_valid = True
    result.image = image
    detections = None
    if cal.get("_phone"):
        from app.services.vision_worker import worker
        detections = worker.detect(jpeg_bytes, cal)
    if detections is None:
        detections = detect_calibrated(detector, image, cal)
    result.detections = associate_faces(image, detections)
    zones = cal.get("zones", [])
    focus = {projected(d["bbox_norm"], zones)[0] for d in result.detections} - {
        "OUT_OF_ZONE",
        "DISCARD",
    }
    metrics, thumb = diagnose(
        image, zones, cal.get("thresholds", {}), cal.get("reference"), focus_zones=focus
    )
    cal["reference"] = thumb
    result.glare_zones = metrics["glare"]
    result.blur_score = metrics["blur"]
    result.shifted = metrics["shifted"]
    result.warnings = metrics["warnings"]
    result.stats = metrics["stats"]
    result.inference_ms = round(1000 * (time.perf_counter() - start), 2)
    return result


_active_processor: FrameProcessorFn = default_process_frame


def get_frame_processor() -> FrameProcessorFn:
    return _active_processor


def set_frame_processor(processor: FrameProcessorFn | None) -> None:
    """Install a custom frame processor (Phase 4 pipeline or deterministic tests)."""
    global _active_processor
    _active_processor = processor if processor is not None else default_process_frame


def process_frame(
    jpeg_bytes: bytes,
    calibration: dict[str, Any] | None = None,
) -> FrameProcessResult:
    """Execute the configured frame processor hook."""
    return _active_processor(jpeg_bytes, calibration)

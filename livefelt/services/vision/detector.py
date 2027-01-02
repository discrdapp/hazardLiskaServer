"""Detectors return raw-camera normalized xyxy boxes, independent of calibration."""

import ast
import os
import logging
from pathlib import Path
from typing import Protocol

import cv2
import numpy as np

from .class_map import class_map

log = logging.getLogger(__name__)


class Detector(Protocol):
    def detect(self, frame: np.ndarray) -> list[dict]: ...


class StubSimulatorDetector:
    def detect(self, frame):
        return []


def postprocess(
    output, names, size, threshold=0.25, iou=0.45, padding=(0, 0), content=None
):
    rows = np.asarray(output, dtype=np.float32)[0]
    width, height = content or size
    if rows.ndim != 2:
        raise ValueError(f"Unsupported output0 shape {rows.shape}")
    if rows.shape[1] == 6:
        rows = rows[np.isfinite(rows).all(axis=1) & (rows[:, 4] >= threshold)]
    elif rows.shape[0] == 4 + len(names):
        xywh = rows[:4].T
        scores = rows[4:].T
        indices = scores.argmax(axis=1)
        conf = scores.max(axis=1)
        mask = (conf >= threshold) & np.isfinite(conf) & np.isfinite(xywh).all(axis=1)
        if not mask.any():
            return []
        boxes = xywh[mask]
        conf, indices = conf[mask], indices[mask]
        boxes[:, :2] -= boxes[:, 2:] / 2
        keep = cv2.dnn.NMSBoxesBatched(
            boxes.tolist(), conf.tolist(), indices.tolist(), threshold, iou
        )
        boxes[:, 2:] += boxes[:, :2]
        rows = np.column_stack((boxes, conf, indices))[
            np.asarray(keep, dtype=int).reshape(-1)
        ]
    else:
        raise ValueError(f"Expected raw or end-to-end output0, got {rows.shape}")
    result = []
    for row in rows:
        score, idx = map(float, row[4:])
        if not idx.is_integer() or not 0 <= idx < len(names) or not 0 < score <= 1:
            raise ValueError("Invalid detection score or class")
        box = np.clip(
            (row[:4] - np.tile(padding, 2)) / [width, height, width, height], 0, 1
        )
        if box[2] > box[0] and box[3] > box[1]:
            result.append(
                {
                    "card_code": names[int(idx)],
                    "confidence": score,
                    "bbox_norm": box.tolist(),
                }
            )
    return result


class ONNXServerDetector:
    def __init__(self, path, threshold=0.25, providers=None):
        import onnxruntime as ort

        options = ort.SessionOptions()
        constrained = os.getenv("VISION_LOW_CPU") == "1"
        options.intra_op_num_threads = 1 if constrained else 2
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self.session = ort.InferenceSession(
            str(path), options, providers=providers or ["CPUExecutionProvider"]
        )
        meta = self.session.get_modelmeta().custom_metadata_map
        self.metadata = {}
        for key in ("names", "task", "imgsz", "stride", "batch", "end2end", "args"):
            value = meta.get(key)
            try:
                self.metadata[key] = ast.literal_eval(value)
            except (ValueError, SyntaxError):
                self.metadata[key] = value
        if self.metadata["task"] not in (None, "detect"):
            raise ValueError("Expected a detection model")
        self.names = class_map(self.metadata["names"] or [])
        output = next(
            (o for o in self.session.get_outputs() if o.name == "output0"), None
        )
        if output is None or len(output.shape) != 3:
            raise ValueError("Expected output0 with three dimensions")
        _, rows, columns = output.shape
        if (
            isinstance(rows, int)
            and isinstance(columns, int)
            and columns != 6
            and rows != 4 + len(self.names)
        ):
            raise ValueError(f"Unsupported output0 shape {output.shape}")
        (inp,) = self.session.get_inputs()
        if inp.name != "images" or inp.type not in ("tensor(float)", "tensor(float16)"):
            raise ValueError("Expected float images input")
        n, channels, h, w = inp.shape
        self.batch = n if isinstance(n, int) else 1
        size = self.metadata["imgsz"] or [640, 640]
        if isinstance(size, int):
            size = [size, size]
        self.dynamic = not isinstance(h, int) and not isinstance(w, int)
        self.stride = int(self.metadata["stride"] or 32)
        self.h = h if isinstance(h, int) else size[0]
        self.w = w if isinstance(w, int) else size[1]
        if (
            channels != 3
            or not 1 <= self.batch <= 16
            or not 1 <= min(self.w, self.h) <= max(self.w, self.h) <= 4096
        ):
            raise ValueError("Bad image shape")
        self.dtype = np.float16 if "16" in inp.type else np.float32
        self.threshold = threshold

    def detect(self, frame, *, table_crop=False, focus_size=None):
        h, w = frame.shape[:2]
        target_w, target_h = self.w, self.h
        if focus_size is not None and self.dynamic:
            target_w = target_h = focus_size
        # The 768px dynamic corner model benefits from more samples per index.
        # Keep the shared session immutable across concurrent tables.
        if (
            table_crop
            and self.dynamic
            and self.w == self.h == 768
            and max(w, h) >= 720
            and self.stride == 32
        ):
            target_w = target_h = 960
        scale = min(target_w / w, target_h / h)
        width, height = max(1, round(w * scale)), max(1, round(h * scale))
        if self.dynamic and 1 <= self.stride <= 128:
            # Skip unused letterbox bands when the graph accepts rectangular inputs.
            target_w = width + (target_w - width) % self.stride
            target_h = height + (target_h - height) % self.stride
        x, y = (target_w - width) // 2, (target_h - height) // 2
        canvas = np.full((target_h, target_w, 3), 114, np.uint8)
        canvas[y : y + height, x : x + width] = cv2.resize(frame, (width, height))
        tensor = np.ascontiguousarray(
            canvas[:, :, ::-1].transpose(2, 0, 1), dtype=self.dtype
        )
        tensor /= 255
        batch = np.repeat(tensor[None], self.batch, axis=0)
        (out,) = self.session.run(["output0"], {"images": batch})
        return postprocess(
            out,
            self.names,
            (target_w, target_h),
            self.threshold,
            padding=(x, y),
            content=(width, height),
        )


class YOLO26PyTorchDetector:
    def __init__(self, path, threshold=0.25, imgsz=640, *, nms=None, device=None):
        from ultralytics import YOLO

        self.model = YOLO(str(path))
        self.names = class_map(self.model.names)
        self.threshold = threshold
        self.imgsz = imgsz
        self.rect = False
        self.nms = nms
        self.device = device

    def detect(self, frame):
        result = self.model.predict(
            frame,
            conf=self.threshold,
            imgsz=self.imgsz,
            verbose=False,
            rect=self.rect,
            iou=0.45,
            nms=self.nms,
            device=self.device,
        )[0]
        return [
            {"card_code": self.names[int(c)], "confidence": float(s), "bbox_norm": b}
            for c, s, b in zip(
                result.boxes.cls.tolist(),
                result.boxes.conf.tolist(),
                result.boxes.xyxyn.tolist(),
            )
        ]


def load_detector(path):
    if not path or not Path(path).is_file():
        log.warning(
            "No card model at %s. Simulator/manual mode with quality monitoring.", path
        )
        return StubSimulatorDetector()
    if Path(path).suffix.lower() == ".onnx":
        return ONNXServerDetector(path)
    if Path(path).suffix.lower() == ".pt":
        return YOLO26PyTorchDetector(path)
    raise ValueError("Expected .onnx or trusted .pt weights")


def felt_bounds(frame, bounds):
    """Trim empty dark felt. Include all plausible white faces, even overlapping ones."""
    x,y,r,b = bounds
    h,w = frame.shape[:2]
    gray = cv2.cvtColor(frame[y:b,x:r], cv2.COLOR_BGR2GRAY)
    mask = cv2.threshold(gray, 150, 255, cv2.THRESH_BINARY)[1]
    contours = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]
    boxes = [cv2.boundingRect(c) for c in contours if cv2.contourArea(c) > .002*h*w]
    if not boxes:
        return None
    dx,dy = int(.04*w),int(.04*h)
    return (max(x,x+min(i for i,_,_,_ in boxes)-dx),
            max(y,y+min(j for _,j,_,_ in boxes)-dy),
            min(r,x+max(i+a for i,_,a,_ in boxes)+dx),
            min(b,y+max(j+d for _,j,_,d in boxes)+dy))


def verify_indices(detector, frame, centers):
    """Read fresh phone pixels at previously detected server indices.

    Each tile has a safety margin. Reject ambiguous rows, movement and
    seam crossings so an incomplete result cannot hide a prior card.
    """
    if not 1 <= len(centers) <= 4:
        return None
    h, w = frame.shape[:2]
    tile = 96
    radius = int(tile * max(w, h) / 1920)
    if radius < 12:
        return None
    origins, patches = [], []
    for nx, ny in centers:
        x, y = round(nx*w), round(ny*h)
        if x < radius or y < radius or x+radius > w or y+radius > h:
            return None
        origins.append((x-radius, y-radius))
        patches.append(cv2.resize(frame[y-radius:y+radius, x-radius:x+radius], (tile, tile)))
    width = tile * len(patches)
    rows = detector.detect(np.concatenate(patches, axis=1), focus_size=width)
    found = {}
    for row in rows:
        box = np.array(row["bbox_norm"]).reshape(2, 2) * [width, tile]
        index = int(box[:,0].mean() // tile)
        if not 0 <= index < len(patches):
            return None
        box[:,0] -= index * tile
        if np.max(np.abs(box.mean(axis=0) - tile/2)) > tile * .16:
            continue
        if index in found or box.min() < 3 or box.max() > tile-3 or row["confidence"] < .55:
            return None
        raw = (box * (2*radius/tile) + origins[index]) / [w, h]
        found[index] = {**row, "bbox_norm":raw.ravel().tolist()}
    return [found[i] for i in range(len(patches))] if len(found)==len(patches) else None


def detect_focus(detector, frame, zone, *, retry=False, confirm=None, expected=None):
    # Polygons live in oriented, pre-warp coordinates. Undo display transforms
    # and keep enough margin for both indices on a card near the boundary.
    points = np.array(zone["polygon_norm"], dtype=float)
    for _ in range(zone.get("rotation_deg", 0) // 90):
        points = np.column_stack((points[:, 1], 1 - points[:, 0]))
    for axis, key in enumerate(("mirror_x", "mirror_y")):
        if zone.get(key):
            points[:, axis] = 1 - points[:, axis]
    h, w = frame.shape[:2]
    x, y = np.floor(np.maximum(0, points.min(axis=0) - .035) * [w, h]).astype(int)
    r, b = np.ceil(np.minimum(1, points.max(axis=0) + .035) * [w, h]).astype(int)
    if min(r-x,b-y) < 32 or (r-x)*(b-y) > .75*w*h:
        return None
    if confirm and expected and not retry:
        verified = verify_indices(detector, frame, confirm)
        if verified and [d["card_code"] for d in verified] == expected:
            return verified
        # Ambiguous, missing or moved: fall through to a complete seat read.
        confirm = None
    # Periodically bypass the light mask and increase detail for dim or missed cards.
    tight = None if retry else felt_bounds(frame, (x,y,r,b))
    if tight is not None:
        x,y,r,b = tight
    minimum = 224 if tight else 320
    if confirm and not retry:
        # Only coordinates from the previous server inference can reach here.
        # Keep context on every side of each index. Never magnify a wide crop.
        margin = .07 * max(w,h)
        pts = np.asarray(confirm)*[w,h]
        l,t = np.maximum(0,np.floor(pts.min(axis=0)-margin)).astype(int)
        right,bottom = np.minimum([w,h],np.ceil(pts.max(axis=0)+margin)).astype(int)
        if max(right-l,bottom-t) < .31*max(w,h) and min(right-l,bottom-t)>=48:
            x,y,r,b = l,t,right,bottom
            minimum = 128
    if retry:
        minimum = 384
    edge = max(r-x,b-y)
    minimum = max(minimum, getattr(detector, "seat_min_edge", 0))
    size = min(640, max(minimum, int(np.ceil(640 * edge / max(w,h) / 32)) * 32))
    predictions = detector.detect(frame[y:b,x:r], focus_size=size)
    mapped = []
    for det in predictions:
        box = np.asarray(det["bbox_norm"]).reshape(2, 2)
        raw = (box * [r-x,b-y] + [x,y]) / [w,h]
        mapped.append({**det, "bbox_norm": raw.ravel().tolist()})
    return mapped


def detect_calibrated(detector, frame, calibration):
    """Run one inference on the visible tabletop, returning raw camera coordinates."""
    zones = calibration.get("zones") or []
    if calibration.get("_quality_only") and os.getenv("VISION_LOW_CPU") == "1":
        return []
    focus = calibration.get("_focus")
    if (focus and os.getenv("VISION_LOW_CPU") == "1" and isinstance(detector, ONNXServerDetector)
            and detector.dynamic and detector.w == detector.h == 640 and detector.stride == 32):
        result = detect_focus(detector, frame, focus, retry=calibration.get("_retry", False), confirm=calibration.get("_confirm"), expected=calibration.get("_expected"))
        if result is not None:
            return result
    corners = (calibration.get("thresholds") or {}).get("homographyCorners")
    if not zones or zones[0].get("homography") is None or corners is None:
        return detector.detect(frame)
    try:
        points = np.array(corners, dtype=np.float64)
    except (TypeError, ValueError):
        return detector.detect(frame)
    if (
        points.shape != (4, 2)
        or not np.isfinite(points).all()
        or np.any((points < 0) | (points > 1))
    ):
        return detector.detect(frame)
    # Calibration is drawn after mirrors and clockwise rotation, before warp.
    z = zones[0]
    for _ in range(z.get("rotation_deg", 0) // 90):
        points = np.column_stack((points[:, 1], 1 - points[:, 0]))
    for axis, key in enumerate(("mirror_x", "mirror_y")):
        if z.get(key):
            points[:, axis] = 1 - points[:, axis]
    h, w = frame.shape[:2]
    x, y = np.floor(points.min(axis=0) * [w, h] + 1e-8).astype(int)
    right, bottom = np.floor(points.max(axis=0) * [w, h] + 1e-8).astype(int)
    if (
        right - x < w * 0.15
        or bottom - y < h * 0.15
        or (right - x) * (bottom - y) >= 0.95 * w * h
    ):
        return detector.detect(frame)
    crop = frame[y:bottom, x:right]
    if isinstance(detector, ONNXServerDetector):
        detections = detector.detect(crop, table_crop=True)
    else:
        detections = detector.detect(crop)
    mapped = []
    for det in detections:
        box = np.asarray(det["bbox_norm"]).reshape(2, 2)
        raw = (box * [right - x, bottom - y] + [x, y]) / [w, h]
        mapped.append({**det, "bbox_norm": raw.ravel().tolist()})
    return mapped

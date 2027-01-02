"""Identify a separate, bordered, densely patterned dealer back. Never infer a rank."""

import os
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np

from .tracker import center, projected, iou


def awaiting_back(state):
    dealer = state.get("dealer", {}).get("cards", [])
    active = [s for s in state.get("seats", []) if s.get("active") and s.get("hands")]
    return (
        len(dealer) == 1
        and not dealer[0].get("is_hidden")
        and bool(active)
        and all(len(s["hands"][0]["cards"]) >= 2 for s in active)
    )


def normalize_light(gray):
    white = float(np.percentile(gray[::3, ::3], 98))
    if 30 <= white < 160:
        return cv2.convertScaleAbs(gray, alpha=min(4.0, 205 / white))
    return gray


def features(face):
    """Local contrast and spatial frequencies of the printed mesh."""
    patch = face[22:118, 18:82].astype(np.float32)
    tiles = patch.reshape(6, 16, 4, 16).transpose(0, 2, 1, 3)
    contrast = tiles.std(axis=(2, 3))
    high = patch - cv2.GaussianBlur(patch, (11, 11), 2)
    power = np.abs(np.fft.rfft2(high)) ** 2
    power /= max(1.0, power.sum())
    return np.float32(
        [
            contrast.min(),
            contrast.mean(),
            contrast.std(),
            tiles.mean(axis=(2, 3)).std(),
            power.max(),
            *power.sum(axis=0).tolist(),
            *power.sum(axis=1)[:49].tolist(),
        ]
    )


def support(model, vector):
    minimum, average, spread, _, peak = vector[:5]
    if minimum < 4 or spread > 0.42 * average or peak < 0.012:
        return 0.0
    mean, std, w, b = model
    score = ((vector - mean) / std).clip(-4, 4) @ w + b
    return float(1 / (1 + np.exp(-score)))


private_models = {}


@lru_cache(maxsize=2)
def personal_model(suffix=".back.npz"):
    model_path = os.environ.get("MODEL_PATH")
    if suffix in private_models:
        return private_models[suffix]
    if model_path:
        path = Path(model_path).with_suffix(suffix)
        if path.is_file():
            with np.load(path, allow_pickle=False) as data:
                return tuple(data[k] for k in ("mean", "std", "w", "b"))
    return None


def rectify(gray, rect):
    pts = cv2.boxPoints(rect)
    if np.linalg.norm(pts[0] - pts[1]) > np.linalg.norm(pts[1] - pts[2]):
        pts = np.roll(pts, 1, axis=0)
    matrix = cv2.getPerspectiveTransform(
        pts, np.float32([[0, 0], [99, 0], [99, 139], [0, 139]])
    )
    return cv2.warpPerspective(gray, matrix, (100, 140))


def pattern_coverage(gray, rect):
    face = rectify(gray, rect)
    rim = [
        face[3:7, 15:-15],
        face[-7:-3, 15:-15],
        face[15:-15, 3:7],
        face[15:-15, -7:-3],
    ]
    white = min(float(np.median(edge)) for edge in rim)
    # A border around a blank interior, a shadow or a handful of pips isn't a back.
    interior = face[20:120, 16:84].reshape(5, 20, 4, 17).transpose(0, 2, 1, 3)
    means = interior.mean(axis=(2, 3))
    spread = interior.std(axis=(2, 3))
    if white < 150 or np.ptp(means) > 45:
        return 0.0
    return float(np.mean((means < white - 22) & (spread > 6) & (spread < 52)))


def partial_back(gray, zones, detections, model):
    """Find adjacent patches of printed mesh when the upcard covers the rim."""
    h, w = gray.shape
    size = max(28, round(min(h, w) / 24))
    stride = size // 4
    # Only inspect windows lying almost entirely on a light, textured surface.
    light = cv2.integral(cv2.inRange(gray, 95, 250))
    sums = (
        light[size:, size:]
        - light[:-size, size:]
        - light[size:, :-size]
        + light[:-size, :-size]
    )
    ys, xs = np.where(sums[::stride, ::stride] > 0.94 * 255 * size**2)
    hits = []
    for y, x in zip(ys * stride, xs * stride):
        x, y = int(x), int(y)
        box = [x / w, y / h, (x + size) / w, (y + size) / h]
        if projected(box, zones)[0] != "DEALER" or any(
            iou(box, d["bbox_norm"]) > 0.05 for d in detections
        ):
            continue
        patch = gray[y : y + size, x : x + size]
        if not 7 < patch.std() < 42:
            continue
        # A printed grid has two strong, approximately orthogonal frequencies.
        power = np.abs(np.fft.fftshift(np.fft.fft2(patch - patch.mean()))) ** 2
        power /= power.sum()
        peaks = np.argwhere(power > 0.025) - size // 2
        peaks = [p for p in peaks if size * 0.11 < np.linalg.norm(p) < size * 0.34]
        if not any(
            abs(p @ q) < 0.2 * (p @ p) and 0.65 < (p @ p) / (q @ q) < 1.55
            for p in peaks
            for q in peaks
        ):
            continue
        enlarged = cv2.copyMakeBorder(
            cv2.resize(patch, (64, 96)), 22, 22, 18, 18, cv2.BORDER_REPLICATE
        )
        score = support(model, features(enlarged))
        if score >= 0.95:
            hits.append((x, y, score))
    if len(hits) < 3:
        return None
    x, y, s = zip(*hits)
    if max(x) - min(x) > size * 3 or max(y) - min(y) > size * 3:
        return None
    box = [min(x) / w, min(y) / h, (max(x) + size) / w, (max(y) + size) / h]
    if projected(box, zones)[0] == "DEALER" and not any(
        box[0] <= px <= box[2] and box[1] <= py <= box[3]
        for px, py in (center(d["bbox_norm"]) for d in detections)
    ):
        return dict(card_code="HIDDEN", bbox_norm=box, confidence=float(np.mean(s)))
    return None


def detect_back(frame, zones, detections):
    if frame is None or any(d["card_code"] == "HIDDEN" for d in detections):
        return None
    h, w = frame.shape[:2]
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    gray = normalize_light(gray)
    model = personal_model()
    candidates = []
    # A touching upcard can merge the outer white contours. Look for
    # the inner printed rectangle as well when personal weights exist.
    levels = (165, 195, 135, 185, 215, 230) if model is not None else (165, 195, 135)
    for level in levels:
        mask = cv2.threshold(gray, level, 255, cv2.THRESH_BINARY)[1]
        mode = cv2.RETR_LIST if model is not None else cv2.RETR_EXTERNAL
        for c in cv2.findContours(mask, mode, cv2.CHAIN_APPROX_SIMPLE)[0]:
            x, y, bw, bh = cv2.boundingRect(c)
            if bw * bh < 0.003 * w * h or min(bw, bh) < 35:
                continue
            rect = cv2.minAreaRect(c)
            _, (a, b), _ = rect
            if (
                min(a, b) < 35
                or not 0.003 * w * h < a * b < 0.15 * w * h
                or not 0.58 < min(a, b) / max(a, b) < 0.82
            ):
                continue
            box = [x / w, y / h, (x + bw) / w, (y + bh) / h]
            if projected(box, zones)[0] != "DEALER":
                continue
            if any(
                cv2.pointPolygonTest(cv2.boxPoints(rect), (px * w, py * h), False) >= 0
                for px, py in (center(d["bbox_norm"]) for d in detections)
            ):
                continue
            coverage = 0.0
            if model is not None and cv2.contourArea(cv2.convexHull(c)) >= 0.65 * a * b:
                score = support(model, features(rectify(gray, rect)))
                if score >= 0.95:
                    coverage = score
            if model is None and cv2.contourArea(c) >= 0.88 * a * b:
                coverage = pattern_coverage(gray, rect)
            if coverage >= 0.9:
                if candidates and iou(box, candidates[0]["bbox_norm"]) < 0.4:
                    return None
                if not candidates or candidates[0]["confidence"] < coverage:
                    candidates = [
                        {
                            "card_code": "HIDDEN",
                            "bbox_norm": box,
                            "confidence": coverage,
                        }
                    ]
    if candidates:
        return candidates[0]
    partial = personal_model(".back.partial.npz")
    if partial is not None:
        return partial_back(gray, zones, detections, partial)
    return None

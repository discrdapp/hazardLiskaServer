"""Measure only pixels inside oriented ROIs. Keep a small grayscale reference in RAM."""

import cv2
import numpy as np


def oriented(frame, zones):
    zone = zones[0] if zones else {}
    if zone.get("mirror_x"):
        frame = frame[:, ::-1]
    if zone.get("mirror_y"):
        frame = frame[::-1]
    return np.ascontiguousarray(np.rot90(frame, -zone.get("rotation_deg", 0) // 90))


def diagnose(frame, zones, thresholds, reference=None, *, focus_zones=None):
    image = oriented(frame, zones)
    h, w = image.shape[:2]
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    lap = cv2.Laplacian(gray, cv2.CV_32F)
    white = cv2.inRange(image, (248, 248, 248), (255, 255, 255))
    small = cv2.resize(gray, (80, 48), interpolation=cv2.INTER_AREA)
    shifted = False
    if reference is not None:
        # Compensate moderate global phone auto-exposure changes. Large
        # blackouts and spatially varying background changes remain visible.
        delta = small.astype(np.int16) - reference
        exposure = np.clip(np.median(delta), -60, 60)
        shifted = bool(np.mean(np.abs(delta - exposure) > 45) > 0.45)
    stats, glare, warnings = [], [], []
    focus_scores = []
    for z in zones:
        points = np.rint(np.array(z["polygon_norm"]) * [w - 1, h - 1]).astype(np.int32)
        x, y, bw, bh = cv2.boundingRect(points)
        mask = np.zeros((bh, bw), np.uint8)
        cv2.fillPoly(mask, [points - np.int32([x, y])], 1)
        if not cv2.countNonZero(mask):
            continue
        roi = np.s_[y : y + bh, x : x + bw]
        fraction = cv2.mean(white[roi], mask=mask)[0] / 255.0
        _, std = cv2.meanStdDev(lap[roi], mask=mask)
        sharpness = round(float(std[0, 0]) ** 2, 2)
        name = z["zone_id"]
        stats.append(
            {"zone": name, "glarePct": round(100 * fraction, 2), "sharpness": sharpness}
        )
        if fraction > float(thresholds.get("glareThreshold", 0.08)):
            warnings.append("GLARE IN " + name)
            glare.append(
                {
                    "zone": name,
                    "polygon": z["polygon_norm"],
                    "percent": round(100 * fraction, 2),
                }
            )
        # Empty felt has very little texture even with perfect focus.
        # Keep all per-zone diagnostics but report focus on visible cards.
        if focus_zones and name not in focus_zones:
            continue
        focus_scores.append(sharpness)
        if sharpness < float(thresholds.get("blurThreshold", 80)):
            warnings.append("OUT OF FOCUS: " + name)
    if shifted:
        warnings.append("MOUNT SHIFTED?")
    return {
        "glare": glare,
        "blur": min(focus_scores, default=None),
        "shifted": bool(shifted),
        "warnings": warnings,
        "stats": stats,
    }, small

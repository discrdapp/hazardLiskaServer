"""Temporary hand targets in oriented camera coordinates, never saved as calibration."""

import cv2
import numpy as np


def deal_lanes(zones, state):
    if state.get("fsm_state") != "PLAYER_TURN":
        return []
    seat = state.get("active_seat_id")
    playing = {s["seat_id"]: s["hands"] for s in state["seats"] if s["hands"]}
    hands = playing.get(seat, [])
    source = next((z for z in zones if z["zone_id"] == seat), None)
    if not hands or not source:
        return []
    matrix = np.asarray(source.get("homography") or np.eye(3), dtype=float)
    try:
        inverse = np.linalg.inv(matrix)
    except np.linalg.LinAlgError:
        return []

    def project(points, transform):
        return cv2.perspectiveTransform(np.asarray([points], dtype=float), transform)[0]

    def bounds(z):
        points = project(z["polygon_norm"], matrix)
        return (*points.min(axis=0), *points.max(axis=0))

    x, y, right, bottom = bounds(source)
    width, height = right - x, bottom - y
    if width <= 0 or height <= 0 or min(x, y) < -0.001 or max(right, bottom) > 1.001:
        return []
    # Reserve the same share of free space for the adjacent playing seat even
    # after its turn ends. Its physical cards are still on the table.
    left_limit, right_limit, floor = min(x, 0.025), max(right, 0.975), max(bottom, 0.95)
    for z in zones:
        key = z["zone_id"]
        if key == seat or (key.startswith("PLAYER_") and key not in playing):
            continue
        a, b, c, d = bounds(z)
        if d <= y:
            continue
        if c <= x:
            left_limit = max(left_limit, (x + c) / 2 + min(0.005, (x - c) / 2))
        elif a >= right:
            right_limit = min(
                right_limit, (right + a) / 2 - min(0.005, (a - right) / 2)
            )
        elif b >= bottom:
            floor = min(floor, (bottom + b) / 2)
        else:
            # Irregular overlapping bounds: keep the original polygon.
            return []

    count = len(hands)
    # Keep a split stable as more cards arrive. Grow an unsplit fan on draws.
    longest = max(len(h["cards"]) for h in hands)
    span = min(
        right_limit - left_limit,
        max(width, 0.22) * count if count > 1 else width + 0.075 * max(1, longest - 1),
    )
    start = max(left_limit, min((x + right - span) / 2, right_limit - span))
    columns = min(count, max(1, int((right_limit - left_limit) / 0.16)))
    rows = (count + columns - 1) // columns
    depth = min(floor - y, max(height, 0.27) * rows + 0.04)
    if rows > 1 and depth / rows < 0.18:
        columns, rows = count, 1
    result = []
    for i in range(count):
        row, col = divmod(i, columns)
        step = span / min(columns, count - row * columns)
        l, r = start + col * step, start + (col + 1) * step
        t, b = y + row * depth / rows, y + (row + 1) * depth / rows
        polygon = project([[l, t], [r, t], [r, b], [l, b]], inverse)
        if (
            not np.isfinite(polygon).all()
            or polygon.min() < -0.001
            or polygon.max() > 1.001
        ):
            return []
        result.append(polygon.clip(0, 1).tolist())
    return result


def recognition_zones(zones, state):
    lanes = deal_lanes(zones, state)
    index = state.get("active_hand_index") or 0
    if not 0 <= index < len(lanes):
        return zones
    playing = {s["seat_id"] for s in state["seats"] if s["hands"]}
    return [
        {**z, "polygon_norm": lanes[index]}
        if z["zone_id"] == state["active_seat_id"]
        else z
        for z in zones
        if not z["zone_id"].startswith("PLAYER_") or z["zone_id"] in playing
    ]

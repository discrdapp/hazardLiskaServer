"""One tracker per source and round. Input/output boxes stay in raw camera space."""

import math
import uuid
from collections import Counter, deque
from dataclasses import dataclass, field

import cv2
import numpy as np

from .class_map import normalize_label

ACTIVE = {"INITIAL_DEAL", "PLAYER_TURN", "DEALER_TURN"}


def center(b):
    return ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)


def iou(a, b):
    area = lambda r: max(0, r[2] - r[0]) * max(0, r[3] - r[1])
    inter = area([max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])])
    return inter / max(1e-9, area(a) + area(b) - inter)


def projected(box, zones):
    z = zones[0] if zones else {}
    points = np.array(
        [[box[i], box[j]] for i, j in [(0, 1), (2, 1), (2, 3), (0, 3)]], np.float32
    )
    for axis, key in enumerate(("mirror_x", "mirror_y")):
        if z.get(key):
            points[:, axis] = 1 - points[:, axis]
    for _ in range(z.get("rotation_deg", 0) // 90):
        points = np.column_stack((1 - points[:, 1], points[:, 0]))
    pt = tuple(map(float, points.mean(axis=0)))
    # Calibration polygons were drawn before warp. Test membership in that space.
    matches = [
        z["zone_id"]
        for z in zones
        if cv2.pointPolygonTest(np.array(z["polygon_norm"], np.float32), pt, False) >= 0
    ]
    zone = (
        "DISCARD"
        if "DISCARD" in matches
        else matches[0]
        if len(matches) == 1
        else "OUT_OF_ZONE"
    )
    if z.get("homography") is not None:
        points = cv2.perspectiveTransform(
            points[None], np.asarray(z["homography"], np.float64)
        )[0]
        if np.any((points.mean(axis=0) < 0) | (points.mean(axis=0) > 1)):
            zone = "OUT_OF_ZONE"
    return zone, np.clip(np.r_[points.min(axis=0), points.max(axis=0)], 0, 1).tolist()


def associate_faces(frame, detections):
    """Add frame-local outline IDs for separated white cards on dark felt."""
    if len(detections) < 2 or len({d["card_code"] for d in detections}) == len(
        detections
    ):
        return detections
    h, w = frame.shape[:2]
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    white = np.percentile(gray[::4, ::4], 98)
    mask = cv2.threshold(gray, min(125, max(35, int(white * .65))), 255, cv2.THRESH_BINARY)[1]
    result = [dict(d) for d in detections]
    for i, c in enumerate(
        cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]
    ):
        area = cv2.contourArea(c)
        if not 0.003 * h * w < area < 0.18 * h * w:
            continue
        mid, (a, b), _ = cv2.minAreaRect(c)
        if area < 0.88 * a * b or not 0.55 < min(a, b) / max(a, b) < 0.83:
            continue
        diag = math.hypot(a, b)
        for d in result:
            x, y = center(d["bbox_norm"])
            p = (x * w, y * h)
            if (
                cv2.pointPolygonTest(c, p, False) >= 0
                and 0.24 * diag < math.dist(p, mid) < 0.53 * diag
            ):
                d["outline"] = i
                d["outline_center"] = mid
                d["outline_diag"] = diag
                d["point"] = p
    return result


def collapse(detections, zones, settings, aspect):
    candidates = []
    suppressed = []
    limit = float(settings.get("cornerSpan", 0.25))
    for raw in sorted(detections, key=lambda d: -d["confidence"])[:128]:
        code = normalize_label(raw["card_code"])
        box = raw["bbox_norm"]
        if any(
            c == code and iou(b, box) >= float(settings.get("nmsIou", 0.45))
            for c, b in suppressed
        ):
            continue
        suppressed.append((code, box))
        zone, top = projected(box, zones)
        current = {
            "card_code": code,
            "bbox_norm": box,
            "zone_id": zone,
            "top": top,
            "confidence": float(raw["confidence"]),
            "outline": raw.get("outline"),
            "point": raw.get("point"),
        }
        for old in candidates:
            pair_zones = {old["zone_id"], zone}
            if old["card_code"] != code:
                continue
            same_face = False
            if old.get("outline") is not None and current["outline"] is not None:
                if old["outline"] != current["outline"]:
                    continue
                midpoint = tuple(
                    (a + b) / 2 for a, b in zip(old["point"], current["point"])
                )
                same_face = (
                    math.dist(midpoint, raw["outline_center"])
                    < 0.1 * raw["outline_diag"]
                )
                if not same_face:
                    continue
            if (
                not same_face
                and len(pair_zones) > 1
                and ("OUT_OF_ZONE" not in pair_zones or "DISCARD" in pair_zones)
            ):
                continue
            b = old["bbox_norm"]
            if iou(b, box) >= float(settings.get("nmsIou", 0.45)):
                break
            if old.get("paired"):
                continue
            dx, dy = [abs(x - y) for x, y in zip(center(box), center(b))]
            span = math.hypot(dx * aspect, dy)
            size = max(
                (box[2] - box[0]) * aspect,
                box[3] - box[1],
                (b[2] - b[0]) * aspect,
                b[3] - b[1],
            )
            ratio = dx * aspect / max(1e-8, dy)
            if same_face or (1.6 * size < span <= limit and 0.32 < ratio < 2.8):
                merged = [
                    min(box[0], b[0]),
                    min(box[1], b[1]),
                    max(box[2], b[2]),
                    max(box[3], b[3]),
                ]
                mid_zone, mid_box = projected(merged, zones)
                if same_face:
                    if "DISCARD" in pair_zones:
                        mid_zone = "DISCARD"
                    elif len(pair_zones - {"OUT_OF_ZONE"}) > 1:
                        mid_zone = "OUT_OF_ZONE"
                elif mid_zone not in pair_zones or (
                    len(pair_zones) > 1 and mid_zone == "OUT_OF_ZONE"
                ):
                    continue
                old.update(
                    bbox_norm=merged,
                    top=mid_box,
                    raw_pair=(old["bbox_norm"], box),
                    paired=True,
                    second_score=current["confidence"],
                    zone_id=mid_zone,
                    corners=(old["top"], top),
                )
                break
        else:
            candidates.append(current)
    return candidates


@dataclass
class Track:
    zone: str
    box: list
    start: float
    seen: float
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    votes: deque = field(default_factory=lambda: deque(maxlen=7))
    code: str = ""
    count: int = 0
    state: str = "CANDIDATE"
    review: bool = False
    missed: bool = False
    locked_score: float = 0.0
    corners: tuple = ()
    eligible: bool = False
    dual_count: int = 0
    separate_count: int = 0


class Tracker:
    def __init__(self):
        self.tracks = []

    def step(self, detections, zones, phase, now, allowed, settings=None, aspect=1.0, *, witness=None):
        cfg = settings or {}
        frames = max(1, int(cfg.get("debounceFrames", cfg.get("temporal_frames", 5))))
        seconds = max(0.001, float(cfg.get("debounceMs", 500)) / 1000)
        review = float(cfg.get("reviewThreshold", cfg.get("review_confidence", 0.55)))
        auto = float(
            cfg.get("autoAcceptThreshold", cfg.get("auto_accept_confidence", 0.8))
        )
        available = list(self.tracks)
        output = []
        candidates = collapse(detections, zones, cfg, aspect)
        # Each dealt card may expose two indices. A fresh track alone is
        # insufficient evidence for a duplicate, especially on touching cards.
        for (owner, label), count in cfg.get("_owned_faces", {}).items():
            matches = [d for d in candidates if d["zone_id"] == owner and d["card_code"] == label]
            if len(matches) <= count:
                continue
            supported_faces = [d for d in matches if d["confidence"] >= review]
            outlines = {d["outline"] for d in supported_faces if d["outline"] is not None}
            indices = sum(1 + int(d.get("second_score", 0) >= review and d.get("paired", False))
                          for d in supported_faces)
            if len(outlines) <= count and indices <= 2 * count:
                # Re-evaluate on every frame, so revealing a third index can
                # still trigger a legitimate multi-deck review.
                keep = sorted(matches, key=lambda d: (-d["confidence"], not d.get("paired")))[:count]
                candidates = [d for d in candidates if d not in matches or d in keep]
        dealt = Counter(cfg.get("_dealt_faces", ()))
        visible = Counter(
            d["card_code"]
            for d in candidates
            if d["zone_id"] in allowed and d["confidence"] >= review
        )
        supported = {
            (d["zone_id"], d["card_code"])
            for d in candidates
            if d["confidence"] >= review
        }
        for det in candidates:
            zone, box, code = det["zone_id"], det["top"], det["card_code"]

            # Do not draw a second weak ghost for a label already supported
            # here. Keep independent copies above the normal review threshold.
            if det["confidence"] < review and (zone, code) in supported:
                continue
            anchors = det.get("corners", ())

            def match(t, zone=zone, code=code, box=box, anchors=anchors):
                if t.zone != zone or (
                    t.state in ("COMMITTED", "REVIEW")
                    and ((t.code == "HIDDEN") != (code == "HIDDEN")
                         or (phase == "PLAYER_TURN" and dealt and t.code != code))
                ):
                    return -1
                dist = math.dist(center(box), center(t.box))
                overlap = iou(box, t.box)
                # A hand can cover either index. Match the remaining one to
                # the previous pair without relaxing the global distance gate.
                if code == t.code and (anchors or t.corners):
                    shared = max(
                        iou(a, b)
                        for a in anchors or (box,)
                        for b in t.corners or (t.box,)
                    )
                    if shared >= 0.25:
                        return max(overlap, shared) + 0.2
                if dist > 0.055 and overlap < 0.2:
                    return -1
                return overlap - dist + (0.2 if code == t.code else 0)

            track = max(available, key=match, default=None)
            if track is None or match(track) < -0.06 or track.zone != zone:
                track = Track(zone, box, now, now)
                self.tracks.append(track)
            else:
                available.remove(track)
            age = now - track.seen
            # A slow worker skips frames. Only extend continuity for consecutive
            # observations, never after a frame where the card was absent.
            gap = 1.5 if track.missed else 1.5 + min(10.0, max(0.0, cfg.get("_worker_seconds", 0.0)))
            if (
                track.state in ("COMMITTED", "REVIEW")
                and age > gap
                and phase == "PLAYER_TURN"
            ):
                track.review = True
                track.state = "CANDIDATE"
                track.count = 0
                track.votes.clear()
                track.id = str(uuid.uuid4())
            if (
                anchors
                or code != track.code
                or not any(iou(box, a) >= 0.25 for a in track.corners)
            ):
                track.corners = anchors
            track.box, track.seen = box, now
            score = det["confidence"]
            locked = track.state in ("COMMITTED", "REVIEW")
            eligible = (
                phase in ACTIVE
                and zone in allowed
                and zone not in ("DISCARD", "OUT_OF_ZONE")
            )
            if code == "HIDDEN" and (zone != "DEALER" or phase != "INITIAL_DEAL"):
                eligible = False
            if locked:
                score = track.locked_score
            else:
                # Smooth the preview too, but never carry preview votes into a deal.
                if track.missed or age > gap or eligible != track.eligible:
                    track.count = 0
                    track.votes.clear()
                track.eligible = eligible
                if not eligible or score < review:
                    track.count = 0
                track.votes.append((code, score))
                weights = Counter()
                for label, weight in track.votes:
                    weights[label] += weight
                winner = max(weights, key=weights.get)
                if winner != track.code or code != winner:
                    track.count = 0
                track.code = winner
                if eligible and score >= review and code == winner:
                    if not track.count:
                        track.start = now
                    track.count += 1
                if track.count and det.get("second_score", 0) >= review and anchors:
                    track.dual_count = 1 if track.count == 1 else track.dual_count + 1
                else:
                    track.dual_count = 0
                score = weights[winner] / len(track.votes)
            track.missed = False
            progress = (
                1
                if locked
                else min(
                    1,
                    max(
                        track.count / frames,
                        (now - track.start) / seconds if track.count >= 2 else 0,
                    ),
                )
            )
            # A fresh full seat scan may stand alone only with two server-read
            # indices or a separate tile read, plus temporal evidence from the phone.
            fast = (
                witness is not None and eligible and not locked and not track.review
                and code != "HIDDEN" and code not in dealt and code == track.code
                and track.count == 1 and len(track.votes) == 1 and score >= max(auto, .80)
                and (not det.get("paired") or det["second_score"] >= max(review, .60))
                and visible[code] == 1 and dealt <= visible
                and witness(zone, det.get("raw_pair",(det["bbox_norm"],)), code, max(auto,.80))
            )
            if fast:
                progress = 1
            emit = eligible and not locked and progress >= 1 and score >= review
            # One exposed index can change labels when an existing card moves.
            # Require the old faces alongside it, or two agreeing new indices.
            if not locked and phase == "PLAYER_TURN" and dealt and code not in dealt:
                if track.count <= 1 or not dealt <= visible:
                    track.separate_count = 0
                if dealt <= visible and track.count:
                    track.separate_count += 1
                # On throttled hosts nine frames can take many seconds. Still
                # require three independent reads, all old faces and elapsed time.
                slow = cfg.get("_worker_seconds", 0) >= .45
                separate = 3 if slow and now-track.start >= 1.2 and score >= auto else 9
                if not fast and track.dual_count < 3 and track.separate_count < separate:
                    emit = False
                    progress = min(
                        progress, max(track.dual_count / 3, track.separate_count / separate)
                    )
            # Only the authoritative live camera enables this policy. Let a
            # marginal observation settle before opening a review.
            consensus = False
            if (
                emit
                and score < auto
                and auto <= 0.8
                and code != "HIDDEN"
                and not track.review
                and cfg.get("_live_consensus")
                and frames > 1
            ):
                unanimous = track.count >= 6 and all(
                    c == code and v >= review for c, v in track.votes
                )
                consensus = unanimous and (
                    (track.dual_count >= 4 and score >= 0.65 - 1e-9)
                    or (track.count >= 7 and score >= 0.74)
                )
                if not consensus and track.count < 7:
                    emit = False
                    progress = min(progress, track.count / 7)
            if emit:
                track.state = "STABLE"
                track.locked_score = score
            output.append(
                {
                    "track_id": track.id,
                    "zone_id": zone,
                    "card_code": track.code,
                    "bbox_norm": det["bbox_norm"],
                    "table_box": box,
                    "confidence": min(1.0, score),
                    "progress": progress,
                    "disposition": track.state,
                    "emit": emit,
                    "returned": track.review,
                    "consensus": consensus,
                    "needs_review": track.review or (score < auto and not consensus),
                }
            )
            if emit:
                track.state = "REVIEW" if output[-1]["needs_review"] else "COMMITTED"
        for track in available:
            track.missed = True
            if track.state not in ("COMMITTED", "REVIEW"):
                track.state = "LOST"
                self.tracks.remove(track)
        return output

    def resolve(self, track_id, outcome, corrected=None):
        for track in self.tracks:
            if track.id == track_id:
                if track.state == "CANDIDATE" and track.votes:
                    track.locked_score = sum(
                        w for c, w in track.votes if c == track.code
                    ) / len(track.votes)
                if corrected:
                    track.code = normalize_label(corrected)
                track.state = (
                    "COMMITTED"
                    if outcome in ("AUTO_ACCEPTED", "APPROVED", "OVERRIDDEN")
                    else "REVIEW"
                )

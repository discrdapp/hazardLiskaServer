"""Camera inference, independent of WebRTC. No image bytes in DB or audit messages."""

import threading
import time
from collections import Counter, OrderedDict

import cv2
import numpy as np
from sqlalchemy import select

from app.db.models import AuditLog, BlackjackTable, CameraPairing, Round, Shoe, VisionEvent, utcnow
from app.db.session import get_session_factory
from app.schemas.ws import VisionDetectionEvent
from app.services.camera_hub import get_camera_hub
from app.services.deal_layout import recognition_zones
from app.services.frame_processor import process_frame
from app.services.vision_intake import ingest_vision_detection
from services.vision.card_back import awaiting_back, detect_back
from services.vision.tracker import Tracker, iou

_lock = threading.Lock()
_crops = OrderedDict()
_totals = {}


def get_crop(table_id, event_id, remove=False):
    key = table_id, event_id
    with _lock:
        item = _crops.pop(key, None) if remove else _crops.get(key)
        if item and item[0] > time.monotonic():
            return item[1]
        _crops.pop(key, None)
        return None


def remember_crop(table_id, event, image):
    if image is None:
        return
    h, w = image.shape[:2]
    x, y, r, b = [round(a * n) for a, n in zip(event.bbox_norm, (w, h, w, h))]
    crop = image[max(0, y - 6) : b + 6, max(0, x - 6) : r + 6]
    if not crop.size:
        return
    scale = min(1.0, 192 / max(crop.shape[:2]))
    size = tuple(max(1, round(n * scale)) for n in crop.shape[1::-1])
    ok, buf = cv2.imencode(
        ".jpg", cv2.resize(crop, size), [cv2.IMWRITE_JPEG_QUALITY, 78]
    )
    if ok:
        with _lock:
            now = time.monotonic()
            while _crops and next(iter(_crops.values()))[0] <= now:
                _crops.popitem(last=False)
            _crops[table_id, event.event_id] = (now + 300, buf.tobytes())
            while len(_crops) > 64:
                _crops.popitem(last=False)


def record(table_id, result, network_ms, glare_start):
    with _lock:
        totals = _totals.setdefault(table_id, Counter())
        totals.update(
            frames=1,
            inference=result.inference_ms,
            glare=int(glare_start),
            network=network_ms or 0,
            timed=int(network_ms is not None),
        )
        flush = totals["frames"] >= 120
    if flush:
        flush_metrics(table_id)


def flush_metrics(table_id):
    with _lock:
        data = _totals.pop(table_id, None)
    if data:
        with get_session_factory()() as db:
            db.add(
                AuditLog(
                    table_id=table_id, action="VISION_METRICS", after_json=dict(data)
                )
            )
            db.commit()


def metrics(db, table_id):
    with _lock:
        totals = Counter(_totals.get(table_id, {}))
    pairs = Counter()
    for action, before, after in db.execute(
        select(AuditLog.action, AuditLog.before_json, AuditLog.after_json).where(
            AuditLog.table_id == table_id,
            AuditLog.action.in_(["VISION_METRICS", "VISION_EVENT_OVERRIDDEN"]),
        )
    ):
        if action == "VISION_METRICS":
            totals.update(after)
        elif before and after and before["card_code"] != after["card_code"]:
            pairs[(before["card_code"], after["card_code"])] += 1
    return {
        "avg_latency_ms": round(totals["network"] / totals["timed"], 1)
        if totals["timed"]
        else None,
        "avg_inference_ms": round(totals["inference"] / totals["frames"], 1)
        if totals["frames"]
        else None,
        "glare_events": totals["glare"],
        "frames": totals["frames"],
        "confused_pairs": [
            {"predicted": a, "actual": b, "count": n}
            for (a, b), n in pairs.most_common(5)
        ],
    }


def allowed_zones(phase, state):
    if phase == "INITIAL_DEAL":
        # A completed opening hand must not accumulate votes for a third
        # card while the dealer or another seat is still being dealt.
        return {
            "DEALER",
            *(
                s["seat_id"]
                for s in state.get("seats", [])
                if s["active"] and s["hands"] and len(s["hands"][0]["cards"]) < 2
            ),
        }
    if phase == "PLAYER_TURN":
        # A visible card cannot choose Hit for the player. Split and Double
        # have no pending decision and already require a physical card.
        if state.get("decision_closes_at"):
            return set()
        return {state.get("active_seat_id")}
    return {"DEALER"} if phase == "DEALER_TURN" else set()


def restore_visible_tracks(tracker, tracks, events, state):
    """Reuse each confirmed index pair at most once on the first frame after reconnect."""
    hands = {
        seat["seat_id"]: [
            c["card_code"] for hand in seat["hands"] for c in hand["cards"]
        ]
        for seat in state.get("seats", [])
    }
    hands["DEALER"] = [c["card_code"] for c in state.get("dealer", {}).get("cards", [])]
    for det in tracks:
        zone, code = det["zone_id"], det["card_code"]
        if code not in hands.get(zone, []):
            continue
        for event in events:
            if (
                event.zone_id == zone
                and event.card_code == code
                and iou(event.bbox_norm_json, det["bbox_norm"]) >= 0.55
            ):
                hands[zone].remove(code)
                events.remove(event)
                tracker.resolve(det["track_id"], event.status)
                det.update(
                    emit=False, disposition="COMMITTED", progress=1, needs_review=False
                )
                break


def hand_already_covers(det, tracks, state, decks, review):
    """Match physical observations to dealt slots, including split hands.

    A new track ID alone is not evidence that another copy was dealt.
    Prefer established tracks, then the best supported additional faces.
    """
    zone, code = det["zone_id"], det["card_code"]
    dealer = state.get("dealer", {}).get("cards", [])
    groups = [
        (seat["seat_id"], hand["cards"])
        for seat in state.get("seats", [])
        for hand in seat["hands"]
    ] + [("DEALER", dealer)]
    owners = Counter(
        owner for owner, cards in groups for card in cards if card["card_code"] == code
    )
    if not owners[zone]:
        return False
    if code == "HIDDEN" or sum(owners.values()) >= decks:
        return True
    visible = [
        t
        for t in tracks
        if t["zone_id"] == zone
        and t["card_code"] == code
        and (t["confidence"] >= review or t["disposition"] == "COMMITTED")
    ]
    visible.sort(
        key=lambda t: (
            t["disposition"] != "COMMITTED",
            t["disposition"] != "REVIEW",
            -t["confidence"],
        )
    )
    return det in visible[: owners[zone]] or det not in visible


def next_target(phase, state, allowed):
    if phase == "INITIAL_DEAL":
        for count in (1, 2):
            for seat in state.get("seats", []):
                if (seat.get("active") and seat.get("hands")
                        and len(seat["hands"][0]["cards"]) < count):
                    return seat["seat_id"]
            if len(state.get("dealer", {}).get("cards", [])) < count:
                return "DEALER"
    if len(allowed) == 1:
        return next(iter(allowed))
    return None


class VisionSession:
    def __init__(self):
        self.tracker = Tracker()
        self.reference = None
        self.initial_samples = []
        self.round_id = None
        self.geometry = None
        self.glare = False
        self.had_tracks = False
        self.worker_seconds = 0.0
        self.previous_indices = None
        self.focus_key = None
        self.attempt = 0
        self.focus_streak = 0
        self.detail_passes = 0
        self.last_idle_scan = -float("inf")

    def analyze(self, jpeg, cal, now, phase, allowed, round_id, *, phone=None):
        geometry = cal["zones"]
        if self.geometry != geometry:
            self.tracker = Tracker()
            self.previous_indices = None
            self.geometry = geometry
            self.reference = None
            self.initial_samples = []
        cal = {**cal, "reference": self.reference}
        state = cal.get("state") or {}
        zones = recognition_zones(geometry, state)
        if cal.get("_phone"):
            target = next_target(phase, state, allowed)
            if phase == "PLAYER_TURN" and not allowed:
                # Keep the active hand in view without running a full scan while deciding.
                target = state.get("active_seat_id")
            key = (round_id, phase, target, state.get("active_hand_index"), bool(allowed))
            if key != self.focus_key:
                self.focus_key, self.attempt = key, 0
                self.detail_passes = self.focus_streak = 0
                self.previous_indices = None
            # Give each crop consecutive observations to stabilize, including
            # single-corner reads. Never reuse predictions from an earlier frame.
            # A large recovery scan must not turn into a long burst when
            # the previous card is the only one visible.
            cal["_retry"] = self.attempt % 6 == 5
            cal["_focus"] = next((z for z in zones if z["zone_id"] == target), None)
            # A full preview scan is expensive on shared CPUs. While there is
            # no legal card input, the GPU provides the intermediate previews.
            sample = cal.get("_gpu")
            if not allowed and phase != "PLAYER_TURN" and sample and 0 <= time.monotonic() - sample[0] <= .75:
                if now - self.last_idle_scan < 4:
                    cal["_quality_only"] = True
                else:
                    self.last_idle_scan = now
            if allowed and (not cal["_retry"] or self.focus_streak) and not awaiting_back(state):
                from app.services.gpu_assist import confirmation_points
                cal["_confirm"] = confirmation_points(cal.get("_gpu"),self.previous_indices,zones,target)
                if cal["_confirm"]:
                    from services.vision.tracker import center
                    codes = {center(d["bbox_norm"]): d["card_code"] for d in self.previous_indices}
                    cal["_expected"] = [codes[p] for p in cal["_confirm"]]
                    cal["_retry"] = False
        result = process_frame(jpeg, cal)
        # Only extend rechecks while a server candidate is actively gaining
        # votes. Re-read all pixels on each pass, rescan the seat at least
        # every fourth observation and immediately after a turn change.
        self.detail_passes = self.detail_passes + 1 if cal.get("_confirm") else 0
        self.previous_indices = result.detections
        # The first JPEG after reconnect may contain a hand or an exposure
        # transition. Freeze a median baseline, never learn later mount drift.
        if len(self.initial_samples) < 5 and cal.get("reference") is not None:
            self.initial_samples.append(cal["reference"])
            self.reference = np.median(self.initial_samples, axis=0).astype(np.uint8)
        if self.round_id != round_id:
            self.round_id = round_id
            self.tracker = Tracker()
        if phase == "INITIAL_DEAL" and awaiting_back(cal.get("state") or {}):
            started = time.perf_counter()
            back = detect_back(result.image, geometry, result.detections)
            if back:
                result.detections.append(back)
            result.inference_ms = round(
                result.inference_ms + 1000 * (time.perf_counter() - started), 2
            )
        settings = {**cal["thresholds"], "_live_consensus": bool(cal.get("_phone"))}
        settings["_worker_seconds"] = self.worker_seconds if cal.get("_phone") else 0.0
        if cal.get("_phone") and phase == "PLAYER_TURN":
            settings["_dealt_faces"] = [
                c["card_code"]
                for seat in cal["state"]["seats"]
                if seat["seat_id"] in allowed
                for hand in seat["hands"]
                for c in hand["cards"]
            ]
        if cal.get("_phone"):
            settings["_owned_faces"] = Counter(
                (seat["seat_id"], c["card_code"]) for seat in state.get("seats", [])
                for hand in seat["hands"] for c in hand["cards"]
            )
            settings["_owned_faces"].update(
                ("DEALER", c["card_code"]) for c in state.get("dealer", {}).get("cards", [])
            )
        witness = None
        if (phone and allowed and target in allowed and not cal.get("_confirm")
                and not result.shifted and not any(g.get("zone")==target for g in result.glare_zones)):
            # Lazy decode only for an otherwise eligible pair, never queue a JPEG.
            known = Counter(
                c["card_code"] for seat in state.get("seats",[]) if seat["seat_id"] == target
                for hand in seat["hands"] for c in hand["cards"]
            )
            if target == "DEALER":
                known = Counter(c["card_code"] for c in state.get("dealer",{}).get("cards",[])
                                if c["card_code"] != "HIDDEN")

            def witness(zone, boxes, code, threshold):
                from app.services.gpu_assist import phone_witness
                from services.vision.tracker import projected
                if zone != target or code in known:
                    return False
                seen = {d["card_code"] for d in result.detections
                        if d["confidence"] >= .55 and projected(d["bbox_norm"],zones)[0]==target}
                if seen - set(known) != {code} or (len(boxes)==1 and not set(known) <= seen):
                    return False
                check = phone_witness(*phone, result.image, settings.get("debounceMs",500)/1000)
                return check is not None and check(boxes,code,threshold)

        overlays = self.tracker.step(
            result.detections,
            zones,
            phase,
            now,
            allowed,
            settings,
            (result.width or 1) / (result.height or 1),
            witness=witness,
        )
        if cal.get("_focus"):
            # Keep the working scale while a new candidate accumulates votes.
            # A previously dealt face must not prevent a retry for the next one.
            progressing = any(
                t["zone_id"] == target and t["disposition"] == "CANDIDATE"
                and t["progress"] > 0 for t in overlays
            )
            if self.detail_passes >= 3 or (self.detail_passes and not progressing):
                self.previous_indices = None
            self.focus_streak = self.focus_streak + 1 if progressing else 0
            if not progressing or self.focus_streak >= 9:
                self.attempt += 1
                self.focus_streak = 0
        return result, overlays

    def live(self, pending, conn, cal):
        table_id = conn.table_id
        delay = (
            round(time.time() * 1000) - pending.client_ts if pending.client_ts else None
        )
        network_ms = delay if delay is not None and 0 <= delay < 15000 else None
        while conn.reviewed_tracks:
            self.tracker.resolve(*conn.reviewed_tracks.popleft())
        phase, state = cal["phase"], cal["state"]
        initial = self.geometry is None
        result, tracks = self.analyze(
            pending.jpeg_bytes,
            {**cal, "_phone": True, "_gpu": getattr(conn,"gpu_sample",None)},
            pending.received_at,
            phase,
            allowed_zones(phase, state),
            cal["round_id"],
            phone=(conn, pending),
        )
        if initial and tracks and self.round_id:
            with get_session_factory()() as db:
                accepted = list(
                    db.scalars(
                        select(VisionEvent)
                        .filter_by(
                            table_id=table_id, round_id=self.round_id, source="YOLO"
                        )
                        .where(VisionEvent.status.in_(("APPROVED", "AUTO_ACCEPTED")))
                    )
                )
                restore_visible_tracks(self.tracker, tracks, accepted, state)
        record(
            table_id, result, network_ms, bool(result.glare_zones and not self.glare)
        )
        self.glare = bool(result.glare_zones)
        outbound = []
        for det in tracks:
            if not det["emit"]:
                continue
            if (
                conn.closed_by_revoke
                or get_camera_hub().get_connection(table_id) is not conn
            ):
                break
            with get_session_factory()() as db:
                table = db.scalar(
                    select(BlackjackTable)
                    .where(BlackjackTable.id == table_id)
                    .with_for_update()
                )
                # Revalidate pairing, shoe, turn and pending duplicate together
                # after acquiring the lock. Never commit from cached camera state.
                from app.api.deps import ensure_utc
                shoe_id = (select(Shoe.id).where(Shoe.table_id == table_id)
                           .order_by(Shoe.created_at.desc(), Shoe.id.desc())
                           .limit(1).correlate(None).scalar_subquery())
                pending_copy_query = select(VisionEvent.id).where(
                    VisionEvent.table_id == table_id, VisionEvent.round_id == Round.id,
                    VisionEvent.zone_id == det["zone_id"], VisionEvent.card_code == det["card_code"],
                    VisionEvent.status == "PENDING_REVIEW"
                ).correlate(Round).exists()
                row = db.execute(
                    select(Round, Shoe, CameraPairing, pending_copy_query)
                    .select_from(Round).join(Shoe, Shoe.id == shoe_id)
                    .join(CameraPairing, CameraPairing.table_id == Round.table_id)
                    .where(Round.table_id == table_id, CameraPairing.id == conn.pairing_id,
                           CameraPairing.status == "ACTIVE")
                    .order_by(Round.round_number.desc()).limit(1)
                ).first()
                if not row:
                    break
                current, shoe, pairing, pending_copy = row
                expiry = ensure_utc(pairing.session_expires_at or pairing.expires_at)
                if not expiry or expiry <= utcnow() or conn.closed_by_revoke:
                    break
                if (
                    not current
                    or current.id != self.round_id
                    or current.fsm_state != phase
                    or current.state_json.get("active_hand_index") != state.get("active_hand_index")
                    or det["zone_id"]
                    not in allowed_zones(current.fsm_state, current.state_json or {})
                ):
                    self.tracker.resolve(det["track_id"], "IGNORED")
                    continue
                if det["card_code"] == "HIDDEN" and (
                    current.fsm_state != "INITIAL_DEAL"
                    or len(current.state_json["dealer"]["cards"]) != 1
                ):
                    self.tracker.resolve(det["track_id"], "IGNORED")
                    continue
                thresholds = table.thresholds_json or {}
                review = float(
                    thresholds.get(
                        "reviewThreshold", thresholds.get("review_confidence", 0.55)
                    )
                )
                if hand_already_covers(
                    det,
                    tracks,
                    current.state_json,
                    table.rules_json.get("deck_count", 6),
                    review,
                ):
                    self.tracker.resolve(det["track_id"], "AUTO_ACCEPTED")
                    det.update(
                        emit=False,
                        disposition="COMMITTED",
                        progress=1,
                        needs_review=False,
                    )
                    continue
                if pending_copy:
                    self.tracker.resolve(det["track_id"], "PENDING_REVIEW")
                    det.update(emit=False, disposition="REVIEW", needs_review=True)
                    continue
                event = VisionDetectionEvent(
                    event_id=det["track_id"],
                    track_id=det["track_id"],
                    is_hidden=det["card_code"] == "HIDDEN",
                    source="YOLO",
                    camera_session_id=conn.pairing_id,
                    table_id=table_id,
                    frame_seq=pending.frame_seq,
                    hand_index=state.get("active_hand_index") if phase == "PLAYER_TURN" else None,
                    zone_id=det["zone_id"],
                    card_code=det["card_code"],
                    confidence=det["confidence"],
                    bbox_norm=det["bbox_norm"],
                )
                cards = [
                    c
                    for seat in current.state_json["seats"]
                    for hand in seat["hands"]
                    for c in hand["cards"]
                ]
                cards.extend(current.state_json["dealer"]["cards"])
                reason = None
                if any(c["card_code"] == event.card_code for c in cards):
                    reason = "This card is already on the table. Confirm a second copy."
                elif det["returned"]:
                    reason = "Previously tracked card returned after occlusion."
                # The mount diagnostic compares brightness against the first
                # frames after reconnect. Auto-exposure can trip it for the
                # entire session. Keep it in FRAME_ACK, not as a card veto.
                intake = ingest_vision_detection(
                    db,
                    table=table,
                    event=event,
                    actor_user_id=table.owner_id,
                    force_review=reason,
                    locked_state=(shoe, current),
                    live_consensus=bool(det.get("consensus"))
                    and not any(
                        g.get("zone") == det["zone_id"] for g in result.glare_zones
                    ),
                )
                self.tracker.resolve(event.track_id, intake.outcome)
                if intake.pending_event:
                    remember_crop(table_id, event, result.image)
                outbound.extend(
                    (kind, data)
                    for kind, data in intake.outbound_events
                    if kind != "VISION_OVERLAY"
                )
        if tracks or self.had_tracks:
            outbound.insert(
                0,
                (
                    "VISION_OVERLAY",
                    {
                        "tracks": tracks,
                        "frame_seq": pending.frame_seq,
                        "source": "YOLO",
                    },
                ),
            )
        self.had_tracks = bool(tracks)
        self.worker_seconds = time.monotonic() - pending.received_at
        return result, outbound

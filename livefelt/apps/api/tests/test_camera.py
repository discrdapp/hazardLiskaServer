"""Phase 3 tests: QR pairing lifecycle, least-privilege tokens, WS /ws/camera frame relay, and backpressure."""

from __future__ import annotations

import json
import struct
import threading
import time
import uuid
from collections.abc import Generator
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.websockets import WebSocketDisconnect

from app.core.config import Settings, get_settings
from app.core.security import hash_token_sha256
from app.db.models import CameraPairing, utcnow
from app.db.session import configure_database, get_session_factory
from app.main import create_app
from app.services.camera_hub import LatestFrameSlot, PendingCameraFrame, reset_camera_hub
from app.services.event_bus import reset_event_bus
from app.services.frame_processor import FrameProcessResult, parse_jpeg_dimensions, set_frame_processor


def _make_synthetic_jpeg(width: int = 320, height: int = 240) -> bytes:
    """Create minimal valid JPEG header bytes with a real SOF0 width/height segment."""
    soi = b"\xff\xd8"
    sof0_payload = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x01\x03\x11\x01"
    sof0 = b"\xff\xc0" + struct.pack(">H", len(sof0_payload) + 2) + sof0_payload
    sos = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00\x7f\x00"
    eoi = b"\xff\xd9"
    return soi + sof0 + sos + eoi


def _pack_frame(header: dict, jpeg_bytes: bytes) -> bytes:
    header_bytes = json.dumps(header, separators=(",", ":")).encode("utf-8")
    return struct.pack(">I", len(header_bytes)) + header_bytes + jpeg_bytes


def _recv_until(ws, expected_type: str, max_msgs: int = 16) -> dict:
    for _ in range(max_msgs):
        msg = ws.receive_json()
        if msg.get("type") == expected_type:
            return msg
    raise AssertionError(f"Did not receive {expected_type!r} within {max_msgs} messages.")


@pytest.fixture()
def camera_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[tuple[TestClient, Settings], None, None]:
    db_file = tmp_path / f"cam_{uuid.uuid4().hex[:8]}.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    monkeypatch.setenv("DATABASE_URL", db_url)

    api_root = Path(__file__).resolve().parents[1]
    alembic_cfg = Config(str(api_root / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(api_root / "alembic"))
    alembic_cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(alembic_cfg, "head")

    configure_database(db_url)
    reset_event_bus(redis_url=None)
    reset_camera_hub()
    set_frame_processor(None)

    settings = Settings(
        database_url=db_url,
        session_secret="cam-test-secret-key-for-pytest-only-1234567890",
        cors_origins="https://felt.example.com,http://localhost:3000",
        public_base_url="https://felt.example.com",
        model_path=str(tmp_path / "missing-model.onnx"),
        enable_simulator=True,
        default_faucet_chips=10_000,
        camera_claim_rate_limit_per_min=20,
        camera_preview_relay_interval_ms=50,
    )
    app = create_app(settings)
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        with TestClient(app) as client:
            yield client, settings
    finally:
        set_frame_processor(None)


def _create_host_and_table(client: TestClient, name: str = "Camera Table") -> str:
    auth = client.post("/api/v1/auth/guest", json={"display_name": "Host"})
    assert auth.status_code == 201
    resp = client.post("/api/v1/tables", json={"name": name})
    assert resp.status_code == 201
    return resp.json()["id"]


def test_parse_synthetic_jpeg_dimensions() -> None:
    jpg = _make_synthetic_jpeg(960, 540)
    assert parse_jpeg_dimensions(jpg) == (960, 540)
    assert parse_jpeg_dimensions(b"not-a-jpeg") is None


def test_qr_pairing_lifecycle_hashes_and_least_privilege_403(
    camera_env: tuple[TestClient, Settings],
) -> None:
    client, settings = camera_env
    table_id = _create_host_and_table(client)

    # Initially no active or pending pairing (200 OK, no 404)
    empty = client.get(f"/api/v1/tables/{table_id}/camera-pairings/active")
    assert empty.status_code == 200
    assert empty.json()["active"] is None
    assert empty.json()["pending"] is None

    # Create pairing QR
    created = client.post(f"/api/v1/tables/{table_id}/camera-pairings", json={"deviceLabel": "iPhone 15 Pro"})
    assert created.status_code == 201
    cdata = created.json()
    pairing_id = cdata["pairingId"]
    pairing_code = cdata["pairingCode"]
    pairing_url = cdata["pairingUrl"]
    assert len(pairing_code) == 6
    assert pairing_url.startswith(f"{settings.public_base_url}/camera?")
    parsed = urlparse(pairing_url)
    qs = parse_qs(parsed.query)
    assert qs["code"] == [pairing_code]
    raw_pairing_token = qs["token"][0]

    # DB must store SHA-256 hash ONLY — never plaintext token!
    with get_session_factory()() as db:
        row = db.execute(select(CameraPairing).where(CameraPairing.id == pairing_id)).scalar_one()
        assert row.token_hash == hash_token_sha256(raw_pairing_token)
        assert raw_pairing_token not in row.token_hash
        assert row.session_token_hash is None
        assert row.status == "PENDING"

    # Mismatched code + token fails
    bad_claim = client.post(
        "/api/v1/camera-pairings/claim",
        json={"pairingCode": "ZZZZZZ", "pairingToken": raw_pairing_token},
    )
    assert bad_claim.status_code == 401

    # Valid claim from phone (no cookies!)
    phone_client = TestClient(client.app)
    claim = phone_client.post(
        "/api/v1/camera-pairings/claim",
        json={"pairingCode": pairing_code, "pairingToken": raw_pairing_token, "deviceLabel": "Pixel 9"},
    )
    assert claim.status_code == 200
    claim_data = claim.json()
    cam_token = claim_data["cameraSessionToken"]
    assert claim_data["tableId"] == table_id
    assert claim_data["wsUrl"] == f"wss://felt.example.com/ws/camera/{table_id}"
    assert len(claim_data["zones"]) >= 3  # Default DEALER, DISCARD, PLAYER_1

    # Re-claiming already ACTIVE pairing fails with 409
    reclaim = phone_client.post(
        "/api/v1/camera-pairings/claim",
        json={"pairingCode": pairing_code, "pairingToken": raw_pairing_token},
    )
    assert reclaim.status_code == 409

    # DB stores ONLY SHA-256 hash of cameraSessionToken
    with get_session_factory()() as db:
        row = db.execute(select(CameraPairing).where(CameraPairing.id == pairing_id)).scalar_one()
        assert row.status == "ACTIVE"
        assert row.session_token_hash == hash_token_sha256(cam_token)
        assert cam_token not in (row.session_token_hash or "")

    # Camera token CAN read its own table's overlay
    ov_ok = phone_client.get(
        f"/api/v1/tables/{table_id}/camera-overlay",
        headers={"Authorization": f"Bearer {cam_token}"},
    )
    assert ov_ok.status_code == 200
    assert ov_ok.json()["tableId"] == table_id

    # Camera token CANNOT read another table's overlay -> 403
    other_table_id = client.post("/api/v1/tables", json={"name": "Other Table"}).json()["id"]
    ov_other = phone_client.get(
        f"/api/v1/tables/{other_table_id}/camera-overlay",
        headers={"Authorization": f"Bearer {cam_token}"},
    )
    assert ov_other.status_code == 403

    # STRICT 403 on ALL restricted routes via Bearer, X-Camera-Session-Token, query param, AND cookie!
    restricted_calls = [
        ("POST", f"/api/v1/tables/{table_id}/bet", {"seat_id": "PLAYER_1", "amount": 50}),
        ("POST", f"/api/v1/tables/{table_id}/action", {"action": "STAND"}),
        ("PATCH", f"/api/v1/tables/{table_id}/rules", {"deck_count": 2}),
        ("GET", f"/api/v1/tables/{table_id}/history", None),
        ("GET", "/api/v1/me", None),
        ("POST", f"/api/v1/tables/{table_id}/faucet/reset", None),
        ("POST", "/api/v1/tables", {"name": "Sneaky Table"}),
        ("GET", "/api/v1/tables", None),
        ("PUT", f"/api/v1/tables/{table_id}/calibration", {"zones": []}),
        ("POST", f"/api/v1/tables/{table_id}/camera-pairings", None),
    ]
    for method, url, body in restricted_calls:
        for hdrs in (
            {"Authorization": f"Bearer {cam_token}"},
            {"X-Camera-Session-Token": cam_token},
        ):
            r = phone_client.request(method, url, json=body, headers=hdrs)
            assert r.status_code == 403, f"Expected 403 for {method} {url} with {hdrs}, got {r.status_code}"

    # Also verify even if a valid host cookie IS present alongside X-Camera-Session-Token -> still 403!
    assert (
        client.get("/api/v1/me", headers={"X-Camera-Session-Token": cam_token}).status_code == 403
    )
    assert (
        client.post(
            f"/api/v1/tables/{table_id}/bet",
            json={"seat_id": "PLAYER_1", "amount": 25},
            headers={"Authorization": f"Bearer {cam_token}"},
        ).status_code
        == 403
    )

    # Also verify cookie smuggling of camera token fails with 403
    smuggle = TestClient(client.app)
    smuggle.cookies.set(settings.session_cookie_name, cam_token)
    assert smuggle.get("/api/v1/me").status_code == 403

    # Active endpoint shows active pairing
    active = client.get(f"/api/v1/tables/{table_id}/camera-pairings/active")
    assert active.status_code == 200
    assert active.json()["active"]["pairingId"] == pairing_id

    # Revoke
    rev = client.delete(f"/api/v1/tables/{table_id}/camera-pairings/{pairing_id}")
    assert rev.status_code == 200
    assert rev.json()["status"] == "REVOKED"

    # Overlay read after revoke fails
    ov_revoked = phone_client.get(
        f"/api/v1/tables/{table_id}/camera-overlay",
        headers={"Authorization": f"Bearer {cam_token}"},
    )
    assert ov_revoked.status_code == 401


def test_claim_expired_and_rate_limited(
    camera_env: tuple[TestClient, Settings],
) -> None:
    client, settings = camera_env
    settings.camera_claim_rate_limit_per_min = 3
    table_id = _create_host_and_table(client)
    cdata = client.post(f"/api/v1/tables/{table_id}/camera-pairings").json()

    # Force expiry in DB
    with get_session_factory()() as db:
        row = db.execute(select(CameraPairing).where(CameraPairing.id == cdata["pairingId"])).scalar_one()
        row.expires_at = utcnow() - timedelta(minutes=1)
        db.commit()

    r1 = client.post("/api/v1/camera-pairings/claim", json={"pairingCode": cdata["pairingCode"]})
    assert r1.status_code == 401
    r2 = client.post("/api/v1/camera-pairings/claim", json={"pairingCode": "BAD123"})
    assert r2.status_code == 401
    r3 = client.post("/api/v1/camera-pairings/claim", json={"pairingCode": "BAD124"})
    assert r3.status_code == 401
    r4 = client.post("/api/v1/camera-pairings/claim", json={"pairingCode": "BAD125"})
    assert r4.status_code == 429
    assert "retry-after" in {k.lower() for k in r4.headers.keys()}


def test_ws_camera_streaming_adaptive_fps_calibration_push_and_revoke(
    camera_env: tuple[TestClient, Settings],
) -> None:
    client, _ = camera_env
    table_id = _create_host_and_table(client)

    # No frame yet -> 204
    assert client.get(f"/api/v1/tables/{table_id}/camera-frame/latest").status_code == 204

    # Create and claim pairing
    cdata = client.post(f"/api/v1/tables/{table_id}/camera-pairings").json()
    claim = client.post("/api/v1/camera-pairings/claim", json={"pairingCode": cdata["pairingCode"]}).json()
    cam_token = claim["cameraSessionToken"]
    pairing_id = claim["pairingId"]

    # Bad token rejected
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(f"/ws/camera/{table_id}?sessionToken=bogus"):
            pass
    assert exc.value.code == 4401

    # Disallowed origin rejected
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(
            f"/ws/camera/{table_id}?sessionToken={cam_token}",
            headers={"origin": "https://evil.example.com"},
        ):
            pass
    assert exc.value.code == 1008

    # Wrong table rejected
    other_table_id = client.post("/api/v1/tables", json={"name": "Wrong Table"}).json()["id"]
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(f"/ws/camera/{other_table_id}?sessionToken={cam_token}"):
            pass
    assert exc.value.code == 4403

    jpeg = _make_synthetic_jpeg(640, 360)

    with client.websocket_connect(f"/ws/tables/{table_id}") as desk_ws:
        snap = desk_ws.receive_json()
        assert snap["type"] == "TABLE_SNAPSHOT"
        assert snap["payload"]["phone_status"]["connected"] is False

        with client.websocket_connect(f"/ws/camera/{table_id}?sessionToken={cam_token}") as cam_ws:
            init_cal = _recv_until(cam_ws, "CALIBRATION_UPDATE")
            assert init_cal["tableId"] == table_id
            assert init_cal["targetFps"] == 2
            assert any(z["zone_id"] == "DISCARD" for z in init_cal["zones"])

            # Desktop receives connected PHONE_STATUS
            status_msg = _recv_until(desk_ws, "PHONE_STATUS")
            assert status_msg["payload"]["connected"] is True

            # Send packed frame while IDLE -> targetFps == 2
            cam_ws.send_bytes(
                _pack_frame(
                    {
                        "frameSeq": 1,
                        "width": 640,
                        "height": 360,
                        "orientationDeg": 0,
                        "clientTs": int(time.time() * 1000) - 12,
                    },
                    jpeg,
                )
            )
            ack1 = _recv_until(cam_ws, "FRAME_ACK")
            assert ack1["frameSeq"] == 1
            assert ack1["targetFps"] == 2
            assert ack1["width"] == 640
            assert ack1["height"] == 360
            assert ack1["glareZones"] == []
            assert ack1["blurScore"] is None

            # Desktop receives relayed PHONE_FRAME
            relayed = _recv_until(desk_ws, "PHONE_FRAME")
            assert relayed["payload"]["frameSeq"] == 1
            assert relayed["payload"]["dataUrl"].startswith("data:image/jpeg;base64,")

            # Latest raw JPEG endpoint returns uploaded bytes
            latest = client.get(f"/api/v1/tables/{table_id}/camera-frame/latest")
            assert latest.status_code == 200
            assert latest.headers["content-type"] == "image/jpeg"
            assert latest.content == jpeg
            assert latest.headers["x-frame-seq"] == "1"

            # Start round + place bet -> FSM enters INITIAL_DEAL -> adaptive targetFps == 8!
            assert client.post(f"/api/v1/tables/{table_id}/rounds/start").status_code == 200
            assert (
                client.post(
                    f"/api/v1/tables/{table_id}/bet",
                    json={"seat_id": "PLAYER_1", "amount": 50},
                ).status_code
                == 200
            )
            cam_ws.send_bytes(
                _pack_frame(
                    {"frameSeq": 2, "width": 640, "height": 360, "orientationDeg": 90, "clientTs": int(time.time() * 1000)},
                    jpeg,
                )
            )
            ack2 = _recv_until(cam_ws, "FRAME_ACK")
            assert ack2["frameSeq"] == 2
            assert ack2["targetFps"] == 8

            # Saving calibration (including DISCARD zone) pushes CALIBRATION_UPDATE live to /camera!
            cal_res = client.put(
                f"/api/v1/tables/{table_id}/calibration",
                json={
                    "zones": [
                        {
                            "zone_id": "DEALER",
                            "polygon_norm": [[0.1, 0.1], [0.6, 0.1], [0.6, 0.4], [0.1, 0.4]],
                            "rotation_deg": 90,
                            "mirror_x": True,
                            "mirror_y": False,
                        },
                        {
                            "zone_id": "DISCARD",
                            "polygon_norm": [[0.7, 0.1], [0.9, 0.1], [0.9, 0.4], [0.7, 0.4]],
                            "rotation_deg": 90,
                            "mirror_x": True,
                            "mirror_y": False,
                        },
                        {
                            "zone_id": "PLAYER_1",
                            "polygon_norm": [[0.1, 0.55], [0.9, 0.55], [0.9, 0.9], [0.1, 0.9]],
                            "rotation_deg": 90,
                            "mirror_x": True,
                            "mirror_y": False,
                        },
                    ],
                    "thresholds": {
                        "autoAcceptThreshold": 0.85,
                        "reviewThreshold": 0.60,
                        "debounceFrames": 4,
                        "debounceMs": 300,
                    },
                },
            )
            assert cal_res.status_code == 200
            pushed_cal = _recv_until(cam_ws, "CALIBRATION_UPDATE")
            assert len(pushed_cal["zones"]) == 3
            assert pushed_cal["zones"][0]["rotation_deg"] == 90

            # Revoke pairing -> active WS closes cleanly!
            rev = client.delete(f"/api/v1/tables/{table_id}/camera-pairings/{pairing_id}")
            assert rev.status_code == 200
            assert rev.json()["status"] == "REVOKED"
            assert rev.json()["wsClosed"] is True

            with pytest.raises(WebSocketDisconnect) as closed_exc:
                cam_ws.receive_json()
            assert closed_exc.value.code == 4401

    # Revoked token cannot reconnect
    with pytest.raises(WebSocketDisconnect) as exc2:
        with client.websocket_connect(f"/ws/camera/{table_id}?sessionToken={cam_token}"):
            pass
    assert exc2.value.code == 4401


def test_latest_frame_wins_backpressure_drops_stale_frames(
    camera_env: tuple[TestClient, Settings],
) -> None:
    # Unit-verify LatestFrameSlot semantics directly
    slot = LatestFrameSlot()
    for seq in (1, 2, 3, 4):
        slot.put(
            PendingCameraFrame(
                frame_seq=seq,
                width=320,
                height=240,
                orientation_deg=0,
                client_ts=None,
                received_at=float(seq),
                jpeg_bytes=b"\xff\xd8\xff\xd9",
            )
        )
    assert slot.dropped_count == 3
    assert slot._pending is not None and slot._pending.frame_seq == 4

    # Integration verify through WS /ws/camera with a slow pluggable processor
    client, _ = camera_env
    table_id = _create_host_and_table(client)
    cdata = client.post(f"/api/v1/tables/{table_id}/camera-pairings").json()
    cam_token = client.post("/api/v1/camera-pairings/claim", json={"pairingCode": cdata["pairingCode"]}).json()[
        "cameraSessionToken"
    ]

    started_first = threading.Event()
    release_first = threading.Event()
    call_count = 0

    def slow_processor(jpeg_bytes: bytes, _cal: dict | None) -> FrameProcessResult:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            started_first.set()
            release_first.wait(timeout=2.0)
        return FrameProcessResult(
            width=320,
            height=240,
            byte_size=len(jpeg_bytes),
            format_valid=True,
            inference_ms=5.0,
            glare_zones=[],
            blur_score=None,
            detections=[],
        )

    set_frame_processor(slow_processor)
    jpeg = _make_synthetic_jpeg(320, 240)

    with client.websocket_connect(f"/ws/camera/{table_id}?sessionToken={cam_token}") as cam_ws:
        _recv_until(cam_ws, "CALIBRATION_UPDATE")
        cam_ws.send_bytes(_pack_frame({"frameSeq": 1}, jpeg))
        assert started_first.wait(timeout=2.0), "Worker never entered processor for frame 1"

        # Queue 3 frames while frame 1 is still processing -> only frame 4 survives!
        cam_ws.send_bytes(_pack_frame({"frameSeq": 2}, jpeg))
        cam_ws.send_bytes(_pack_frame({"frameSeq": 3}, jpeg))
        cam_ws.send_bytes(_pack_frame({"frameSeq": 4}, jpeg))
        time.sleep(0.05)
        release_first.set()

        ack1 = _recv_until(cam_ws, "FRAME_ACK")
        assert ack1["frameSeq"] == 1
        ack_latest = _recv_until(cam_ws, "FRAME_ACK")
        assert ack_latest["frameSeq"] == 4
        assert ack_latest["droppedFrames"] >= 2


def test_preview_is_independent_of_inference(camera_env: tuple[TestClient, Settings]) -> None:
    client, _ = camera_env
    table_id = _create_host_and_table(client)
    code = client.post(f"/api/v1/tables/{table_id}/camera-pairings").json()["pairingCode"]
    claim = client.post("/api/v1/camera-pairings/claim", json={"pairingCode": code}).json()
    token = claim["cameraSessionToken"]
    jpeg = _make_synthetic_jpeg(640, 360)
    with client.websocket_connect(f"/ws/camera/{table_id}?sessionToken={token}") as phone:
        _recv_until(phone, "CALIBRATION_UPDATE")
        with client.websocket_connect(f"/ws/preview/{table_id}") as viewer:
            phone.send_bytes(_pack_frame({"frameSeq": 1, "livePreview": True}, jpeg))
            assert viewer.receive_bytes() == jpeg
            ack = _recv_until(phone, "FRAME_ACK")
            assert ack["previewFps"] == 30
            assert ack["targetFps"] == 2
            for seq in range(2, 6):
                phone.send_bytes(_pack_frame({"frameSeq": seq, "livePreview": True}, jpeg))
                assert viewer.receive_bytes() == jpeg
            latest = client.get(f"/api/v1/tables/{table_id}/camera-frame/latest")
            assert latest.headers["x-frame-seq"] == "1"
    client.cookies.clear()
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(f"/ws/preview/{table_id}?sessionToken={token}"):
            pass
    assert exc.value.code == 4401


def test_rtc_signaling_is_scoped_to_viewer_and_room(camera_env: tuple[TestClient, Settings]) -> None:
    client, _ = camera_env
    table = _create_host_and_table(client)
    code = client.post(f"/api/v1/tables/{table}/camera-pairings").json()["pairingCode"]
    claim = client.post("/api/v1/camera-pairings/claim", json={"pairingCode": code}).json()
    token = claim["cameraSessionToken"]
    other = client.post("/api/v1/tables", json={"name": "Other room"}).json()["id"]
    jpeg = _make_synthetic_jpeg(640, 360)
    with client.websocket_connect(f"/ws/camera/{table}?sessionToken={token}") as phone:
        _recv_until(phone, "CALIBRATION_UPDATE")
        with client.websocket_connect(f"/ws/preview/{table}") as one, \
                client.websocket_connect(f"/ws/preview/{table}") as two, \
                client.websocket_connect(f"/ws/preview/{other}") as unrelated:
            unrelated.send_json({"type": "RTC_JOIN"})
            one.send_json({"type": "RTC_JOIN", "viewer": "fake"})
            first = _recv_until(phone, "RTC_JOIN")["viewer"]
            two.send_json({"type": "RTC_JOIN"})
            second = _recv_until(phone, "RTC_JOIN")["viewer"]
            assert first != second and first != "fake"
            for viewer in (first, second):
                phone.send_json({"type": "RTC_OFFER", "viewer": viewer, "sdp": viewer})
            assert one.receive_json() == {"type": "RTC_OFFER", "sdp": first}
            assert two.receive_json() == {"type": "RTC_OFFER", "sdp": second}
            for ws, expected in ((one, first), (two, second)):
                ws.send_json({"type": "RTC_LIVE"})
                ws.send_json({"type": "RTC_ANSWER", "viewer": first, "sdp": "answer"})
                assert _recv_until(phone, "RTC_ANSWER") == {
                    "type": "RTC_ANSWER", "viewer": expected, "sdp": "answer"
                }
            phone.send_bytes(_pack_frame({"frameSeq": 1}, jpeg))
            ack = _recv_until(phone, "FRAME_ACK")
            assert ack["previewFps"] == 0 and ack["targetFps"] == 2
        assert _recv_until(phone, "RTC_LEAVE")["viewer"] in (first, second)


def test_slow_phone_does_not_block_second_viewer_or_controls(camera_env):
    import cv2
    import numpy as np

    client, _ = camera_env
    table = _create_host_and_table(client)
    code = client.post(f"/api/v1/tables/{table}/camera-pairings").json()["pairingCode"]
    token = client.post("/api/v1/camera-pairings/claim", json={"pairingCode": code}).json()["cameraSessionToken"]
    url = f"/ws/preview/{table}?mode=adaptive"
    image = np.full((720, 960, 3), 100, np.uint8)
    jpeg = cv2.imencode(".jpg", image)[1].tobytes()
    with (
        client.websocket_connect(f"/ws/camera/{table}?sessionToken={token}") as phone,
        client.websocket_connect(f"/ws/tables/{table}?frames=metadata") as controls,
        client.websocket_connect(url) as slow,
        client.websocket_connect(url) as fast,
    ):
        _recv_until(phone, "CALIBRATION_UPDATE")
        _recv_until(controls, "TABLE_SNAPSHOT")
        for i in range(3):
            phone.send_bytes(_pack_frame({"frameSeq": i + 1}, jpeg))
            ack = _recv_until(phone, "FRAME_ACK")
            assert ack["previewFps"] == 0 and ack["targetFps"] == 2
            preview = fast.receive_bytes()
            fast.send_json({"type": "PREVIEW_ACK"})
            assert cv2.imdecode(np.frombuffer(preview, np.uint8), 1).shape == (480, 640, 3)
            if i < 2:
                # This viewer never acknowledges delivery.
                assert slow.receive_bytes() == preview
            time.sleep(.14)
        assert not _recv_until(controls, "PHONE_FRAME")["payload"]["dataUrl"]
        controls.send_json({"type": "PING", "payload": {"clientTs": 123456}})
        assert _recv_until(controls, "PONG")["type"] == "PONG"
        assert client.get(f"/api/v1/tables/{table}/camera-frame/latest").content == jpeg


def test_exposure_change_warns_without_blocking_a_valid_deal(camera_env, monkeypatch):
    import cv2
    import numpy as np
    from app.services import frame_processor
    from app.services.camera_hub import clone_default_zones

    client, _ = camera_env
    table = _create_host_and_table(client)
    root = f"/api/v1/tables/{table}"
    calibration = {"zones": clone_default_zones(), "thresholds": {"debounceFrames": 2}}
    assert client.put(root + "/calibration", json=calibration).is_success
    assert client.post(root + "/rounds/start").is_success
    assert client.post(root + "/bet", json={"seat_id": "PLAYER_1", "amount": 100}).is_success
    code = client.post(root + "/camera-pairings").json()["pairingCode"]
    token = client.post("/api/v1/camera-pairings/claim", json={"pairingCode": code}).json()["cameraSessionToken"]
    detected = []

    class Fake:
        def detect(self, frame):
            return detected.copy()

    monkeypatch.setattr(frame_processor, "detector", Fake())
    dark, bright = [
        cv2.imencode(".jpg", np.full((240, 320, 3), level, np.uint8))[1].tobytes()
        for level in (20, 170)
    ]
    with client.websocket_connect(f"/ws/camera/{table}?sessionToken={token}") as phone:
        _recv_until(phone, "CALIBRATION_UPDATE")
        for seq in range(5):
            phone.send_bytes(_pack_frame({"frameSeq": seq + 1}, dark))
            _recv_until(phone, "FRAME_ACK")
        for i, (card, x, y) in enumerate([
            ("AD", .2, .6), ("7S", .2, .2), ("3S", .5, .6), ("HIDDEN", .5, .2)
        ]):
            detected.append(dict(card_code=card, confidence=.94, bbox_norm=[x, y, x+.1, y+.14]))
            for j in range(2):
                phone.send_bytes(_pack_frame({"frameSeq": 6 + 2*i + j}, bright))
                assert _recv_until(phone, "FRAME_ACK")["mountShiftWarning"]
            assert client.get(root + "/pending-events").json() == []
        assert client.get(root).json()["current_round"]["fsm_state"] == "PLAYER_TURN"
        # A genuine duplicate still prompts, and reconnecting must retain why.
        assert client.post(root + "/action", json={"action": "HIT"}).is_success
        detected.append(dict(card_code="7S", confidence=.96, bbox_norm=[.32,.62,.40,.73]))
        for seq in range(14, 25):
            phone.send_bytes(_pack_frame({"frameSeq": seq}, bright))
            _recv_until(phone, "FRAME_ACK")
        pending = client.get(root + "/pending-events").json()
        assert len(pending) == 1
        assert pending[0]["reason"] == "CHECK_TRACK"
        assert "second copy" in pending[0]["message"]


def test_real_jpeg_live_pipeline_settlement_and_crop(camera_env, monkeypatch):
    import cv2
    import numpy as np
    from app.services import frame_processor
    from app.db.models import BankrollLedger
    from app.db.session import get_session_factory
    from app.services.camera_hub import clone_default_zones
    client, _ = camera_env
    table = _create_host_and_table(client)
    root = f"/api/v1/tables/{table}"
    cal = {"zones":clone_default_zones(),"thresholds":{"debounceFrames":1}}
    assert client.put(root+"/calibration",json=cal).status_code==200
    assert client.post(root+"/rounds/start").status_code==200
    assert client.post(root+"/bet",json={"seat_id":"PLAYER_1","amount":100}).status_code==200
    code = client.post(root+"/camera-pairings").json()["pairingCode"]
    token = client.post("/api/v1/camera-pairings/claim",json={"pairingCode":code}).json()["cameraSessionToken"]
    jpeg = cv2.imencode(".jpg",np.full((240,320,3),110,np.uint8))[1].tobytes()
    detected = []
    class Fake:
        def detect(self,frame):
            return detected.copy()
    monkeypatch.setattr(frame_processor,"detector",Fake())
    with client.websocket_connect(f"/ws/tables/{table}") as desk, client.websocket_connect(
            f"/ws/camera/{table}?sessionToken={token}") as phone:
        _recv_until(desk,"TABLE_SNAPSHOT")
        _recv_until(phone,"CALIBRATION_UPDATE")
        for i,(card,x,y) in enumerate([("10C",.2,.6),("9S",.2,.2),("9D",.5,.6),
                                        ("HIDDEN",.5,.2),("8D",.5,.2)]):
            if i==4:
                assert client.post(root+"/action",json={"action":"STAND"}).status_code==200
                _recv_until(desk,"STATE_UPDATED")
                detected.pop()
            detected.append(dict(card_code=card,confidence=.65 if i==0 else .96,
                                 bbox_norm=[x,y,x+.1,y+.14]))
            phone.send_bytes(_pack_frame({"frameSeq":i+1},jpeg))
            ack = _recv_until(phone,"FRAME_ACK")
            assert ack["blurScore"]==0 and ack["zoneQuality"]
            tracks = _recv_until(desk,"VISION_OVERLAY")["payload"]["tracks"]
            assert tracks
            if i == 1:
                assert any(t["card_code"]=="10C" and t["disposition"]=="COMMITTED" for t in tracks)
            if not i:
                pending = _recv_until(desk,"RECONCILIATION_REQUIRED")["payload"]["event"]
                assert client.get(pending["crop_url"]).content.startswith(b"\xff\xd8")
                assert client.patch(root+"/vision-events/"+pending["id"],
                    json={"decision":"APPROVE","apply_to_round":True}).status_code==200
                assert client.get(pending["crop_url"]).status_code==404
            else:
                assert _recv_until(desk,"CARD_COMMITTED")["payload"]["card_code"]==card
            updated = _recv_until(desk,"STATE_UPDATED")["payload"]["table"]
        assert updated["owner_chip_balance"]==10100 and updated["current_round"]["fsm_state"]=="SETTLEMENT"
        with get_session_factory()() as db:
            ledger = db.query(BankrollLedger).filter(BankrollLedger.round_id.isnot(None)).all()
            assert sorted(r.delta_amount for r in ledger)==[-100,200]
        history = client.get(root+"/history").json()["telemetry"]
        assert history["total_detections"]==5 and history["frames"]==5
    with client.websocket_connect(f"/ws/vision-test/{table}") as upload:
        upload.send_bytes(jpeg)
        assert upload.receive_json()["valid"]
        assert client.get(root+"/history").json()["telemetry"]["total_detections"]==5


def test_calibration_threshold_validation_and_media_access(camera_env):
    from app.services.camera_hub import clone_default_zones
    client, _ = camera_env
    table = _create_host_and_table(client)
    root = f"/api/v1/tables/{table}"
    for key, value in [("debounceFrames",0),("glareThreshold",1.01),("blurThreshold","bad")]:
        req = {"zones": clone_default_zones(), "thresholds": {key:value}}
        assert client.put(root+"/calibration",json=req).status_code==422
    with client.websocket_connect(f"/ws/vision-test/{table}") as upload:
        upload.send_bytes(b"not an image")
        assert not upload.receive_json()["valid"]
    client.cookies.clear()
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(f"/ws/vision-test/{table}"):
            pass
    assert exc.value.code == 4403


def test_compare_models_isolated_from_live_intake(camera_env, monkeypatch, tmp_path):
    import cv2
    import numpy as np

    from app.services import frame_processor, media_comparison

    client, settings = camera_env
    table = _create_host_and_table(client)
    root = f"/api/v1/tables/{table}"
    jpeg = cv2.imencode(".jpg", np.full((120, 160, 3), 125, np.uint8))[1].tobytes()

    class Fake:
        def __init__(self, code):
            self.code = code

        def detect(self, image):
            assert image.shape == (120, 160, 3)
            return [{"card_code": self.code, "bbox_norm": [.2, .5, .25, .6], "confidence": .95}]

    primary = Fake("AC")
    monkeypatch.setattr(frame_processor, "detector", primary)
    monkeypatch.setattr(media_comparison, "comparison_detector", lambda path: Fake("AD"))
    settings.resolved_model_path.with_name("lgd-gen3.onnx").touch()
    with client.websocket_connect(f"/ws/vision-test/{table}?compare=1") as upload:
        for _ in range(6):
            upload.send_bytes(jpeg)
            result = upload.receive_json()
        assert result["comparison"][0]["card_code"] == "AD"
        assert result["tracks"][0]["card_code"] == "AC"
        assert result["tracks"][0]["track_id"] != result["comparison"][0]["track_id"]
        assert result["tracks"][0]["progress"] == 1
    assert frame_processor.detector is primary
    assert client.get(root+"/history").json()["telemetry"]["total_detections"] == 0


def test_reconnect_restores_only_same_visible_card():
    from types import SimpleNamespace
    from app.services.live_vision import restore_visible_tracks
    from services.vision.tracker import Tracker

    tracker = Tracker()
    zone = {"zone_id": "PLAYER_2", "polygon_norm": [[0,0],[1,0],[1,1],[0,1]]}
    box = [.3,.4,.45,.52]
    card = {"card_code": "10S", "confidence": .89, "bbox_norm": box}
    state = {"seats": [{"seat_id": "PLAYER_2", "hands": [{"cards": [card]}]}]}
    accepted = SimpleNamespace(zone_id="PLAYER_2", card_code="10S",
                               bbox_norm_json=box, status="APPROVED")

    def tick(now, visible=True):
        return tracker.step([card, dict(card, bbox_norm=[.7,.4,.85,.52])] if visible else [],
                            [zone], "PLAYER_TURN", now, {"PLAYER_2"})

    first = tick(0)
    restore_visible_tracks(tracker, first, [accepted], state)
    restored, other = tick(.6)
    assert restored["disposition"] == "COMMITTED" and not restored["emit"]
    assert restored["confidence"] == .89 and other["emit"]
    tick(.7, False)
    tick(3)
    assert tick(3.6)[0]["needs_review"]


def test_hand_coverage_across_hits_splits_and_multiple_decks():
    from app.services.live_vision import hand_already_covers

    ten = {"card_code": "10S"}
    seat = {"seat_id": "PLAYER_2", "hands": [{"cards": [ten]}, {"cards": []}]}
    state = {"seats": [seat], "dealer": {"cards": []}}
    seen = dict(ten, zone_id="PLAYER_2", disposition="COMMITTED", confidence=.85)
    fresh = dict(seen, disposition="STABLE", confidence=.93)
    assert hand_already_covers(fresh, [fresh], state, 6, .55)
    assert hand_already_covers(fresh, [fresh, seen], state, 1, .55)
    assert not hand_already_covers(fresh, [fresh, seen], state, 2, .55)
    assert not hand_already_covers(dict(fresh, card_code="AS"), [], state, 2, .55)
    assert not hand_already_covers(dict(fresh, zone_id="DEALER"), [], state, 2, .55)
    seat["hands"][1]["cards"].append(ten)
    assert hand_already_covers(fresh, [fresh, seen], state, 6, .55)


def test_consensus_and_physical_back_unlock_actions(camera_env, monkeypatch):
    import cv2
    import numpy as np
    from app.services import frame_processor
    from app.services.camera_hub import clone_default_zones

    client, _ = camera_env
    table = _create_host_and_table(client)
    root = f"/api/v1/tables/{table}"
    cal = {"zones": clone_default_zones(), "thresholds": {"debounceFrames": 5}}
    assert client.put(root+"/calibration", json=cal).status_code == 200
    assert client.post(root+"/rounds/start").status_code == 200
    assert client.post(root+"/bet", json={"seat_id":"PLAYER_1","amount":100}).status_code == 200
    code = client.post(root+"/camera-pairings").json()["pairingCode"]
    token = client.post("/api/v1/camera-pairings/claim",json={"pairingCode":code}).json()["cameraSessionToken"]
    frame = np.full((480,640,3),70,np.uint8)
    frame[50:190,90:190]=230
    frame[61:179,100:180]=np.random.default_rng(42).integers(75,170,(118,80,1),dtype=np.uint8)
    jpeg = cv2.imencode(".jpg",frame)[1].tobytes()
    empty = cv2.imencode(".jpg",np.full_like(frame,70))[1].tobytes()

    class Fake:
        extra = False

        def detect(self,frame):
            return [dict(card_code=code,confidence=score,bbox_norm=[x,y,x+.02,y+.035])
                    for code,score,x,y in [("4D",.79,.15,.57),("4D",.71,.24,.71),
                                          ("8H",.92,.47,.22),
                                          ("7C",.66,.51,.57),("7C",.62,.6,.71)]] + (
                [dict(card_code="6D",confidence=.61,bbox_norm=[.36,.57,.38,.605])]
                if self.extra else []
            )

    fake = Fake()
    monkeypatch.setattr(frame_processor,"detector",fake)
    with client.websocket_connect(f"/ws/camera/{table}?sessionToken={token}") as phone:
        _recv_until(phone,"CALIBRATION_UPDATE")
        for seq in range(1,23):
            # A spurious read persists while only the dealer back is missing.
            fake.extra = 9 <= seq <= 16
            phone.send_bytes(_pack_frame({"frameSeq":seq},empty if seq <= 16 else jpeg))
            _recv_until(phone,"FRAME_ACK")
    updated = client.get(root).json()["current_round"]
    assert updated["fsm_state"]=="PLAYER_TURN"
    assert [c["card_code"] for c in updated["dealer"]["cards"]]==["8H","HIDDEN"]
    assert {"HIT","STAND","DOUBLE"} <= set(updated["legal_actions"])
    assert "SPLIT" not in updated["legal_actions"]
    assert client.get(root+"/pending-events").json()==[]

from services.vision.tracker import Tracker

ZONE = {"zone_id": "PLAYER_7", "polygon_norm": [[0, 0], [1, 0], [1, 1], [0, 1]]}
D = {"card_code": "10c", "confidence": 0.92, "bbox_norm": [0.2, 0.3, 0.23, 0.34]}


def test_slow_live_worker_keeps_consecutive_samples_only():
    tracker = Tracker()

    def tick(t, visible=True):
        return tracker.step([D] if visible else [], [ZONE], "PLAYER_TURN", t,
                            {"PLAYER_7"}, {"_worker_seconds": 2.8})

    assert not tick(0)[0]["emit"]
    assert tick(3.1)[0]["emit"]
    assert not tick(6.2)[0]["emit"]
    tick(9.3, False)
    assert not tick(12.4)[0]["emit"]
    assert tick(15.5)[0]["needs_review"]
    assert not tick(31)[0]["emit"]

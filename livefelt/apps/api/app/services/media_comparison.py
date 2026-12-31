"""An optional second detector for host uploads. Never calls game intake."""

from functools import lru_cache

from services.vision.detector import ONNXServerDetector, detect_calibrated
from services.vision.tracker import Tracker, associate_faces


def comparison_path(settings):
    active = settings.resolved_model_path
    other = active.with_name("lgd-gen3.onnx")
    if settings.enable_simulator and active != other and other.is_file():
        return other
    return None


@lru_cache(maxsize=1)
def comparison_detector(path):
    return ONNXServerDetector(path)


class MediaComparison:
    def __init__(self, path):
        self.detector = comparison_detector(path)
        self.tracker = Tracker()

    def analyze(self, image, cal, now, allowed):
        h, w = image.shape[:2]
        return self.tracker.step(
            associate_faces(image, detect_calibrated(self.detector, image, cal)),
            cal["zones"],
            "INITIAL_DEAL",
            now,
            allowed,
            cal["thresholds"],
            w / h,
        )

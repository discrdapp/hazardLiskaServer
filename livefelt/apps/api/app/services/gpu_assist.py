"""Untrusted browser hints may accelerate repeat scans, never provide card evidence."""
import time

from services.vision.tracker import center, projected


def accept_points(conn, msg, dealer):
    if not dealer or conn is None or set(msg) not in ({"type","points"}, {"type","points","stable"}):
        return
    now = time.monotonic()
    if conn.gpu_sample and now-conn.gpu_sample[0] < .09:
        return
    points = msg["points"]
    if not isinstance(points,list) or len(points)>40:
        return
    if not all(isinstance(p,list) and len(p)==2 and
               all(type(v) in (float,int) and 0<=v<=1 for v in p) for p in points):
        return
    flags = msg.get("stable", [False]*len(points))
    if (not isinstance(flags,list) or len(flags)!=len(points)
            or not all(type(v) is bool for v in flags)):
        return
    conn.gpu_sample = (now,points)
    conn.gpu_stable = (now,[p for p,flag in zip(points,flags) if flag])


def phone_witness(conn, original, image, seconds):
    """Compare two independently received phone frames around server-read indices.

    The browser may veto this shortcut but never supplies the boxes, labels,
    scores or evidence of elapsed time. The pending frame stays in the slot.
    """
    import cv2
    import numpy as np
    from app.services.frame_processor import parse_jpeg_dimensions

    now = time.monotonic()
    sample = getattr(conn, "gpu_stable", None)
    if not sample or not sample[1] or not 0 <= now-sample[0] <= .35 or image is None:
        return None
    latest = conn.slot.peek()
    h,w = image.shape[:2]
    if (not latest or latest.frame_seq <= original.frame_seq
            or latest.orientation_deg != original.orientation_deg
            or not max(.35,seconds) <= latest.received_at-original.received_at <= 2
            or not 0 <= now-latest.received_at <= .35
            or latest.jpeg_bytes == original.jpeg_bytes
            or parse_jpeg_dimensions(latest.jpeg_bytes) != (w,h)):
        return None
    try:
        fresh = cv2.imdecode(np.frombuffer(latest.jpeg_bytes,np.uint8),
                             cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)
    except cv2.error:
        return None
    if fresh is None or fresh.shape != image.shape:
        return None

    def consistent(boxes, code, threshold):
        if len(sample[1]) < len(boxes):
            return False
        hints = list(sample[1])
        for box in boxes:
            x,y = center(box)
            match = min(hints,key=lambda p:(p[0]-x)**2+(p[1]-y)**2)
            if abs(x-match[0]) > .018 or abs(y-match[1]) > .024:
                return False
            hints.remove(match)
            left,top,right,bottom = np.rint(np.array(box)*[w,h,w,h]).astype(int)
            if not (0<=left<=right-8<=w-8 and 0<=top<=bottom-8<=h-8):
                return False
            first = image[top:bottom,left:right]
            second = fresh[top:bottom,left:right]
            # Require visible ink, similar structure and colour in both indices.
            if (min(first.std(),second.std()) < 24
                    or cv2.absdiff(first,second).mean() > 15
                    or not cv2.matchTemplate(first,second,cv2.TM_CCOEFF_NORMED)[0,0] >= .90):
                return False
        if len(boxes)==1:
            # One corner alone cannot corroborate its label. Read it again on
            # the newer phone upload with a small independent inference.
            from app.services.frame_processor import detector
            from services.vision.detector import ONNXServerDetector, verify_indices
            if not (isinstance(detector,ONNXServerDetector) and detector.dynamic
                    and detector.w == detector.h == 640 and detector.stride == 32):
                return False
            rows = verify_indices(detector, fresh, [center(boxes[0])])
            return bool(rows and rows[0]["card_code"] == code and rows[0]["confidence"] >= threshold)
        return True
    return consistent


def confirmation_points(sample, previous, zones, target):
    """Match all indices in both directions. Return ONLY server-derived centers."""
    if not sample or not 0 <= time.monotonic()-sample[0] <= .75 or not previous or not target:
        return None
    trusted = [center(d["bbox_norm"]) for d in previous
               if d["confidence"]>=.55 and projected(d["bbox_norm"],zones)[0]==target]
    if not 1<=len(trusted)<=12:
        return None
    hints = [p for p in sample[1] if projected(p+p,zones)[0]==target]
    if len(hints)!=len(trusted):
        return None
    for x,y in trusted:
        nearest=min(hints,key=lambda p:(p[0]-x)**2+(p[1]-y)**2)
        if abs(nearest[0]-x)>.018 or abs(nearest[1]-y)>.024:
            return None
        hints.remove(nearest)
    return trusted

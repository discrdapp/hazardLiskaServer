"""Untrusted browser hints may accelerate repeat scans, never provide card evidence."""
import time

from services.vision.tracker import center, projected


def accept_points(conn, msg, dealer):
    if not dealer or conn is None or set(msg) != {"type","points"}:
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
    conn.gpu_sample = (now,points)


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

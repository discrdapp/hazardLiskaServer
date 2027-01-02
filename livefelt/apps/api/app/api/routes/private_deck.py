"""One pinned private deck model, persisted independently of ephemeral Render disks."""
import hashlib
import hmac
import os
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.api.deps import get_current_user, get_owned_table
from app.core.config import get_settings
from app.db.session import get_engine
from app.services import frame_processor
from app.services.camera_hub import get_camera_hub
from services.vision.detector import ONNXServerDetector

router = APIRouter(prefix="/vision/deck", tags=["vision"])
DIGEST = "59db252d06be7d2dfd5691ef10154fd96c672dfc82ffcc21b9bd1897afc8ba77"
PREVIOUS = "ac95a6a322dc6558d247510813aafed5614ee8e18dd3b3817e850d6ed517e9aa"
SIZE = 9735822
CHUNK = SIZE // 3
UPLOAD_HASH = "936523a9d2a379df0993726da46f6ade1a441b8da0a9d41fa0108872eaa6ac1b"
EXPIRES = 1798910095
NAME = "deck-v3.onnx"


def valid(data, *, previous=False):
    return len(data) == SIZE and hashlib.sha256(data).hexdigest() == (PREVIOUS if previous else DIGEST)


def install(data, settings, *, persist=False, previous=False):
    if not valid(data, previous=previous) or (previous and persist):
        raise ValueError("Invalid deck artifact")
    name = "deck-v2.onnx" if previous else NAME
    target = settings.resolved_model_path.with_name(name)
    target.parent.mkdir(parents=True, exist_ok=True)
    from tempfile import NamedTemporaryFile
    with NamedTemporaryFile(dir=target.parent, suffix=".onnx", delete=False) as tmp:
        tmp.write(data)
    path = Path(tmp.name)
    try:
        candidate = ONNXServerDetector(str(path))
        candidate.seat_min_edge = 384
        if persist:
            with get_engine().begin() as conn:
                conn.execute(text("INSERT INTO vision_decks (digest, weights) VALUES (:id, :blob)"),
                             {"id": DIGEST, "blob": data})
        os.replace(path, target)
    finally:
        path.unlink(missing_ok=True)
    frame_processor.detector = candidate
    settings.model_path = str(Path(settings.model_path).with_name(name))


def restore(settings):
    # Outside the integrated service the configured local weights remain authoritative.
    if not settings.hazard_identity_url:
        return
    try:
        with get_engine().connect() as conn:
            data = conn.scalar(text("SELECT weights FROM vision_decks WHERE digest=:id"), {"id":DIGEST})
            previous = data is None
            if previous:
                data = conn.scalar(text("SELECT weights FROM vision_decks WHERE digest=:id"), {"id":PREVIOUS})
        if data is not None:
            install(data, settings, previous=previous)
    except Exception:
        frame_processor.logger.warning("Private deck unavailable, retaining default detector")


@router.put("/install", include_in_schema=False)
async def upload(request: Request, settings=Depends(get_settings)):
    import asyncio
    digest = hashlib.sha256(request.headers.get("x-deck-install","").encode()).hexdigest()
    if (not settings.hazard_identity_url or time.time() >= EXPIRES
            or not hmac.compare_digest(digest,UPLOAD_HASH)):
        raise HTTPException(403)
    if settings.resolved_model_path.name == NAME:
        raise HTTPException(409)
    if request.headers.get("content-length") != str(SIZE):
        raise HTTPException(413)
    data = await request.body()
    if not valid(data):
        raise HTTPException(422)
    try:
        await asyncio.to_thread(install,data,settings,persist=True)
    except IntegrityError:
        raise HTTPException(409) from None
    return {"installed":NAME}


@router.get("/{table_id}/{part}", include_in_schema=False)
def download(part:int, table=Depends(get_owned_table), user=Depends(get_current_user),
             settings=Depends(get_settings)):
    from app.api.routes.ws import dealer_connected
    if (not settings.hazard_identity_url or user.role!="ADMIN" or not user.hazard_id
            or not dealer_connected(table.id,user.id)
            or not get_camera_hub().get_connection(table.id)):
        raise HTTPException(403)
    path = settings.resolved_model_path
    if part not in range(3) or path.name not in (NAME,"deck-v2.onnx") or not path.is_file():
        raise HTTPException(404)
    with path.open("rb") as model:
        model.seek(part*CHUNK)
        data = model.read(CHUNK)
    return Response(data, media_type="application/octet-stream", headers={
        "Cache-Control":"private, no-store, max-age=0", "Vary":"Cookie",
        "X-Content-Type-Options":"nosniff", "Cross-Origin-Resource-Policy":"same-origin",
    })

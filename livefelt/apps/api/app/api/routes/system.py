"""Health, readiness, and vision model-info endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.session import get_db
from app.schemas.api import ModelInfoResponse
from app.services.media_comparison import comparison_path

router = APIRouter(tags=["system"])


def _build_model_info(settings: Settings) -> ModelInfoResponse:
    model_file = settings.resolved_model_path
    from app.services.frame_processor import available
    if model_file.is_file() and available():
        return ModelInfoResponse(
            mode="MODEL_AVAILABLE",
            model_path=str(settings.model_path),
            weights_present=True,
            comparison_available=comparison_path(settings) is not None,
            enable_simulator=settings.enable_simulator,
            model_size_bytes=model_file.stat().st_size,
            message=f"Model weights found at {model_file.name}.",
        )
    return ModelInfoResponse(
        mode="SIMULATOR_ONLY",
        model_path=str(settings.model_path),
        weights_present=False,
        enable_simulator=settings.enable_simulator,
        model_size_bytes=None,
        message="Model absent or unavailable; running in SIMULATOR_ONLY mode.",
    )


@router.get("/health")
def health_check() -> dict[str, str]:
    return {"status": "ok", "service": "livefelt-api"}


@router.get("/ready")
def readiness_check(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    try:
        db.execute(text("SELECT 1"))
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Database not ready: {exc}",
        ) from exc

    info = _build_model_info(settings)
    return {
        "status": "ready",
        "database": "ok",
        "simulator_enabled": settings.enable_simulator,
        "model_mode": info.mode,
    }


@router.get("/vision/model-info", response_model=ModelInfoResponse)
def get_model_info(settings: Settings = Depends(get_settings)) -> ModelInfoResponse:
    return _build_model_info(settings)

"""FastAPI application factory for LiveFelt Blackjack."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes.auth import me_router, router as auth_router
from app.api.routes.private_deck import router as deck_router, restore
from app.api.routes.camera import router as camera_router
from app.api.routes.system import router as system_router
from app.api.routes.tables import router as tables_router
from app.api.routes.ws import router as ws_router
from app.core.config import Settings, get_settings
from fastapi.responses import JSONResponse
from app.services.shared_wallet import WalletUnavailable, recover
from app.services.event_bus import get_event_bus


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or get_settings()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        from app.services.frame_processor import configure_detector
        configure_detector(cfg.resolved_model_path)
        restore(cfg)
        bus = get_event_bus(cfg)
        await bus.start()
        from app.services.round_clock import run_clock
        task = asyncio.create_task(run_clock())
        recovery = asyncio.create_task(recover()) if cfg.wallet_service_url else None
        try:
            yield
        finally:
            if recovery:
                recovery.cancel()
                await asyncio.gather(recovery, return_exceptions=True)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await bus.close()

    app = FastAPI(
        title=cfg.app_name,
        version="0.2.0",
        description="Authoritative Blackjack engine, database layer, REST API, and real-time WebSockets (play-money only).",
        lifespan=lifespan,
    )
    app.state.settings = cfg

    @app.exception_handler(WalletUnavailable)
    async def unavailable(_request, _exc):
        return JSONResponse({"detail": "Shared balance unavailable. Please retry."}, status_code=503)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    prefix = cfg.api_prefix.rstrip("/")
    app.include_router(deck_router, prefix=prefix)
    app.include_router(system_router, prefix=prefix)
    app.include_router(auth_router, prefix=prefix)
    app.include_router(me_router, prefix=prefix)
    app.include_router(camera_router, prefix=prefix)
    app.include_router(tables_router, prefix=prefix)
    app.include_router(ws_router)
    return app


app = create_app()

"""Точка входу HTTP API (FastAPI)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from agromon.api.deps import SessionDep
from agromon.catalog.router import router as catalog_router
from agromon.config import Settings, get_settings
from agromon.dashboard.router import BASE_DIR as DASHBOARD_DIR
from agromon.dashboard.router import router as dashboard_router
from agromon.db import Database
from agromon.logging import setup_logging
from agromon.recommendations.router import router as recommendations_router
from agromon.rules.router import router as rules_router
from agromon.telemetry.router import router as telemetry_router

health = APIRouter(tags=["service"])


@health.get("/health")
async def healthcheck(session: SessionDep) -> JSONResponse:
    """Перевірка працездатності: доступність бази даних (НФВ.7)."""
    try:
        await session.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"status": "unavailable", "database": repr(exc)}, status_code=503)
    return JSONResponse({"status": "ok"})


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    setup_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.settings = settings
        app.state.db = Database(settings.database_url)
        yield
        await app.state.db.dispose()

    app = FastAPI(
        title="Agromon API",
        description="Серверна частина інформаційно-аналітичної системи агромоніторингу",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.include_router(health)
    for router in (catalog_router, telemetry_router, rules_router, recommendations_router):
        app.include_router(router, prefix="/api/v1")
    # демонстраційна панель агронома (лише перегляд)
    app.include_router(dashboard_router)
    app.mount("/static", StaticFiles(directory=DASHBOARD_DIR / "static"), name="static")
    return app

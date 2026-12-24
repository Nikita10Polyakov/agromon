"""Спільні залежності FastAPI."""

import hashlib
import secrets
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agromon.catalog.models import BaseStation
from agromon.config import Settings
from agromon.db import Database


def get_db(request: Request) -> Database:
    db: Database = request.app.state.db
    return db


def get_settings_dep(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


async def get_session(db: Annotated[Database, Depends(get_db)]) -> AsyncIterator[AsyncSession]:
    async with db.sessionmaker() as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings_dep)]


def hash_api_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def generate_api_key() -> str:
    return secrets.token_urlsafe(32)


async def get_station(
    session: SessionDep,
    x_api_key: Annotated[str | None, Header(description="Ключ базової станції")] = None,
) -> BaseStation:
    """Автентифікація джерела телеметрії за ключем (НФВ.6)."""
    if not x_api_key:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "X-API-Key header is required")
    station = await session.scalar(
        select(BaseStation).where(
            BaseStation.api_key_hash == hash_api_key(x_api_key), BaseStation.active
        )
    )
    if station is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid API key")
    return station


StationDep = Annotated[BaseStation, Depends(get_station)]

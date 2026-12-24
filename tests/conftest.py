"""Спільні фікстури: тестова база PostgreSQL, застосунок і клієнт HTTP."""

import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from agromon.cli import seed
from agromon.config import Settings
from agromon.db import Database
from agromon.main import create_app

TEST_DB_URL = os.environ.get(
    "AGROMON_TEST_DATABASE_URL", "postgresql+asyncpg://postgres@127.0.0.1:5432/agro_test"
)
STATION_KEY = "test-station-key"


@pytest.fixture(scope="session")
def settings() -> Settings:
    return Settings(
        database_url=TEST_DB_URL,
        llm_provider="fake",
        no_data_timeout_minutes=30,
        recommendation_cooldown_minutes=60,
        retry_attempts=2,
    )


@pytest.fixture(scope="session")
def migrated(settings: Settings) -> None:
    cfg = Config("alembic.ini")
    cfg.attributes["database_url"] = settings.database_url
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")


@pytest.fixture(scope="session")
async def db(settings: Settings, migrated: None) -> AsyncIterator[Database]:
    database = Database(settings.database_url, pool_size=5)
    yield database
    await database.dispose()


TABLES = (
    "recommendations",
    "alerts",
    "rules",
    "measurements",
    "measurements_hourly",
    "measurements_daily",
    "sensors",
    "nodes",
    "fields",
    "crops",
    "parameters",
    "base_stations",
    "weather_cache",
)


@pytest.fixture
async def session(db: Database) -> AsyncIterator[AsyncSession]:
    async with db.sessionmaker() as s:
        await s.execute(text(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE"))
        await s.commit()
        await seed(s, n_fields=2, station_key=STATION_KEY)
        yield s


@pytest.fixture
async def client(
    db: Database, settings: Settings, session: AsyncSession
) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(settings)
    app.state.settings = settings
    app.state.db = db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
def now() -> datetime:
    return datetime.now(UTC).replace(second=0, microsecond=0)


def batch(items: list[tuple[str, datetime, float]]) -> dict[str, Any]:
    return {"measurements": [{"sensor": s, "ts": t.isoformat(), "value": v} for s, t, v in items]}


def series(
    sensor: str, end: datetime, values: list[float], step: timedelta = timedelta(minutes=10)
) -> list[tuple[str, datetime, float]]:
    """Ряд значень із кроком step, що закінчується в момент end."""
    n = len(values)
    return [(sensor, end - step * (n - 1 - i), v) for i, v in enumerate(values)]


@pytest.fixture
def auth() -> dict[str, str]:
    return {"X-API-Key": STATION_KEY}

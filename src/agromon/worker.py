"""Процес-обробник (worker): періодичні задачі системи.

- оцінювання порогових правил для всіх датчиків (ковзне вікно змінюється й без нових даних);
- виявлення відсутності даних від датчиків, формула (2.6);
- обробка черги заявок на рекомендації;
- створення секцій таблиці measurements на наступні місяці.
"""

import asyncio
import contextlib
import logging
import signal
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from sqlalchemy import text

from agromon.config import Settings, get_settings
from agromon.db import Database
from agromon.integrations.container import build_integrations
from agromon.logging import setup_logging
from agromon.recommendations.service import process_pending
from agromon.rules.engine import check_missing_data, evaluate_rules

log = logging.getLogger("agromon.worker")


async def periodic(
    name: str, interval: float, job: Callable[[], Awaitable[object]], stop: asyncio.Event
) -> None:
    while not stop.is_set():
        try:
            await job()
        except Exception:
            log.exception("job failed", extra={"job": name})
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=interval)


async def run(settings: Settings) -> None:
    db = Database(settings.database_url, pool_size=5)
    integrations = build_integrations(settings)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    async def rules_job() -> None:
        async with db.sessionmaker() as session:
            await evaluate_rules(session, settings)

    async def no_data_job() -> None:
        async with db.sessionmaker() as session:
            await check_missing_data(session, settings)

    async def recommendations_job() -> None:
        await process_pending(db, integrations, settings)

    async def partitions_job() -> None:
        async with db.sessionmaker() as session:
            month = datetime.now(UTC).date().replace(day=1)
            created = await session.scalar(
                text("SELECT ensure_measurement_partitions(:m, 3)"), {"m": month}
            )
            await session.commit()
            if created:
                log.info("partitions created", extra={"count": created})

    log.info("worker started")
    await asyncio.gather(
        periodic("rules", settings.rules_interval_seconds, rules_job, stop),
        periodic("no_data", settings.rules_interval_seconds, no_data_job, stop),
        periodic(
            "recommendations", settings.recommendations_poll_seconds, recommendations_job, stop
        ),
        periodic("partitions", 24 * 3600, partitions_job, stop),
    )
    await integrations.aclose()
    await db.dispose()
    log.info("worker stopped")


def main() -> None:
    settings = get_settings()
    setup_logging(settings.log_level)
    asyncio.run(run(settings))


if __name__ == "__main__":
    main()

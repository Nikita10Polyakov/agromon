"""Формування рекомендацій агроному (ФВ.9).

Заявки на рекомендації зберігаються в таблиці recommendations зі статусом pending
і обробляються процесом-обробником (worker). Така черга в БД відокремлює
приймання телеметрії та сповіщення від тривалих звернень до генеративної моделі
(НФВ.2) і не втрачає заявки під час перезапуску.
"""

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agromon.catalog.models import Field
from agromon.config import Settings
from agromon.db import Database
from agromon.integrations.container import Integrations
from agromon.integrations.resilience import CircuitOpenError, ExternalServiceError
from agromon.recommendations.context import build_context
from agromon.recommendations.models import Recommendation, RecommendationStatus
from agromon.rules.models import Alert

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3


async def _forecast(
    session: AsyncSession, integrations: Integrations, field: Field
) -> dict[str, Any] | None:
    try:
        return await integrations.weather.forecast(session, field.latitude, field.longitude)
    except ExternalServiceError as exc:
        # відсутність прогнозу не скасовує рекомендацію: модель бачить, що прогнозу немає
        log.warning("weather unavailable", extra={"field_id": field.id, "error": str(exc)})
        return None


async def process_one(
    session: AsyncSession, rec: Recommendation, integrations: Integrations, settings: Settings
) -> None:
    field = await session.get(Field, rec.field_id)
    if field is None:
        rec.status = RecommendationStatus.FAILED
        rec.error = "field not found"
        return
    alert = await session.get(Alert, rec.alert_id) if rec.alert_id else None
    forecast = await _forecast(session, integrations, field)
    context = await build_context(
        session,
        field,
        window_days=settings.context_window_days,
        forecast=forecast,
        trigger_alert=alert,
    )
    rec.context = context
    rec.provider = integrations.llm.name
    try:
        result = await integrations.llm.generate(context)
    except CircuitOpenError as exc:
        # сервіс свідомо не викликався: спроба не зараховується, заявка чекає
        rec.error = str(exc)
        return
    except ExternalServiceError as exc:
        rec.attempts += 1
        rec.error = str(exc)
        if rec.attempts >= MAX_ATTEMPTS or not exc.retryable:
            rec.status = RecommendationStatus.FAILED
            rec.completed_at = datetime.now(UTC)
        log.warning(
            "recommendation generation failed",
            extra={"recommendation_id": rec.id, "attempt": rec.attempts, "error": str(exc)},
        )
        return
    rec.attempts += 1
    rec.status = RecommendationStatus.COMPLETED
    rec.response = result.content.model_dump(mode="json")
    rec.model = result.model
    rec.prompt_tokens = result.prompt_tokens
    rec.completion_tokens = result.completion_tokens
    rec.latency_ms = result.latency_ms
    rec.error = None
    rec.completed_at = datetime.now(UTC)
    log.info(
        "recommendation completed",
        extra={
            "recommendation_id": rec.id,
            "latency_ms": result.latency_ms,
            "prompt_tokens": result.prompt_tokens,
        },
    )


async def process_pending(
    db: Database, integrations: Integrations, settings: Settings, limit: int = 10
) -> int:
    """Обробляє заявки зі статусом pending; повертає кількість оброблених."""
    async with db.sessionmaker() as session:
        ids = list(
            await session.scalars(
                select(Recommendation.id)
                .where(Recommendation.status == RecommendationStatus.PENDING)
                .order_by(Recommendation.id)
                .limit(limit)
            )
        )
    for rec_id in ids:
        async with db.sessionmaker() as session:
            rec = await session.get(Recommendation, rec_id, with_for_update={"skip_locked": True})
            if rec is None or rec.status is not RecommendationStatus.PENDING:
                continue
            try:
                await process_one(session, rec, integrations, settings)
            except Exception as exc:
                log.exception("unexpected error while processing recommendation")
                rec.status = RecommendationStatus.FAILED
                rec.error = f"internal error: {exc!r}"
            await session.commit()
    return len(ids)

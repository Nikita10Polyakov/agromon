"""Виявлення критичних станів і формування сповіщень (ФВ.7).

Порогове правило r = (p, ⊙, θ, τ, l) спрацьовує для датчика s у момент t*,
якщо умова m.v ⊙ θ виконується для всіх валідних вимірювань інтервалу [t* - τ, t*]
і для останнього валідного вимірювання, що передує межі t* - τ (формула (2.11)).
Граничне вимірювання гарантує, що умова утримувалась протягом усього τ, а не
лише для першої точки після пропуску даних. Граничне вимірювання шукається не
далі ніж за Δ_max від межі вікна.

За t* береться час останнього валідного вимірювання датчика, тому затримка
доставки пакетів не спотворює оцінювання; датчики із застарілими даними
(t* < t_now - Δ_max) не оцінюються, для них діє правило (2.6).

Сповіщення про відсутність даних створюється, якщо t_now - t_last(s) > Δ_max,
формула (2.6).
"""

import logging
import operator
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from agromon.catalog.models import Parameter
from agromon.config import Settings
from agromon.db import Database
from agromon.recommendations.models import (
    Recommendation,
    RecommendationStatus,
    RecommendationTrigger,
)
from agromon.rules.models import Alert, AlertKind, AlertStatus, Operator, Rule, Severity

log = logging.getLogger(__name__)

_OPS: dict[Operator, Callable[[float, float], bool]] = {
    Operator.GT: operator.gt,
    Operator.GE: operator.ge,
    Operator.LT: operator.lt,
    Operator.LE: operator.le,
}


def condition_holds(values: Iterable[float], op: Operator, threshold: float) -> bool:
    """Умова (2.11): непорожня множина значень вікна (з граничним) і кожне задовольняє m.v ⊙ θ."""
    compare = _OPS[op]
    seen = False
    for v in values:
        seen = True
        if not compare(v, threshold):
            return False
    return seen


def is_stale(now: datetime, last_seen: datetime, timeout: timedelta) -> bool:
    """Умова (2.6): t_now - t_last(s) > Δ_max."""
    return now - last_seen > timeout


@dataclass(frozen=True, slots=True)
class _Window:
    sensor_id: int
    sensor_code: str
    field_id: int
    t_star: datetime
    values: list[float]


@dataclass(slots=True)
class EvaluationReport:
    created: list[int]
    resolved: list[int]


_WINDOW_SQL = text(
    """
    WITH scope AS (
        SELECT s.id, s.code, n.field_id
        FROM sensors s
        JOIN nodes n ON n.id = s.node_id
        JOIN fields f ON f.id = n.field_id
        WHERE s.active AND s.parameter_code = :param
          AND (CAST(:field_id AS integer) IS NULL OR n.field_id = :field_id)
          AND (CAST(:crop_id AS integer) IS NULL OR f.crop_id = :crop_id)
          AND (CAST(:ids AS integer[]) IS NULL OR s.id = ANY(:ids))
    ),
    last AS (
        SELECT sc.id, sc.code, sc.field_id,
               (SELECT max(m.ts) FROM measurements m
                WHERE m.sensor_id = sc.id AND m.is_valid) AS t_star
        FROM scope sc
    ),
    bounds AS (
        -- граничне вимірювання: останнє валідне не пізніше t* - τ
        SELECT l.*,
               (SELECT max(m.ts) FROM measurements m
                WHERE m.sensor_id = l.id AND m.is_valid
                  AND m.ts <= l.t_star - make_interval(mins => :tau)
                  AND m.ts >= l.t_star - make_interval(mins => :tau + :gap)) AS t_from
        FROM last l
        WHERE l.t_star >= :fresh_after
    )
    SELECT b.id, b.code, b.field_id, b.t_star, m.value
    FROM bounds b
    JOIN measurements m ON m.sensor_id = b.id AND m.is_valid
     AND m.ts >= b.t_from AND m.ts <= b.t_star
    ORDER BY b.id, m.ts
    """
)


async def _windows(
    session: AsyncSession,
    rule: Rule,
    sensor_ids: Sequence[int] | None,
    fresh_after: datetime,
    gap_minutes: int,
) -> list[_Window]:
    rows = await session.execute(
        _WINDOW_SQL,
        {
            "param": rule.parameter_code,
            "field_id": rule.field_id,
            "crop_id": rule.crop_id,
            "ids": list(sensor_ids) if sensor_ids is not None else None,
            "tau": rule.duration_minutes,
            "fresh_after": fresh_after,
            "gap": gap_minutes,
        },
    )
    grouped: dict[int, _Window] = {}
    for r in rows:
        w = grouped.get(r.id)
        if w is None:
            w = grouped[r.id] = _Window(r.id, r.code, r.field_id, r.t_star, [])
        w.values.append(r.value)
    return list(grouped.values())


def _message(rule: Rule, param: Parameter, w: _Window) -> str:
    return (
        f"{rule.name}: {param.name} {rule.operator.value} {rule.threshold:g} {param.unit} "
        f"протягом {rule.duration_minutes} хв (датчик {w.sensor_code}, "
        f"останнє значення {w.values[-1]:g} {param.unit})"
    )


async def evaluate_rules(
    session: AsyncSession,
    settings: Settings,
    sensor_ids: Sequence[int] | None = None,
    now: datetime | None = None,
) -> EvaluationReport:
    """Оцінює всі ввімкнені правила для вказаних датчиків (або для всіх)."""
    now = now or datetime.now(UTC)
    # стан датчика з застарілими даними не змінюється: це випадок для (2.6)
    fresh_after = now - timedelta(minutes=settings.no_data_timeout_minutes)
    report = EvaluationReport(created=[], resolved=[])
    rules = list(await session.scalars(select(Rule).where(Rule.enabled).order_by(Rule.id)))
    params = {p.code: p for p in await session.scalars(select(Parameter))}

    for rule in rules:
        windows = await _windows(
            session, rule, sensor_ids, fresh_after, settings.no_data_timeout_minutes
        )
        if not windows:
            continue
        active = {
            a.sensor_id: a
            for a in await session.scalars(
                select(Alert).where(
                    Alert.rule_id == rule.id,
                    Alert.status == AlertStatus.ACTIVE,
                    Alert.sensor_id.in_([w.sensor_id for w in windows]),
                )
            )
        }
        for w in windows:
            holds = condition_holds(w.values, rule.operator, rule.threshold)
            current = active.get(w.sensor_id)
            if holds and current is None:
                alert_id = await session.scalar(
                    insert(Alert)
                    .values(
                        kind=AlertKind.THRESHOLD,
                        rule_id=rule.id,
                        sensor_id=w.sensor_id,
                        field_id=w.field_id,
                        severity=rule.severity,
                        status=AlertStatus.ACTIVE,
                        message=_message(rule, params[rule.parameter_code], w),
                        last_value=w.values[-1],
                        started_at=w.t_star,
                    )
                    .on_conflict_do_nothing(
                        index_elements=["rule_id", "sensor_id"],
                        index_where=text("status = 'active' AND kind = 'threshold'"),
                    )
                    .returning(Alert.id)
                )
                if alert_id is not None:
                    report.created.append(alert_id)
                    if rule.severity is Severity.CRITICAL:
                        await _request_recommendation(session, settings, w.field_id, alert_id, now)
            elif holds and current is not None:
                current.last_value = w.values[-1]
            elif not holds and current is not None:
                current.status = AlertStatus.RESOLVED
                current.resolved_at = now
                current.last_value = w.values[-1]
                report.resolved.append(current.id)
    await session.commit()
    if report.created or report.resolved:
        log.info(
            "rules evaluated",
            extra={"alerts_created": report.created, "alerts_resolved": report.resolved},
        )
    return report


async def _request_recommendation(
    session: AsyncSession, settings: Settings, field_id: int, alert_id: int, now: datetime
) -> None:
    """Ставить у чергу генерацію рекомендації для критичного сповіщення.

    Кілька критичних сповіщень по одному полю (наприклад, заморозок на всіх вузлах)
    не породжують серію однакових запитів до генеративної моделі.
    """
    since = now - timedelta(minutes=settings.recommendation_cooldown_minutes)
    recent = await session.scalar(
        select(Recommendation.id)
        .where(
            Recommendation.field_id == field_id,
            Recommendation.trigger == RecommendationTrigger.ALERT,
            (Recommendation.status == RecommendationStatus.PENDING)
            | (Recommendation.created_at >= since),
        )
        .limit(1)
    )
    if recent is None:
        session.add(
            Recommendation(
                field_id=field_id, alert_id=alert_id, trigger=RecommendationTrigger.ALERT
            )
        )


_NO_DATA_OPEN = text(
    """
    INSERT INTO alerts (kind, sensor_id, field_id, severity, status, message, started_at)
    SELECT 'no_data', s.id, n.field_id, 'warning', 'active',
           'Відсутні дані від датчика ' || s.code || ' понад ' || :minutes || ' хв',
           :now
    FROM sensors s JOIN nodes n ON n.id = s.node_id
    WHERE s.active AND coalesce(s.last_seen_at, s.created_at) < :threshold
    ON CONFLICT (sensor_id) WHERE status = 'active' AND kind = 'no_data' DO NOTHING
    RETURNING id
    """
)

_NO_DATA_CLOSE = text(
    """
    UPDATE alerts a SET status = 'resolved', resolved_at = :now
    FROM sensors s
    WHERE a.sensor_id = s.id AND a.kind = 'no_data' AND a.status = 'active'
      AND (NOT s.active OR s.last_seen_at >= :threshold)
    RETURNING a.id
    """
)


async def check_missing_data(
    session: AsyncSession, settings: Settings, now: datetime | None = None
) -> EvaluationReport:
    now = now or datetime.now(UTC)
    params = {
        "now": now,
        "threshold": now - timedelta(minutes=settings.no_data_timeout_minutes),
        "minutes": str(settings.no_data_timeout_minutes),
    }
    created = list((await session.scalars(_NO_DATA_OPEN, params)).all())
    resolved = list((await session.scalars(_NO_DATA_CLOSE, params)).all())
    await session.commit()
    if created or resolved:
        log.info("no-data check", extra={"alerts_created": created, "alerts_resolved": resolved})
    return EvaluationReport(created=created, resolved=resolved)


async def evaluate_sensors_job(db: Database, settings: Settings, sensor_ids: list[int]) -> None:
    """Фонова задача після приймання пакета: помилки не впливають на приймання."""
    try:
        async with db.sessionmaker() as session:
            await evaluate_rules(session, settings, sensor_ids)
    except Exception:
        log.exception("rule evaluation after ingest failed")

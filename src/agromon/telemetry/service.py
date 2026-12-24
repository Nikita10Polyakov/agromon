"""Приймання телеметрії та вибірки часових рядів (ФВ.2-ФВ.5).

Запис пакета виконується одним SQL-оператором у транзакції:
1) вставка первинних вимірювань з пропуском дублікатів (ON CONFLICT DO NOTHING);
2) інкрементне оновлення годинних і добових агрегатів лише за фактично
   вставленими валідними вимірюваннями (формули (2.3), (2.4)).
Повторне надсилання того самого пакета не змінює ні даних, ні агрегатів.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Row, text
from sqlalchemy.ext.asyncio import AsyncSession

from agromon.telemetry.quality import ValidRange, is_valid
from agromon.telemetry.schemas import (
    AggPoint,
    IngestResult,
    MeasurementIn,
    RawPoint,
    RejectedItem,
    SensorState,
    Step,
)

_AGG_UPSERT = """
    INSERT INTO {table} AS a (sensor_id, bucket, min_value, max_value, sum_value, count)
    SELECT sensor_id, date_trunc('{unit}', ts, 'UTC'), min(value), max(value), sum(value), count(*)
    FROM inserted WHERE is_valid
    GROUP BY 1, 2
    ORDER BY 1, 2
    ON CONFLICT (sensor_id, bucket) DO UPDATE SET
        min_value = LEAST(a.min_value, EXCLUDED.min_value),
        max_value = GREATEST(a.max_value, EXCLUDED.max_value),
        sum_value = a.sum_value + EXCLUDED.sum_value,
        count     = a.count + EXCLUDED.count
"""

INGEST_SQL = f"""
WITH incoming AS (
    SELECT * FROM unnest(
        CAST(:sensor_ids AS integer[]), CAST(:ts AS timestamptz[]),
        CAST(:values AS double precision[]), CAST(:valid AS boolean[])
    ) AS t(sensor_id, ts, value, is_valid)
),
inserted AS (
    INSERT INTO measurements (sensor_id, ts, value, is_valid, received_at)
    SELECT sensor_id, ts, value, is_valid, :received_at FROM incoming
    ORDER BY sensor_id, ts
    ON CONFLICT (sensor_id, ts) DO NOTHING
    RETURNING sensor_id, ts, value, is_valid
),
hourly AS ({_AGG_UPSERT.format(table="measurements_hourly", unit="hour")}),
daily AS ({_AGG_UPSERT.format(table="measurements_daily", unit="day")})
SELECT count(*) AS stored, count(*) FILTER (WHERE NOT is_valid) AS suspect FROM inserted
"""


@dataclass(frozen=True, slots=True)
class _SensorInfo:
    id: int
    rng: ValidRange


@dataclass(frozen=True, slots=True)
class IngestOutcome:
    result: IngestResult
    sensor_ids: list[int]


async def ingest(
    session: AsyncSession,
    items: Sequence[MeasurementIn],
    *,
    clock_skew: timedelta,
    now: datetime | None = None,
) -> IngestOutcome:
    received_at = now or datetime.now(UTC)
    codes = sorted({m.sensor for m in items})
    rows = await session.execute(
        text(
            "SELECT s.id, s.code, p.valid_min, p.valid_max FROM sensors s "
            "JOIN parameters p ON p.code = s.parameter_code "
            "WHERE s.code = ANY(:codes) AND s.active"
        ),
        {"codes": codes},
    )
    sensors = {r.code: _SensorInfo(r.id, ValidRange(r.valid_min, r.valid_max)) for r in rows}

    rejected: list[RejectedItem] = []
    seen: set[tuple[int, datetime]] = set()
    batch_dups = 0
    ids: list[int] = []
    ts: list[datetime] = []
    values: list[float] = []
    valid: list[bool] = []
    for i, m in enumerate(items):
        info = sensors.get(m.sensor)
        if info is None:
            rejected.append(RejectedItem(index=i, sensor=m.sensor, reason="unknown_sensor"))
            continue
        key = (info.id, m.ts)
        if key in seen:
            batch_dups += 1
            continue
        seen.add(key)
        ids.append(info.id)
        ts.append(m.ts)
        values.append(m.value)
        valid.append(is_valid(m.value, m.ts, received_at, info.rng, clock_skew))

    stored = suspect = 0
    if ids:
        row = (
            await session.execute(
                text(INGEST_SQL),
                {
                    "sensor_ids": ids,
                    "ts": ts,
                    "values": values,
                    "valid": valid,
                    "received_at": received_at,
                },
            )
        ).one()
        stored, suspect = row.stored, row.suspect
        touched = sorted(set(ids))
        await session.execute(
            text("UPDATE sensors SET last_seen_at = :now WHERE id = ANY(:ids)"),
            {"now": received_at, "ids": touched},
        )
    await session.commit()

    accepted = len(ids)
    result = IngestResult(
        received=len(items),
        stored=stored,
        duplicates=batch_dups + (accepted - stored),
        suspect=suspect,
        rejected=rejected,
    )
    return IngestOutcome(result=result, sensor_ids=sorted(set(ids)))


# ---------------------------------------------------------------- вибірки (ФВ.5)

_AGG_TABLE = {Step.HOUR: "measurements_hourly", Step.DAY: "measurements_daily"}


async def sensor_series(
    session: AsyncSession, sensor_id: int, start: datetime, end: datetime, step: Step
) -> list[RawPoint] | list[AggPoint]:
    params = {"sid": sensor_id, "start": start, "end": end}
    if step is Step.RAW:
        rows = await session.execute(
            text(
                "SELECT ts, value, is_valid FROM measurements "
                "WHERE sensor_id = :sid AND ts >= :start AND ts < :end ORDER BY ts"
            ),
            params,
        )
        return [RawPoint(ts=r.ts, value=r.value, is_valid=r.is_valid) for r in rows]
    rows = await session.execute(
        text(
            f"SELECT bucket, min_value, max_value, sum_value / count AS avg, count "
            f"FROM {_AGG_TABLE[step]} "
            f"WHERE sensor_id = :sid AND bucket >= :start AND bucket < :end ORDER BY bucket"
        ),
        params,
    )
    return [_agg(r) for r in rows]


async def field_series(
    session: AsyncSession, field_id: int, parameter: str, start: datetime, end: datetime, step: Step
) -> list[AggPoint]:
    """Агреговані показники параметра по всіх датчиках поля (зважене середнє)."""
    if step is Step.RAW:
        raise ValueError("raw step is not supported for field series")
    rows = await session.execute(
        text(
            f"SELECT a.bucket, min(a.min_value) AS min_value, max(a.max_value) AS max_value, "
            f"sum(a.sum_value) / sum(a.count) AS avg, sum(a.count) AS count "
            f"FROM {_AGG_TABLE[step]} a "
            f"JOIN sensors s ON s.id = a.sensor_id JOIN nodes n ON n.id = s.node_id "
            f"WHERE n.field_id = :fid AND s.parameter_code = :param "
            f"AND a.bucket >= :start AND a.bucket < :end "
            f"GROUP BY a.bucket ORDER BY a.bucket"
        ),
        {"fid": field_id, "param": parameter, "start": start, "end": end},
    )
    return [_agg(r) for r in rows]


async def field_state(session: AsyncSession, field_id: int) -> list[SensorState]:
    """Поточний стан поля: останнє значення кожного датчика."""
    rows = await session.execute(
        text(
            "SELECT s.id, s.code, n.code AS node_code, p.code AS parameter, p.unit, "
            "s.last_seen_at, m.ts, m.value, m.is_valid "
            "FROM sensors s JOIN nodes n ON n.id = s.node_id "
            "JOIN parameters p ON p.code = s.parameter_code "
            "LEFT JOIN LATERAL (SELECT ts, value, is_valid FROM measurements "
            "  WHERE sensor_id = s.id ORDER BY ts DESC LIMIT 1) m ON true "
            "WHERE n.field_id = :fid ORDER BY n.code, p.code"
        ),
        {"fid": field_id},
    )
    return [
        SensorState(
            sensor_id=r.id,
            sensor_code=r.code,
            node_code=r.node_code,
            parameter=r.parameter,
            unit=r.unit,
            ts=r.ts,
            value=r.value,
            is_valid=r.is_valid,
            last_seen_at=r.last_seen_at,
        )
        for r in rows
    ]


def _agg(r: Row[Any]) -> AggPoint:
    return AggPoint(bucket=r.bucket, min=r.min_value, max=r.max_value, avg=r.avg, count=r.count)

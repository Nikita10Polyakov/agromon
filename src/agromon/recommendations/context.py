"""Формування контексту запиту до генеративної моделі, формула (2.7).

C(f) = ( c(f), {A_k(s) : s ∈ S(f), k ∈ W}, E_act(f), F(f) ),

де c(f) - відомості про поле і культуру, A_k(s) - агреговані показники датчиків поля
за вікно W, E_act(f) - активні сповіщення, F(f) - метеопрогноз. Первинні часові ряди
моделі не передаються: агрегати зменшують обсяг запиту і прибирають шум окремих
вимірювань.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from agromon.catalog.models import Field
from agromon.rules.models import Alert, AlertStatus

_DAILY = text(
    """
    SELECT s.parameter_code AS parameter, p.unit, a.bucket,
           min(a.min_value) AS min, max(a.max_value) AS max,
           sum(a.sum_value) / sum(a.count) AS avg, sum(a.count) AS n,
           sum(a.sum_value) / count(DISTINCT a.sensor_id) AS total
    FROM measurements_daily a
    JOIN sensors s ON s.id = a.sensor_id
    JOIN nodes n ON n.id = s.node_id
    JOIN parameters p ON p.code = s.parameter_code
    WHERE n.field_id = :fid AND a.bucket >= :start
    GROUP BY 1, 2, 3 ORDER BY 1, 3
    """
)

_LAST_24H = text(
    """
    SELECT s.parameter_code AS parameter, min(a.min_value) AS min, max(a.max_value) AS max,
           sum(a.sum_value) / sum(a.count) AS avg, sum(a.count) AS n,
           sum(a.sum_value) / count(DISTINCT a.sensor_id) AS total
    FROM measurements_hourly a
    JOIN sensors s ON s.id = a.sensor_id
    JOIN nodes n ON n.id = s.node_id
    WHERE n.field_id = :fid AND a.bucket >= :since
    GROUP BY 1
    """
)

_QUALITY = text(
    """
    SELECT count(*) AS total, count(*) FILTER (WHERE NOT m.is_valid) AS suspect
    FROM measurements m
    JOIN sensors s ON s.id = m.sensor_id
    JOIN nodes n ON n.id = s.node_id
    WHERE n.field_id = :fid AND m.ts >= :since
    """
)


# Накопичувальні параметри: для них змістовна сума за період, а не середнє за інтервал
# вимірювання. Сума обчислюється для кожного датчика і усереднюється по датчиках поля.
CUMULATIVE = {"precipitation"}
CUMULATIVE_NOTE = (
    "min, max, avg - значення за один інтервал вимірювання; "
    "total - сума за добу (за 24 год), середнє по датчиках поля; "
    "total = 0 означає відсутність опадів"
)


def _r(x: float | None) -> float | None:
    return None if x is None else round(float(x), 2)


async def build_context(
    session: AsyncSession,
    field: Field,
    *,
    window_days: int,
    forecast: dict[str, Any] | None,
    trigger_alert: Alert | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    start = (now - timedelta(days=window_days)).replace(hour=0, minute=0, second=0, microsecond=0)
    since = now - timedelta(hours=24)

    parameters: dict[str, dict[str, Any]] = {}
    for r in await session.execute(_DAILY, {"fid": field.id, "start": start}):
        entry = parameters.setdefault(r.parameter, {"unit": r.unit, "daily": []})
        day = {
            "date": r.bucket.date().isoformat(),
            "min": _r(r.min),
            "max": _r(r.max),
            "avg": _r(r.avg),
            "n": int(r.n),
        }
        if r.parameter in CUMULATIVE:
            day["total"] = _r(r.total)
            entry["note"] = CUMULATIVE_NOTE
        entry["daily"].append(day)
    for r in await session.execute(_LAST_24H, {"fid": field.id, "since": since}):
        entry = parameters.setdefault(r.parameter, {"unit": None, "daily": []})
        entry["last_24h"] = {"min": _r(r.min), "max": _r(r.max), "avg": _r(r.avg), "n": int(r.n)}
        if r.parameter in CUMULATIVE:
            entry["last_24h"]["total"] = _r(r.total)
            entry["note"] = CUMULATIVE_NOTE

    quality = (await session.execute(_QUALITY, {"fid": field.id, "since": since})).one()
    alerts = await session.scalars(
        select(Alert)
        .where(Alert.field_id == field.id, Alert.status == AlertStatus.ACTIVE)
        .order_by(Alert.started_at.desc())
        .limit(20)
    )

    return {
        "generated_at": now.isoformat(),
        "window_days": window_days,
        "field": {
            "name": field.name,
            "crop": field.crop.name if field.crop else None,
            "area_ha": field.area_ha,
            "latitude": field.latitude,
            "longitude": field.longitude,
        },
        "trigger_alert": None
        if trigger_alert is None
        else {
            "severity": trigger_alert.severity.value,
            "message": trigger_alert.message,
            "started_at": trigger_alert.started_at.isoformat(),
        },
        "parameters": parameters,
        "active_alerts": [
            {
                "kind": a.kind.value,
                "severity": a.severity.value,
                "message": a.message,
                "started_at": a.started_at.isoformat(),
            }
            for a in alerts
        ],
        "data_quality_24h": {
            "measurements": quality.total,
            "suspect_share": round(quality.suspect / quality.total, 3) if quality.total else None,
        },
        "forecast": forecast,
    }

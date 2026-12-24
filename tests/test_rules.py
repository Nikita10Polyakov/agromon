"""Функціональні тести правил і сповіщень (ФВ.6, ФВ.7)."""

from datetime import datetime, timedelta

import httpx
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from agromon.config import Settings
from agromon.recommendations.models import Recommendation
from agromon.rules.engine import check_missing_data, evaluate_rules
from agromon.rules.models import Alert, AlertKind, AlertStatus
from tests.conftest import batch, series

TEMP = "F1-N1-air_temperature"
TEMP2 = "F1-N2-air_temperature"
# правило «Заморозок»: air_temperature < -2 протягом 30 хв, critical


async def _alerts(session: AsyncSession, kind: AlertKind = AlertKind.THRESHOLD) -> list[Alert]:
    session.expire_all()
    return list(await session.scalars(select(Alert).where(Alert.kind == kind).order_by(Alert.id)))


async def test_rule_fires_only_when_condition_held_for_duration(
    client: httpx.AsyncClient, auth: dict[str, str], session: AsyncSession, now: datetime
) -> None:
    # мороз 30 хв, але на межі вікна (t* - 30 хв) ще було тепло: τ не витримано
    await client.post(
        "/api/v1/telemetry",
        headers=auth,
        json=batch(series(TEMP, now - timedelta(minutes=20), [1.0, -3.0, -3.5, -3.6])),
    )
    assert await _alerts(session) == []
    # ще 20 хв морозу: умова утримується протягом усього τ
    await client.post(
        "/api/v1/telemetry", headers=auth, json=batch(series(TEMP, now, [-3.2, -3.8]))
    )
    [alert] = await _alerts(session)
    assert alert.status is AlertStatus.ACTIVE and alert.last_value == -3.8
    assert "Заморозок" in alert.message


async def test_first_point_after_gap_does_not_fire(
    client: httpx.AsyncClient, auth: dict[str, str], session: AsyncSession, now: datetime
) -> None:
    await client.post("/api/v1/telemetry", headers=auth, json=batch([(TEMP, now, -5.0)]))
    assert await _alerts(session) == []


async def test_spike_inside_window_prevents_alert(
    client: httpx.AsyncClient, auth: dict[str, str], session: AsyncSession, now: datetime
) -> None:
    await client.post(
        "/api/v1/telemetry",
        headers=auth,
        json=batch(series(TEMP, now, [-3.0, -3.0, 0.5, -3.0, -3.0])),
    )
    assert await _alerts(session) == []


async def test_repeated_evaluation_does_not_duplicate_alert(
    client: httpx.AsyncClient,
    auth: dict[str, str],
    session: AsyncSession,
    settings: Settings,
    now: datetime,
) -> None:
    await client.post(
        "/api/v1/telemetry",
        headers=auth,
        json=batch(series(TEMP, now, [-3.0, -3.1, -3.2, -3.3, -3.4])),
    )
    for _ in range(3):
        await evaluate_rules(session, settings, now=now)
    assert len(await _alerts(session)) == 1


async def test_alert_resolves_when_condition_stops(
    client: httpx.AsyncClient,
    auth: dict[str, str],
    session: AsyncSession,
    settings: Settings,
    now: datetime,
) -> None:
    t0 = now - timedelta(hours=3)
    values = [-3.0, -3.1, -3.2, -3.3, 2.0, 2.5] + [-3.0] * 5
    await client.post(
        "/api/v1/telemetry",
        headers=auth,
        json=batch(series(TEMP, t0 + timedelta(minutes=100), values)),
    )

    async def at(minutes: int) -> None:
        # оцінювання «в минулому»: лише вимірювання до t0 + minutes
        await session.execute(
            text("UPDATE measurements SET is_valid = (ts <= :t)"),
            {"t": t0 + timedelta(minutes=minutes)},
        )
        await session.commit()
        await evaluate_rules(session, settings, now=t0 + timedelta(minutes=minutes))

    await at(30)
    assert [a.status for a in await _alerts(session)] == [AlertStatus.ACTIVE]
    await at(40)
    [alert] = await _alerts(session)
    assert alert.status is AlertStatus.RESOLVED and alert.resolved_at is not None
    await at(100)  # новий епізод - нове сповіщення
    alerts = await _alerts(session)
    assert [a.status for a in alerts] == [AlertStatus.RESOLVED, AlertStatus.ACTIVE]


async def test_critical_alerts_enqueue_single_recommendation_per_field(
    client: httpx.AsyncClient, auth: dict[str, str], session: AsyncSession, now: datetime
) -> None:
    items = series(TEMP, now, [-3.0] * 4) + series(TEMP2, now, [-4.0] * 4)
    await client.post("/api/v1/telemetry", headers=auth, json=batch(items))
    assert len(await _alerts(session)) == 2
    recs = await session.scalar(select(func.count()).select_from(Recommendation))
    assert recs == 1, "кілька критичних сповіщень по полю - одна заявка"


async def test_rule_scope_by_crop(
    client: httpx.AsyncClient, auth: dict[str, str], session: AsyncSession, now: datetime
) -> None:
    # «Тривале зволоження листа» лише для пшениці (поле 1), поле 2 - соняшник
    for field in (1, 2):
        await client.post(
            "/api/v1/telemetry",
            headers=auth,
            json=batch(series(f"F{field}-N1-leaf_wetness", now, [95.0] * 40)),
        )
    [alert] = await _alerts(session)
    assert alert.field_id == 1


async def test_no_data_alert_opens_and_resolves(
    client: httpx.AsyncClient,
    auth: dict[str, str],
    session: AsyncSession,
    settings: Settings,
    now: datetime,
) -> None:
    await session.execute(
        text("UPDATE sensors SET created_at = :t"), {"t": now - timedelta(hours=2)}
    )
    await session.execute(text("UPDATE sensors SET last_seen_at = :t"), {"t": now})
    await session.execute(
        text("UPDATE sensors SET last_seen_at = :t WHERE code = :c"),
        {"t": now - timedelta(minutes=45), "c": TEMP},
    )
    await session.commit()

    report = await check_missing_data(session, settings, now=now)
    assert len(report.created) == 1
    again = await check_missing_data(session, settings, now=now)
    assert again.created == [], "повторна перевірка не дублює сповіщення"

    await client.post("/api/v1/telemetry", headers=auth, json=batch([(TEMP, now, 5.0)]))
    resolved = await check_missing_data(session, settings, now=now + timedelta(seconds=1))
    assert resolved.resolved == report.created


async def test_rules_crud(client: httpx.AsyncClient) -> None:
    body = {
        "name": "Посуха",
        "parameter_code": "soil_moisture",
        "operator": "<",
        "threshold": 12,
        "duration_minutes": 60,
        "severity": "warning",
        "field_id": 2,
    }
    created = await client.post("/api/v1/rules", json=body)
    assert created.status_code == 201
    rule_id = created.json()["id"]
    patched = await client.patch(f"/api/v1/rules/{rule_id}", json={"threshold": 10})
    assert patched.json()["threshold"] == 10
    both = {**body, "crop_id": 1}
    assert (await client.post("/api/v1/rules", json=both)).status_code == 422
    bad_param = {**body, "parameter_code": "nope"}
    assert (await client.post("/api/v1/rules", json=bad_param)).status_code == 409
    assert (await client.delete(f"/api/v1/rules/{rule_id}")).status_code == 204
    assert (await client.get(f"/api/v1/rules/{rule_id}")).status_code == 404


async def test_alerts_endpoint_filters(
    client: httpx.AsyncClient, auth: dict[str, str], now: datetime
) -> None:
    await client.post("/api/v1/telemetry", headers=auth, json=batch(series(TEMP, now, [-3.0] * 4)))
    active = (await client.get("/api/v1/alerts", params={"status": "active", "field_id": 1})).json()
    assert len(active) == 1 and active[0]["severity"] == "critical"
    assert (await client.get("/api/v1/alerts", params={"field_id": 2})).json() == []

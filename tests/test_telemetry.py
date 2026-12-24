"""Функціональні тести приймання телеметрії, агрегації та вибірок (ФВ.2-ФВ.5)."""

from datetime import datetime, timedelta

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import batch

S_TEMP = "F1-N1-air_temperature"
S_HUM = "F1-N1-soil_moisture"


async def test_requires_api_key(client: httpx.AsyncClient, now: datetime) -> None:
    resp = await client.post("/api/v1/telemetry", json=batch([(S_TEMP, now, 1.0)]))
    assert resp.status_code == 401
    resp = await client.post(
        "/api/v1/telemetry", json=batch([(S_TEMP, now, 1.0)]), headers={"X-API-Key": "wrong"}
    )
    assert resp.status_code == 401


async def test_batch_is_stored_and_idempotent(
    client: httpx.AsyncClient, auth: dict[str, str], session: AsyncSession, now: datetime
) -> None:
    body = batch([(S_TEMP, now - timedelta(minutes=10 * i), 10.0 + i) for i in range(6)])
    first = (await client.post("/api/v1/telemetry", json=body, headers=auth)).json()
    assert first == {"received": 6, "stored": 6, "duplicates": 0, "suspect": 0, "rejected": []}

    again = (await client.post("/api/v1/telemetry", json=body, headers=auth)).json()
    assert again["stored"] == 0 and again["duplicates"] == 6

    total = await session.scalar(text("SELECT sum(count) FROM measurements_daily"))
    assert total == 6, "повторне надсилання не змінює агрегати"


async def test_duplicates_inside_batch(
    client: httpx.AsyncClient, auth: dict[str, str], now: datetime
) -> None:
    body = batch([(S_TEMP, now, 1.0), (S_TEMP, now, 1.0)])
    result = (await client.post("/api/v1/telemetry", json=body, headers=auth)).json()
    assert result["stored"] == 1 and result["duplicates"] == 1


async def test_suspect_values_are_flagged_and_excluded_from_aggregates(
    client: httpx.AsyncClient, auth: dict[str, str], session: AsyncSession, now: datetime
) -> None:
    body = batch(
        [
            (S_HUM, now - timedelta(minutes=20), 30.0),
            (S_HUM, now - timedelta(minutes=10), 150.0),  # поза фізичним діапазоном
            (S_HUM, now + timedelta(hours=2), 31.0),
        ]
    )  # мітка часу з майбутнього
    result = (await client.post("/api/v1/telemetry", json=body, headers=auth)).json()
    assert result["stored"] == 3 and result["suspect"] == 2
    flags = (
        await session.execute(text("SELECT value, is_valid FROM measurements ORDER BY ts"))
    ).all()
    assert [f.is_valid for f in flags] == [True, False, False]
    agg = (
        await session.execute(
            text("SELECT sum(count) AS n, max(max_value) AS mx FROM measurements_hourly")
        )
    ).one()
    assert agg.n == 1 and agg.mx == 30.0


async def test_unknown_sensor_rejected_rest_accepted(
    client: httpx.AsyncClient, auth: dict[str, str], now: datetime
) -> None:
    body = batch([(S_TEMP, now, 5.0), ("no-such-sensor", now, 1.0)])
    result = (await client.post("/api/v1/telemetry", json=body, headers=auth)).json()
    assert result["stored"] == 1
    assert result["rejected"] == [
        {"index": 1, "sensor": "no-such-sensor", "reason": "unknown_sensor"}
    ]


async def test_validation_errors(client: httpx.AsyncClient, auth: dict[str, str]) -> None:
    naive = {"measurements": [{"sensor": S_TEMP, "ts": "2026-06-01T10:00:00", "value": 1}]}
    assert (await client.post("/api/v1/telemetry", json=naive, headers=auth)).status_code == 422
    nan = {"measurements": [{"sensor": S_TEMP, "ts": "2026-06-01T10:00:00Z", "value": "NaN"}]}
    assert (await client.post("/api/v1/telemetry", json=nan, headers=auth)).status_code == 422
    empty: dict[str, list[object]] = {"measurements": []}
    assert (await client.post("/api/v1/telemetry", json=empty, headers=auth)).status_code == 422


async def test_batch_size_limit(
    client: httpx.AsyncClient, auth: dict[str, str], now: datetime
) -> None:
    client_app = client._transport.app  # type: ignore[attr-defined]
    client_app.state.settings = client_app.state.settings.model_copy(update={"max_batch_size": 3})
    body = batch([(S_TEMP, now - timedelta(minutes=i), 1.0) for i in range(4)])
    assert (await client.post("/api/v1/telemetry", json=body, headers=auth)).status_code == 413


async def test_hourly_and_daily_aggregates(
    client: httpx.AsyncClient, auth: dict[str, str], session: AsyncSession
) -> None:
    hour = datetime.fromisoformat("2026-06-01T10:00:00+00:00")
    values = [10.0, 12.0, 14.0, 16.0, 18.0, 20.0]
    first = batch([(S_TEMP, hour + timedelta(minutes=10 * i), v) for i, v in enumerate(values[:3])])
    second = batch(
        [(S_TEMP, hour + timedelta(minutes=10 * (i + 3)), v) for i, v in enumerate(values[3:])]
    )
    await client.post("/api/v1/telemetry", json=first, headers=auth)
    await client.post("/api/v1/telemetry", json=second, headers=auth)

    resp = await client.get(
        "/api/v1/sensors/1/series",
        params={"from": "2026-06-01T00:00:00Z", "to": "2026-06-02T00:00:00Z", "step": "hour"},
    )
    [point] = resp.json()["points"]
    assert point["bucket"].startswith("2026-06-01T10:00:00")
    assert (point["min"], point["max"], point["avg"], point["count"]) == (10.0, 20.0, 15.0, 6)

    day = (
        await client.get(
            "/api/v1/sensors/1/series",
            params={"from": "2026-06-01T00:00:00Z", "to": "2026-06-02T00:00:00Z", "step": "day"},
        )
    ).json()
    assert day["points"][0]["count"] == 6

    raw = (
        await client.get(
            "/api/v1/sensors/1/series",
            params={"from": "2026-06-01T10:00:00Z", "to": "2026-06-01T10:30:00Z", "step": "raw"},
        )
    ).json()
    assert [p["value"] for p in raw["points"]] == [10.0, 12.0, 14.0]


async def test_field_series_is_weighted_across_sensors(
    client: httpx.AsyncClient, auth: dict[str, str]
) -> None:
    t = datetime.fromisoformat("2026-06-01T10:00:00+00:00")
    # вузол 1: два вимірювання по 10; вузол 2: одне вимірювання 40 -> (10+10+40)/3 = 20
    body = batch(
        [
            ("F1-N1-air_temperature", t, 10.0),
            ("F1-N1-air_temperature", t + timedelta(minutes=10), 10.0),
            ("F1-N2-air_temperature", t, 40.0),
        ]
    )
    await client.post("/api/v1/telemetry", json=body, headers=auth)
    resp = await client.get(
        "/api/v1/fields/1/series",
        params={
            "parameter": "air_temperature",
            "from": "2026-06-01T00:00:00Z",
            "to": "2026-06-02T00:00:00Z",
            "step": "hour",
        },
    )
    [p] = resp.json()["points"]
    assert p["avg"] == 20.0 and p["min"] == 10.0 and p["max"] == 40.0 and p["count"] == 3


async def test_field_state_returns_latest_values(
    client: httpx.AsyncClient, auth: dict[str, str], now: datetime
) -> None:
    body = batch([(S_TEMP, now - timedelta(minutes=10), 5.0), (S_TEMP, now, 6.0)])
    await client.post("/api/v1/telemetry", json=body, headers=auth)
    state = (await client.get("/api/v1/fields/1/state")).json()
    assert len(state) == 4 * 8
    temp = next(s for s in state if s["sensor_code"] == S_TEMP)
    assert temp["value"] == 6.0 and temp["is_valid"] is True and temp["last_seen_at"]


async def test_range_limits(client: httpx.AsyncClient) -> None:
    resp = await client.get(
        "/api/v1/sensors/1/series",
        params={"from": "2026-01-01T00:00:00Z", "to": "2026-06-01T00:00:00Z", "step": "raw"},
    )
    assert resp.status_code == 422
    resp = await client.get("/api/v1/sensors/999/series", params={"from": "2026-01-01T00:00:00Z"})
    assert resp.status_code == 404


async def test_catalog_endpoints(client: httpx.AsyncClient) -> None:
    fields = (await client.get("/api/v1/fields")).json()
    assert [f["name"] for f in fields] == ["Поле 1", "Поле 2"]
    detail = (await client.get("/api/v1/fields/1")).json()
    assert len(detail["nodes"]) == 4 and len(detail["nodes"][0]["sensors"]) == 8
    created = await client.post("/api/v1/stations", json={"name": "station-x"})
    assert created.status_code == 201 and len(created.json()["api_key"]) > 20
    dup = await client.post("/api/v1/crops", json={"name": "Соняшник"})
    assert dup.status_code == 409
    bad = await client.post(
        "/api/v1/parameters",
        json={"code": "x", "name": "x", "unit": "x", "valid_min": 5, "valid_max": 1},
    )
    assert bad.status_code == 422

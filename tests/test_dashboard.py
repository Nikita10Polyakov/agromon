"""Демонстраційна панель агронома: сторінки формуються з даних системи."""

from datetime import datetime, timedelta

import httpx

from tests.conftest import batch

S_TEMP = "F1-N1-air_temperature"


async def test_root_redirects_to_first_field(client: httpx.AsyncClient) -> None:
    resp = await client.get("/", follow_redirects=True)
    assert resp.status_code == 200
    assert str(resp.url).endswith("/ui/fields/1")
    assert "Поле 1" in resp.text and "Поле 2" in resp.text


async def test_field_page_shows_state_and_alerts(
    client: httpx.AsyncClient, auth: dict[str, str], now: datetime
) -> None:
    body = batch([(S_TEMP, now - timedelta(minutes=10), 5.0), (S_TEMP, now, 6.5)])
    await client.post("/api/v1/telemetry", json=body, headers=auth)
    page = await client.get("/ui/fields/1")
    assert page.status_code == 200
    assert "Температура повітря" in page.text and "6.5" in page.text
    assert "Критичних станів не виявлено" in page.text
    assert 'id="hero-sens">1/4' in page.text
    assert "/static/chart.umd.min.js" in page.text
    assert (await client.get("/static/chart.umd.min.js")).status_code == 200


async def test_unknown_field_page_404(client: httpx.AsyncClient) -> None:
    assert (await client.get("/ui/fields/999")).status_code == 404


async def test_stale_sensor_is_not_counted_as_working(
    client: httpx.AsyncClient, auth: dict[str, str], now: datetime
) -> None:
    # валідне, але давнє вимірювання: датчик не вважається робочим
    body = batch([(S_TEMP, now - timedelta(hours=2), 5.0)])
    await client.post("/api/v1/telemetry", json=body, headers=auth)
    page = await client.get("/ui/fields/1")
    assert 'id="hero-sens">0/4' in page.text
    assert "за останні 30 хв" in page.text

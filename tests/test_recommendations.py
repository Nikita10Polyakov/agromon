"""Функціональні тести формування рекомендацій та інтеграцій (ФВ.8, ФВ.9, НФВ.2)."""

import json
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import httpx
import pytest
import respx
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from agromon.config import Settings
from agromon.db import Database
from agromon.integrations.container import Integrations, build_integrations
from agromon.recommendations.models import Recommendation, RecommendationStatus
from agromon.recommendations.service import process_pending
from tests.conftest import batch, series

WEATHER_URL = "https://api.open-meteo.com/v1/forecast"
LLM_URL = "https://llm.test/v1/chat/completions"

FORECAST = {
    "current": {
        "temperature_2m": -1.5,
        "relative_humidity_2m": 88,
        "precipitation": 0,
        "wind_speed_10m": 3.2,
    },
    "daily_units": {"temperature_2m_min": "°C", "precipitation_sum": "mm"},
    "daily": {
        "time": ["2026-11-12", "2026-11-13"],
        "temperature_2m_min": [-4.1, -2.0],
        "temperature_2m_max": [3.0, 5.2],
        "precipitation_sum": [0.0, 1.2],
    },
}

LLM_CONTENT = {
    "summary": "Заморозок на полі 1.",
    "risk_level": "high",
    "actions": [
        {
            "action": "Оглянути посіви після заморозку",
            "urgency": "within_24h",
            "rationale": "Температура повітря -3.4 °C протягом понад 30 хв",
        }
    ],
    "monitoring": "Мінімальна температура в наступні дві ночі",
    "data_limitations": "Немає",
}


def llm_reply(content: dict[str, Any] | str) -> httpx.Response:
    text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    return httpx.Response(
        200,
        json={
            "model": "gpt-test",
            "choices": [{"message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": 812, "completion_tokens": 164},
        },
    )


@pytest.fixture
async def integrations(settings: Settings) -> AsyncIterator[Integrations]:
    s = settings.model_copy(
        update={
            "llm_provider": "openai",
            "llm_base_url": "https://llm.test/v1",
            "llm_api_key": SecretStr("sk-test"),
        }
    )
    built = build_integrations(s)
    yield built
    await built.aclose()


async def _request(client: httpx.AsyncClient, field_id: int = 1) -> int:
    resp = await client.post(f"/api/v1/fields/{field_id}/recommendations")
    assert resp.status_code == 202 and resp.json()["status"] == "pending"
    return int(resp.json()["id"])


async def _get(session: AsyncSession, rec_id: int) -> Recommendation:
    session.expire_all()
    rec = await session.get(Recommendation, rec_id)
    assert rec is not None
    return rec


@respx.mock
async def test_manual_recommendation_full_cycle(
    client: httpx.AsyncClient,
    auth: dict[str, str],
    session: AsyncSession,
    db: Database,
    settings: Settings,
    integrations: Integrations,
    now: datetime,
) -> None:
    weather = respx.get(WEATHER_URL).mock(return_value=httpx.Response(200, json=FORECAST))
    llm = respx.post(LLM_URL).mock(return_value=llm_reply(LLM_CONTENT))
    await client.post(
        "/api/v1/telemetry",
        headers=auth,
        json=batch(series("F1-N1-air_temperature", now, [-3.0, -3.2, -3.4, -3.4])),
    )
    # опади двох вузлів: сума за період по кожному датчику 2,0 і 1,0 мм -> 1,5 мм по полю
    await client.post(
        "/api/v1/telemetry",
        headers=auth,
        json=batch(
            series("F1-N1-precipitation", now, [0.5, 0.5, 0.0, 1.0])
            + series("F1-N2-precipitation", now, [0.0, 0.0, 0.5, 0.5])
        ),
    )
    rec_id = await _request(client)

    assert await process_pending(db, integrations, settings) >= 1
    rec = await _get(session, rec_id)
    assert rec.status is RecommendationStatus.COMPLETED
    assert rec.response == LLM_CONTENT
    assert (rec.model, rec.prompt_tokens, rec.completion_tokens) == ("gpt-test", 812, 164)

    # контекст C(f): культура, агрегати, активні сповіщення, прогноз
    ctx = rec.context
    assert ctx is not None
    assert ctx["field"]["crop"] == "Пшениця озима"
    assert ctx["parameters"]["air_temperature"]["last_24h"]["min"] == -3.4
    rain = ctx["parameters"]["precipitation"]
    assert rain["last_24h"]["total"] == 1.5
    assert sum(d["total"] for d in rain["daily"]) == 1.5
    assert "total" not in ctx["parameters"]["air_temperature"]["last_24h"]
    assert any("Заморозок" in a["message"] for a in ctx["active_alerts"])
    assert ctx["forecast"]["daily"][0]["temperature_2m_min"] == -4.1

    # запит до моделі - строгий режим структурованої відповіді
    sent = json.loads(llm.calls.last.request.content)
    assert sent["response_format"]["json_schema"]["strict"] is True
    assert llm.calls.last.request.headers["Authorization"] == "Bearer sk-test"
    assert weather.calls.last.request.url.params["daily"].startswith("temperature_2m_max")

    latest = (await client.get("/api/v1/fields/1/recommendations/latest")).json()
    assert latest["id"] == rec_id and latest["response"]["risk_level"] == "high"


@respx.mock
async def test_weather_is_cached(
    client: httpx.AsyncClient, db: Database, settings: Settings, integrations: Integrations
) -> None:
    weather = respx.get(WEATHER_URL).mock(return_value=httpx.Response(200, json=FORECAST))
    respx.post(LLM_URL).mock(return_value=llm_reply(LLM_CONTENT))
    await _request(client)
    await process_pending(db, integrations, settings)
    await _request(client)
    await process_pending(db, integrations, settings)
    assert weather.call_count == 1


@respx.mock
async def test_weather_outage_does_not_block_recommendation(
    client: httpx.AsyncClient,
    session: AsyncSession,
    db: Database,
    settings: Settings,
    integrations: Integrations,
) -> None:
    respx.get(WEATHER_URL).mock(return_value=httpx.Response(503))
    respx.post(LLM_URL).mock(return_value=llm_reply(LLM_CONTENT))
    rec_id = await _request(client)
    await process_pending(db, integrations, settings)
    rec = await _get(session, rec_id)
    assert rec.status is RecommendationStatus.COMPLETED
    assert rec.context is not None and rec.context["forecast"] is None


@respx.mock
async def test_invalid_model_output_fails_without_storing_response(
    client: httpx.AsyncClient,
    session: AsyncSession,
    db: Database,
    settings: Settings,
    integrations: Integrations,
) -> None:
    respx.get(WEATHER_URL).mock(return_value=httpx.Response(200, json=FORECAST))
    respx.post(LLM_URL).mock(return_value=llm_reply({"summary": "без обов'язкових полів"}))
    rec_id = await _request(client)
    await process_pending(db, integrations, settings)
    rec = await _get(session, rec_id)
    assert rec.status is RecommendationStatus.FAILED
    assert rec.response is None and rec.error and "invalid structured response" in rec.error


@respx.mock
async def test_llm_outage_retried_then_marked_failed(
    client: httpx.AsyncClient,
    session: AsyncSession,
    db: Database,
    settings: Settings,
    integrations: Integrations,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr("agromon.integrations.resilience.asyncio.sleep", no_sleep)
    respx.get(WEATHER_URL).mock(return_value=httpx.Response(200, json=FORECAST))
    llm = respx.post(LLM_URL).mock(return_value=httpx.Response(500, text="overloaded"))
    rec_id = await _request(client)
    for _ in range(3):
        await process_pending(db, integrations, settings)
    rec = await _get(session, rec_id)
    # кожна обробка - 2 спроби звернення (retry_attempts=2); після 3 невдалих
    # обробок заявка позначається як failed: 6 викликів сервісу
    assert rec.status is RecommendationStatus.FAILED and rec.attempts == 3
    assert llm.call_count == 6
    assert rec.error and "HTTP 500" in rec.error


@respx.mock
async def test_open_breaker_keeps_request_pending(
    client: httpx.AsyncClient,
    session: AsyncSession,
    db: Database,
    settings: Settings,
    integrations: Integrations,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    respx.get(WEATHER_URL).mock(return_value=httpx.Response(200, json=FORECAST))
    llm = respx.post(LLM_URL).mock(return_value=llm_reply(LLM_CONTENT))
    breaker = integrations.llm._breaker  # type: ignore[attr-defined]
    for _ in range(settings.breaker_failure_threshold):
        breaker.on_failure()
    rec_id = await _request(client)
    await process_pending(db, integrations, settings)
    rec = await _get(session, rec_id)
    assert rec.status is RecommendationStatus.PENDING and rec.attempts == 0
    assert llm.call_count == 0


async def test_fake_provider_without_api_key(
    client: httpx.AsyncClient,
    auth: dict[str, str],
    session: AsyncSession,
    db: Database,
    settings: Settings,
    now: datetime,
) -> None:
    fake = build_integrations(settings)
    with respx.mock:
        respx.get(WEATHER_URL).mock(return_value=httpx.Response(200, json=FORECAST))
        await client.post(
            "/api/v1/telemetry",
            headers=auth,
            json=batch(series("F1-N1-air_temperature", now, [-3.0, -3.2, -3.4, -3.4])),
        )
        await process_pending(db, fake, settings)  # заявка від критичного сповіщення
    await fake.aclose()
    latest = (await client.get("/api/v1/fields/1/recommendations")).json()
    assert latest[0]["trigger"] == "alert" and latest[0]["status"] == "completed"
    assert latest[0]["response"]["risk_level"] == "high"


async def test_unknown_field_404(client: httpx.AsyncClient) -> None:
    assert (await client.post("/api/v1/fields/999/recommendations")).status_code == 404
    assert (await client.get("/api/v1/fields/1/recommendations/latest")).status_code == 404

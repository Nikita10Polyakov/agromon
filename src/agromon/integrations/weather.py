"""Інтеграція з метеорологічним сервісом Open-Meteo з кешуванням (ФВ.8).

Відповідь кешується в таблиці weather_cache за округленими до 0,01° координатами
(≈1 км), тому сусідні поля та повторні запити не звертаються до сервісу повторно.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import httpx
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from agromon.config import Settings
from agromon.integrations.models import WeatherCache
from agromon.integrations.resilience import CircuitBreaker, call_with_retry, check_response

log = logging.getLogger(__name__)

DAILY_VARIABLES = (
    "temperature_2m_max",
    "temperature_2m_min",
    "precipitation_sum",
    "precipitation_probability_max",
    "wind_speed_10m_max",
    "et0_fao_evapotranspiration",
)
CURRENT_VARIABLES = ("temperature_2m", "relative_humidity_2m", "precipitation", "wind_speed_10m")


class WeatherProvider(Protocol):
    async def forecast(self, lat: float, lon: float) -> dict[str, Any]: ...


class OpenMeteoProvider:
    name = "open-meteo"

    def __init__(
        self, client: httpx.AsyncClient, settings: Settings, breaker: CircuitBreaker
    ) -> None:
        self._client = client
        self._settings = settings
        self._breaker = breaker

    async def forecast(self, lat: float, lon: float) -> dict[str, Any]:
        params: dict[str, str | float | int] = {
            "latitude": lat,
            "longitude": lon,
            "daily": ",".join(DAILY_VARIABLES),
            "current": ",".join(CURRENT_VARIABLES),
            "timezone": "UTC",
            "forecast_days": self._settings.weather_forecast_days,
        }

        async def _call() -> dict[str, Any]:
            resp = await self._client.get(self._settings.weather_base_url, params=params)
            check_response(self.name, resp)
            data: dict[str, Any] = resp.json()
            return data

        return await call_with_retry(
            self.name, _call, attempts=self._settings.retry_attempts, breaker=self._breaker
        )


def summarize_forecast(raw: dict[str, Any]) -> dict[str, Any]:
    """Стисле подання прогнозу F(f) для контексту запиту (формула (2.7))."""
    daily = raw.get("daily") or {}
    units = raw.get("daily_units") or {}
    days = []
    for i, day in enumerate(daily.get("time", [])):
        days.append({"date": day, **{v: daily[v][i] for v in DAILY_VARIABLES if v in daily}})
    return {
        "current": raw.get("current"),
        "daily": days,
        "units": {v: units[v] for v in DAILY_VARIABLES if v in units},
    }


class WeatherService:
    def __init__(self, provider: WeatherProvider, ttl: timedelta) -> None:
        self._provider = provider
        self._ttl = ttl

    async def forecast(
        self, session: AsyncSession, lat: float, lon: float, now: datetime | None = None
    ) -> dict[str, Any]:
        now = now or datetime.now(UTC)
        key_lat, key_lon = round(lat, 2), round(lon, 2)
        cached = await session.get(WeatherCache, (key_lat, key_lon))
        if cached is not None and now - cached.fetched_at < self._ttl:
            return cached.payload
        payload = summarize_forecast(await self._provider.forecast(key_lat, key_lon))
        await session.execute(
            insert(WeatherCache)
            .values(lat=key_lat, lon=key_lon, fetched_at=now, payload=payload)
            .on_conflict_do_update(
                index_elements=["lat", "lon"], set_={"fetched_at": now, "payload": payload}
            )
        )
        return payload

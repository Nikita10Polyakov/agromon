"""Збирання адаптерів зовнішніх сервісів відповідно до конфігурації."""

from dataclasses import dataclass
from datetime import timedelta

import httpx

from agromon.config import Settings
from agromon.integrations.llm import FakeProvider, LLMProvider, OpenAIProvider
from agromon.integrations.resilience import CircuitBreaker
from agromon.integrations.weather import OpenMeteoProvider, WeatherService


@dataclass
class Integrations:
    http: httpx.AsyncClient
    weather: WeatherService
    llm: LLMProvider

    async def aclose(self) -> None:
        await self.http.aclose()


def build_integrations(settings: Settings, http: httpx.AsyncClient | None = None) -> Integrations:
    client = http or httpx.AsyncClient(timeout=httpx.Timeout(settings.http_timeout_seconds))

    def breaker(name: str) -> CircuitBreaker:
        return CircuitBreaker(
            name, settings.breaker_failure_threshold, settings.breaker_reset_seconds
        )

    weather = WeatherService(
        OpenMeteoProvider(client, settings, breaker("open-meteo")),
        ttl=timedelta(minutes=settings.weather_cache_ttl_minutes),
    )
    llm: LLMProvider
    if settings.llm_provider == "openai":
        if not settings.llm_api_key.get_secret_value():
            raise ValueError("AGROMON_LLM_API_KEY is required for llm_provider=openai")
        llm = OpenAIProvider(client, settings, breaker("openai"))
    else:
        llm = FakeProvider()
    return Integrations(http=client, weather=weather, llm=llm)

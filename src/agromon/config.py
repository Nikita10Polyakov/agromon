"""Конфігурація застосунку через змінні середовища (НФВ.5, НФВ.6)."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AGROMON_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://agromon:agromon@localhost:5432/agromon"
    log_level: str = "INFO"

    # Приймання телеметрії
    max_batch_size: int = Field(default=5000, ge=1)
    # Допустиме розходження годинників джерела і сервера, δ у формулі (2.2)
    clock_skew_seconds: int = Field(default=300, ge=0)

    # Правила і сповіщення
    rules_interval_seconds: int = Field(default=60, ge=5)
    # Δ_max у формулі (2.6)
    no_data_timeout_minutes: int = Field(default=30, ge=1)
    # не частіше однієї автоматичної рекомендації для поля за цей час
    recommendation_cooldown_minutes: int = Field(default=60, ge=0)

    # Зовнішні сервіси: спільні параметри стійкості (НФВ.2)
    http_timeout_seconds: float = 20.0
    retry_attempts: int = Field(default=3, ge=1)
    breaker_failure_threshold: int = Field(default=5, ge=1)
    breaker_reset_seconds: int = Field(default=60, ge=1)

    # Метеосервіс
    weather_base_url: str = "https://api.open-meteo.com/v1/forecast"
    weather_cache_ttl_minutes: int = Field(default=60, ge=1)
    weather_forecast_days: int = Field(default=3, ge=1, le=16)

    # Сервіс генеративного ШІ
    llm_provider: Literal["openai", "fake"] = "fake"
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: SecretStr = SecretStr("")
    llm_model: str = "gpt-4o-mini"
    llm_max_output_tokens: int = 1200
    llm_temperature: float = 0.2
    # Вікно W у формулі (2.7), діб
    context_window_days: int = Field(default=7, ge=1, le=60)
    recommendations_poll_seconds: int = Field(default=5, ge=1)


@lru_cache
def get_settings() -> Settings:
    return Settings()

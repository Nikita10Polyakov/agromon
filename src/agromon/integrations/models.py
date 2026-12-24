"""Кеш відповідей метеосервісу (ФВ.8)."""

from datetime import datetime
from typing import Any

from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from agromon.db import Base


class WeatherCache(Base):
    """Відповідь метеосервісу за округленими координатами поля."""

    __tablename__ = "weather_cache"

    lat: Mapped[float] = mapped_column(primary_key=True)
    lon: Mapped[float] = mapped_column(primary_key=True)
    fetched_at: Mapped[datetime]
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)

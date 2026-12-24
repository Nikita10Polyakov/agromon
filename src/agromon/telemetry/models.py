"""Часові ряди: первинні вимірювання та попередньо агреговані показники (ФВ.4).

Таблиця measurements у базі секціонована за часом (див. міграцію 0001),
для ORM це звичайна таблиця.
"""

from datetime import datetime

from sqlalchemy import BigInteger, Boolean, Double, ForeignKey, Integer
from sqlalchemy.orm import Mapped, mapped_column

from agromon.db import Base


class Measurement(Base):
    """Вимірювання m = (s, p, t, v, q), формула (2.1); p визначається датчиком."""

    __tablename__ = "measurements"

    sensor_id: Mapped[int] = mapped_column(Integer, ForeignKey("sensors.id"), primary_key=True)
    ts: Mapped[datetime] = mapped_column(primary_key=True)
    value: Mapped[float] = mapped_column(Double)
    is_valid: Mapped[bool] = mapped_column(Boolean)
    received_at: Mapped[datetime]


class _Aggregate:
    """Агрегат A_k(s), формула (2.4). Середнє = sum_value / count."""

    sensor_id: Mapped[int] = mapped_column(Integer, ForeignKey("sensors.id"), primary_key=True)
    bucket: Mapped[datetime] = mapped_column(primary_key=True)
    min_value: Mapped[float] = mapped_column(Double)
    max_value: Mapped[float] = mapped_column(Double)
    sum_value: Mapped[float] = mapped_column(Double)
    count: Mapped[int] = mapped_column(BigInteger)


class HourlyAggregate(_Aggregate, Base):
    __tablename__ = "measurements_hourly"


class DailyAggregate(_Aggregate, Base):
    __tablename__ = "measurements_daily"

"""Реєстр усіх моделей: імпорт цього модуля наповнює Base.metadata."""

from agromon.catalog.models import BaseStation, Crop, Field, Node, Parameter, Sensor
from agromon.db import Base
from agromon.integrations.models import WeatherCache
from agromon.recommendations.models import Recommendation
from agromon.rules.models import Alert, Rule
from agromon.telemetry.models import DailyAggregate, HourlyAggregate, Measurement

__all__ = [
    "Alert",
    "Base",
    "BaseStation",
    "Crop",
    "DailyAggregate",
    "Field",
    "HourlyAggregate",
    "Measurement",
    "Node",
    "Parameter",
    "Recommendation",
    "Rule",
    "Sensor",
    "WeatherCache",
]

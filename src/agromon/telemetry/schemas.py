"""Схеми запитів і відповідей модуля телеметрії."""

from datetime import UTC, datetime
from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator


class MeasurementIn(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    sensor: str = Field(min_length=1, max_length=80, description="Код датчика")
    ts: AwareDatetime = Field(description="Час вимірювання з часовою зоною")
    value: float

    @field_validator("ts")
    @classmethod
    def to_utc(cls, v: datetime) -> datetime:
        return v.astimezone(UTC)


class TelemetryBatch(BaseModel):
    measurements: list[MeasurementIn] = Field(min_length=1)


class RejectedItem(BaseModel):
    index: int
    sensor: str
    reason: str


class IngestResult(BaseModel):
    received: int
    stored: int
    duplicates: int
    suspect: int
    rejected: list[RejectedItem]


class Step(StrEnum):
    RAW = "raw"
    HOUR = "hour"
    DAY = "day"


class RawPoint(BaseModel):
    ts: datetime
    value: float
    is_valid: bool


class AggPoint(BaseModel):
    bucket: datetime
    min: float
    max: float
    avg: float
    count: int


class SeriesOut(BaseModel):
    step: Step
    points: list[RawPoint] | list[AggPoint]


class SensorState(BaseModel):
    sensor_id: int
    sensor_code: str
    node_code: str
    parameter: str
    unit: str
    ts: datetime | None
    value: float | None
    is_valid: bool | None
    last_seen_at: datetime | None

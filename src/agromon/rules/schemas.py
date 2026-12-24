"""Схеми правил і сповіщень."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agromon.rules.models import AlertKind, AlertStatus, Operator, Severity


class RuleIn(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    parameter_code: str
    operator: Operator
    threshold: float
    duration_minutes: int = Field(ge=0, le=7 * 24 * 60, description="τ, хвилини")
    severity: Severity
    field_id: int | None = None
    crop_id: int | None = None
    enabled: bool = True

    @model_validator(mode="after")
    def single_scope(self) -> "RuleIn":
        if self.field_id is not None and self.crop_id is not None:
            raise ValueError("rule applies either to a field or to a crop, not both")
        return self


class RulePatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=150)
    operator: Operator | None = None
    threshold: float | None = None
    duration_minutes: int | None = Field(default=None, ge=0, le=7 * 24 * 60)
    severity: Severity | None = None
    enabled: bool | None = None


class RuleOut(RuleIn):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime


class AlertOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    kind: AlertKind
    rule_id: int | None
    sensor_id: int
    field_id: int
    severity: Severity
    status: AlertStatus
    message: str
    last_value: float | None
    started_at: datetime
    resolved_at: datetime | None

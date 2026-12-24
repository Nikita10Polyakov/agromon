"""Порогові правила і сповіщення (ФВ.6, ФВ.7)."""

import enum
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Double,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from agromon.db import Base


class Operator(enum.StrEnum):
    GT = ">"
    GE = ">="
    LT = "<"
    LE = "<="


class Severity(enum.StrEnum):
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


class AlertKind(enum.StrEnum):
    THRESHOLD = "threshold"
    NO_DATA = "no_data"


class AlertStatus(enum.StrEnum):
    ACTIVE = "active"
    RESOLVED = "resolved"


def _enum(cls: type[enum.StrEnum], name: str) -> Enum:
    return Enum(cls, name=name, values_callable=lambda e: [m.value for m in e])


class Rule(Base):
    """Правило r = (p, ⊙, θ, τ, l). Область дії: поле, культура або всі поля."""

    __tablename__ = "rules"
    __table_args__ = (
        CheckConstraint("field_id IS NULL OR crop_id IS NULL", name="single_scope"),
        CheckConstraint("duration_minutes >= 0", name="duration_non_negative"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(150))
    parameter_code: Mapped[str] = mapped_column(ForeignKey("parameters.code"))
    operator: Mapped[Operator] = mapped_column(_enum(Operator, "rule_operator"))
    threshold: Mapped[float] = mapped_column(Double)
    duration_minutes: Mapped[int] = mapped_column(Integer)
    severity: Mapped[Severity] = mapped_column(_enum(Severity, "severity"))
    field_id: Mapped[int | None] = mapped_column(ForeignKey("fields.id", ondelete="CASCADE"))
    crop_id: Mapped[int | None] = mapped_column(ForeignKey("crops.id", ondelete="CASCADE"))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Alert(Base):
    __tablename__ = "alerts"
    __table_args__ = (
        # придушення повторних сповіщень гарантується на рівні СУБД:
        # не більше одного активного сповіщення на пару «правило - датчик»
        Index(
            "uq_alerts_active_threshold",
            "rule_id",
            "sensor_id",
            unique=True,
            postgresql_where=text("status = 'active' AND kind = 'threshold'"),
        ),
        Index(
            "uq_alerts_active_no_data",
            "sensor_id",
            unique=True,
            postgresql_where=text("status = 'active' AND kind = 'no_data'"),
        ),
        Index("ix_alerts_field_status", "field_id", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[AlertKind] = mapped_column(_enum(AlertKind, "alert_kind"))
    rule_id: Mapped[int | None] = mapped_column(ForeignKey("rules.id", ondelete="SET NULL"))
    sensor_id: Mapped[int] = mapped_column(ForeignKey("sensors.id", ondelete="CASCADE"))
    field_id: Mapped[int] = mapped_column(ForeignKey("fields.id", ondelete="CASCADE"))
    severity: Mapped[Severity] = mapped_column(_enum(Severity, "severity"))
    status: Mapped[AlertStatus] = mapped_column(
        _enum(AlertStatus, "alert_status"), default=AlertStatus.ACTIVE
    )
    message: Mapped[str] = mapped_column(String(500))
    last_value: Mapped[float | None] = mapped_column(Double)
    started_at: Mapped[datetime] = mapped_column(server_default=func.now())
    resolved_at: Mapped[datetime | None]

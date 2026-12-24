"""Довідкові дані: культури, поля, базові станції, вузли, параметри, датчики (ФВ.1)."""

from datetime import datetime

from sqlalchemy import Boolean, Float, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from agromon.db import Base


class Crop(Base):
    __tablename__ = "crops"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    description: Mapped[str | None] = mapped_column(String(500))


class Field(Base):
    __tablename__ = "fields"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    crop_id: Mapped[int | None] = mapped_column(ForeignKey("crops.id", ondelete="SET NULL"))
    latitude: Mapped[float] = mapped_column(Float)
    longitude: Mapped[float] = mapped_column(Float)
    area_ha: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    crop: Mapped[Crop | None] = relationship(lazy="joined")
    nodes: Mapped[list["Node"]] = relationship(back_populates="field", lazy="selectin")


class BaseStation(Base):
    """Джерело телеметрії (базова станція типу C), що автентифікується ключем (НФВ.6)."""

    __tablename__ = "base_stations"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    api_key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Node(Base):
    """Вимірювальний вузол на полі (вузол типу A)."""

    __tablename__ = "nodes"

    id: Mapped[int] = mapped_column(primary_key=True)
    field_id: Mapped[int] = mapped_column(ForeignKey("fields.id", ondelete="CASCADE"), index=True)
    code: Mapped[str] = mapped_column(String(50), unique=True)
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)

    field: Mapped[Field] = relationship(back_populates="nodes")
    sensors: Mapped[list["Sensor"]] = relationship(back_populates="node", lazy="selectin")


class Parameter(Base):
    """Вимірюваний параметр з одиницею та фізично допустимим діапазоном [v_min, v_max]."""

    __tablename__ = "parameters"

    code: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    unit: Mapped[str] = mapped_column(String(20))
    valid_min: Mapped[float] = mapped_column(Float)
    valid_max: Mapped[float] = mapped_column(Float)


class Sensor(Base):
    __tablename__ = "sensors"

    id: Mapped[int] = mapped_column(primary_key=True)
    node_id: Mapped[int] = mapped_column(ForeignKey("nodes.id", ondelete="CASCADE"), index=True)
    parameter_code: Mapped[str] = mapped_column(ForeignKey("parameters.code"), index=True)
    # зовнішній ідентифікатор, яким джерело позначає вимірювання
    code: Mapped[str] = mapped_column(String(80), unique=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    # t_last(s) у формулі (2.6): час останнього надходження даних
    last_seen_at: Mapped[datetime | None]

    node: Mapped[Node] = relationship(back_populates="sensors")
    parameter: Mapped[Parameter] = relationship(lazy="joined")

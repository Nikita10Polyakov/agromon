"""Схеми довідкових даних (ФВ.1)."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _Orm(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class CropIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)


class CropOut(_Orm, CropIn):
    id: int


class ParameterIn(BaseModel):
    code: str = Field(min_length=1, max_length=40, pattern=r"^[a-z][a-z0-9_]*$")
    name: str = Field(min_length=1, max_length=100)
    unit: str = Field(max_length=20)
    valid_min: float
    valid_max: float

    @model_validator(mode="after")
    def check_range(self) -> "ParameterIn":
        if self.valid_min >= self.valid_max:
            raise ValueError("valid_min must be less than valid_max")
        return self


class ParameterOut(_Orm, ParameterIn):
    pass


class FieldIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    crop_id: int | None = None
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    area_ha: float | None = Field(default=None, gt=0)


class FieldPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    crop_id: int | None = None
    area_ha: float | None = Field(default=None, gt=0)


class SensorIn(BaseModel):
    code: str = Field(min_length=1, max_length=80)
    parameter_code: str


class SensorOut(_Orm):
    id: int
    code: str
    parameter_code: str
    active: bool
    last_seen_at: datetime | None


class NodeIn(BaseModel):
    code: str = Field(min_length=1, max_length=50)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)


class NodeOut(_Orm, NodeIn):
    id: int
    field_id: int
    sensors: list[SensorOut]


class FieldOut(_Orm):
    id: int
    name: str
    crop: CropOut | None
    latitude: float
    longitude: float
    area_ha: float | None


class FieldDetail(FieldOut):
    nodes: list[NodeOut]


class StationIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class StationOut(_Orm):
    id: int
    name: str
    active: bool
    created_at: datetime


class StationCreated(StationOut):
    api_key: str = Field(description="Показується лише один раз")

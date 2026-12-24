"""API довідкових даних (ФВ.1)."""

from fastapi import APIRouter, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from agromon.api.deps import SessionDep, generate_api_key, hash_api_key
from agromon.catalog.models import BaseStation, Crop, Field, Node, Parameter, Sensor
from agromon.catalog.schemas import (
    CropIn,
    CropOut,
    FieldDetail,
    FieldIn,
    FieldOut,
    FieldPatch,
    NodeIn,
    NodeOut,
    ParameterIn,
    ParameterOut,
    SensorIn,
    SensorOut,
    StationCreated,
    StationIn,
    StationOut,
)

router = APIRouter(tags=["catalog"])


def _conflict(exc: IntegrityError) -> HTTPException:
    return HTTPException(status.HTTP_409_CONFLICT, f"constraint violation: {exc.orig}")


@router.get("/crops", response_model=list[CropOut])
async def list_crops(session: SessionDep) -> list[Crop]:
    return list(await session.scalars(select(Crop).order_by(Crop.name)))


@router.post("/crops", response_model=CropOut, status_code=201)
async def create_crop(body: CropIn, session: SessionDep) -> Crop:
    crop = Crop(**body.model_dump())
    session.add(crop)
    try:
        await session.commit()
    except IntegrityError as exc:
        raise _conflict(exc) from exc
    return crop


@router.get("/parameters", response_model=list[ParameterOut])
async def list_parameters(session: SessionDep) -> list[Parameter]:
    return list(await session.scalars(select(Parameter).order_by(Parameter.code)))


@router.post("/parameters", response_model=ParameterOut, status_code=201)
async def create_parameter(body: ParameterIn, session: SessionDep) -> Parameter:
    param = Parameter(**body.model_dump())
    session.add(param)
    try:
        await session.commit()
    except IntegrityError as exc:
        raise _conflict(exc) from exc
    return param


@router.get("/fields", response_model=list[FieldOut])
async def list_fields(session: SessionDep) -> list[Field]:
    return list(await session.scalars(select(Field).order_by(Field.name)))


async def get_field_or_404(session: SessionDep, field_id: int) -> Field:
    field = await session.get(Field, field_id)
    if field is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "field not found")
    return field


@router.get("/fields/{field_id}", response_model=FieldDetail)
async def get_field(field_id: int, session: SessionDep) -> Field:
    return await get_field_or_404(session, field_id)


@router.post("/fields", response_model=FieldOut, status_code=201)
async def create_field(body: FieldIn, session: SessionDep) -> Field:
    field = Field(**body.model_dump())
    session.add(field)
    try:
        await session.commit()
    except IntegrityError as exc:
        raise _conflict(exc) from exc
    await session.refresh(field, ["crop"])
    return field


@router.patch("/fields/{field_id}", response_model=FieldOut)
async def patch_field(field_id: int, body: FieldPatch, session: SessionDep) -> Field:
    field = await get_field_or_404(session, field_id)
    for key, value in body.model_dump(exclude_unset=True).items():
        setattr(field, key, value)
    try:
        await session.commit()
    except IntegrityError as exc:
        raise _conflict(exc) from exc
    await session.refresh(field, ["crop"])
    return field


@router.post("/fields/{field_id}/nodes", response_model=NodeOut, status_code=201)
async def create_node(field_id: int, body: NodeIn, session: SessionDep) -> Node:
    await get_field_or_404(session, field_id)
    node = Node(field_id=field_id, **body.model_dump())
    session.add(node)
    try:
        await session.commit()
    except IntegrityError as exc:
        raise _conflict(exc) from exc
    await session.refresh(node, ["sensors"])
    return node


@router.post("/nodes/{node_id}/sensors", response_model=SensorOut, status_code=201)
async def create_sensor(node_id: int, body: SensorIn, session: SessionDep) -> Sensor:
    if await session.get(Node, node_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "node not found")
    sensor = Sensor(node_id=node_id, **body.model_dump())
    session.add(sensor)
    try:
        await session.commit()
    except IntegrityError as exc:
        raise _conflict(exc) from exc
    return sensor


@router.post("/stations", response_model=StationCreated, status_code=201)
async def create_station(body: StationIn, session: SessionDep) -> StationCreated:
    key = generate_api_key()
    station = BaseStation(name=body.name, api_key_hash=hash_api_key(key))
    session.add(station)
    try:
        await session.commit()
    except IntegrityError as exc:
        raise _conflict(exc) from exc
    return StationCreated(**StationOut.model_validate(station).model_dump(), api_key=key)


@router.get("/stations", response_model=list[StationOut])
async def list_stations(session: SessionDep) -> list[BaseStation]:
    return list(await session.scalars(select(BaseStation).order_by(BaseStation.id)))

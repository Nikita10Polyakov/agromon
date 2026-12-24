"""API приймання телеметрії та вибірок часових рядів (ФВ.2, ФВ.5)."""

from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request, status

from agromon.api.deps import SessionDep, SettingsDep, StationDep
from agromon.catalog.models import Field, Sensor
from agromon.rules.engine import evaluate_sensors_job
from agromon.telemetry import service
from agromon.telemetry.schemas import IngestResult, SensorState, SeriesOut, Step, TelemetryBatch

router = APIRouter(tags=["telemetry"])

MAX_RAW_RANGE = timedelta(days=31)
MAX_AGG_RANGE = timedelta(days=400)


@router.post("/telemetry", response_model=IngestResult)
async def ingest_telemetry(
    batch: TelemetryBatch,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    station: StationDep,
    background: BackgroundTasks,
) -> IngestResult:
    """Приймання пакета вимірювань від базової станції.

    Повторне надсилання пакета безпечне: дублікати за парою «датчик - час» пропускаються.
    """
    if len(batch.measurements) > settings.max_batch_size:
        raise HTTPException(
            413,
            f"batch size exceeds {settings.max_batch_size} measurements",
        )
    outcome = await service.ingest(
        session, batch.measurements, clock_skew=timedelta(seconds=settings.clock_skew_seconds)
    )
    if outcome.result.stored:
        # оцінювання правил під час надходження даних (ФВ.7), після відповіді джерелу
        background.add_task(
            evaluate_sensors_job, request.app.state.db, settings, outcome.sensor_ids
        )
    return outcome.result


def _check_range(start: datetime, end: datetime, step: Step) -> None:
    if end <= start:
        raise HTTPException(422, "'to' must be after 'from'")
    limit = MAX_RAW_RANGE if step is Step.RAW else MAX_AGG_RANGE
    if end - start > limit:
        raise HTTPException(422, f"range too large for step={step}: max {limit}")


FromQ = Annotated[datetime, Query(alias="from", description="Початок періоду (включно)")]
ToQ = Annotated[datetime | None, Query(alias="to", description="Кінець періоду (не включно)")]


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


@router.get("/sensors/{sensor_id}/series", response_model=SeriesOut)
async def sensor_series(
    sensor_id: int, session: SessionDep, start: FromQ, end: ToQ = None, step: Step = Step.HOUR
) -> SeriesOut:
    if await session.get(Sensor, sensor_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "sensor not found")
    start, end = _utc(start), _utc(end or datetime.now(UTC))
    _check_range(start, end, step)
    points = await service.sensor_series(session, sensor_id, start, end, step)
    return SeriesOut(step=step, points=points)


@router.get("/fields/{field_id}/series", response_model=SeriesOut)
async def field_series(
    field_id: int,
    session: SessionDep,
    parameter: str,
    start: FromQ,
    end: ToQ = None,
    step: Step = Step.HOUR,
) -> SeriesOut:
    """Показники параметра по полю: мінімум, максимум і зважене середнє за всіма датчиками."""
    if step is Step.RAW:
        raise HTTPException(422, "use step=hour or step=day")
    if await session.get(Field, field_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "field not found")
    start, end = _utc(start), _utc(end or datetime.now(UTC))
    _check_range(start, end, step)
    points = await service.field_series(session, field_id, parameter, start, end, step)
    return SeriesOut(step=step, points=points)


@router.get("/fields/{field_id}/state", response_model=list[SensorState])
async def field_state(field_id: int, session: SessionDep) -> list[SensorState]:
    if await session.get(Field, field_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "field not found")
    return await service.field_state(session, field_id)

"""Демонстраційна панель агронома: лише перегляд, без автентифікації.

Сторінки формуються на сервері шаблонами Jinja2 з тих самих даних, що й API.
Графік показника будується в браузері (Chart.js) за даними кінцевої точки
/api/v1/fields/{id}/series, тому панель не дублює логіку вибірок.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import or_, select

from agromon.api.deps import SessionDep, SettingsDep
from agromon.catalog.models import Field, Parameter, Sensor
from agromon.recommendations.models import Recommendation, RecommendationStatus
from agromon.rules.models import Alert, AlertKind, AlertStatus, Rule
from agromon.telemetry import service as telemetry

BASE_DIR = Path(__file__).parent
LOCAL_TZ = ZoneInfo("Europe/Kyiv")
templates = Jinja2Templates(directory=BASE_DIR / "templates")

router = APIRouter(include_in_schema=False)


def local_time(value: datetime | None, fmt: str = "%d.%m.%Y %H:%M") -> str:
    if value is None:
        return "-"
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(LOCAL_TZ).strftime(fmt)


def age(value: datetime | None) -> str:
    """Скільки часу минуло: '5 хв тому', '3 год тому', '2 доби тому'."""
    if value is None:
        return "немає даних"
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    minutes = int((datetime.now(UTC) - value).total_seconds() // 60)
    if minutes < 1:
        return "щойно"
    if minutes < 60:
        return f"{minutes} хв тому"
    if minutes < 48 * 60:
        return f"{minutes // 60} год тому"
    return f"{minutes // 1440} діб тому"


templates.env.filters["local_time"] = local_time
templates.env.filters["age"] = age

OPERATOR_TEXT = {"<": "<", "<=": "≤", ">": ">", ">=": "≥"}
SEVERITY_TEXT = {"info": "інформація", "warning": "попередження", "critical": "критичне"}
RISK_TEXT = {"low": "низький", "medium": "середній", "high": "високий"}
URGENCY_TEXT = {
    "immediate": "негайно",
    "within_24h": "протягом доби",
    "within_week": "протягом тижня",
}
templates.env.globals.update(
    OPERATOR_TEXT=OPERATOR_TEXT,
    SEVERITY_TEXT=SEVERITY_TEXT,
    RISK_TEXT=RISK_TEXT,
    URGENCY_TEXT=URGENCY_TEXT,
)


@dataclass
class ParamCard:
    """Поточне значення параметра поля: середнє останніх валідних вимірювань вузлів.

    fresh - кількість датчиків, чиє останнє вимірювання валідне і надійшло не раніше
    за поріг контролю відсутності даних; лише такі датчики вважаються робочими.
    """

    code: str
    name: str
    unit: str
    value: float | None
    spread: tuple[float, float] | None
    sensors: int
    fresh: int
    last_ts: datetime | None


async def _param_cards(
    session: SessionDep, field_id: int, params: dict[str, Parameter], fresh_since: datetime
) -> list[ParamCard]:
    states = await telemetry.field_state(session, field_id)
    by_param: dict[str, list[Any]] = {}
    for s in states:
        by_param.setdefault(s.parameter, []).append(s)
    cards = []
    for code, items in by_param.items():
        vals = [s.value for s in items if s.value is not None and s.is_valid]
        ts = [s.ts for s in items if s.ts is not None]
        fresh = sum(
            1
            for s in items
            if s.value is not None and s.is_valid and s.ts is not None and _utc(s.ts) >= fresh_since
        )
        p = params.get(code)
        cards.append(
            ParamCard(
                code=code,
                name=p.name if p else code,
                unit=p.unit if p else items[0].unit,
                value=sum(vals) / len(vals) if vals else None,
                spread=(min(vals), max(vals)) if len(vals) > 1 else None,
                sensors=len(items),
                fresh=fresh,
                last_ts=max(ts) if ts else None,
            )
        )
    order = list(params)
    cards.sort(key=lambda c: order.index(c.code) if c.code in order else len(order))
    return cards


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


@router.get("/")
async def index() -> Response:
    return RedirectResponse("/ui", status_code=status.HTTP_307_TEMPORARY_REDIRECT)


@router.get("/ui", response_class=HTMLResponse)
async def ui_index(request: Request, session: SessionDep) -> Response:
    fields = list(await session.scalars(select(Field).order_by(Field.id)))
    if fields:
        return RedirectResponse(
            f"/ui/fields/{fields[0].id}", status_code=status.HTTP_307_TEMPORARY_REDIRECT
        )
    return templates.TemplateResponse(request, "empty.html", {"fields": [], "alert_counts": {}})


@router.get("/ui/fields/{field_id}", response_class=HTMLResponse)
async def ui_field(
    field_id: int, request: Request, session: SessionDep, settings: SettingsDep
) -> Response:
    field = await session.get(Field, field_id)
    if field is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "field not found")
    fields = list(await session.scalars(select(Field).order_by(Field.id)))
    params = {p.code: p for p in await session.scalars(select(Parameter).order_by(Parameter.code))}
    fresh_minutes = settings.no_data_timeout_minutes
    fresh_since = datetime.now(UTC) - timedelta(minutes=fresh_minutes)
    cards = await _param_cards(session, field_id, params, fresh_since)

    active_alerts = list(
        await session.scalars(
            select(Alert)
            .where(Alert.field_id == field_id, Alert.status == AlertStatus.ACTIVE)
            .order_by(Alert.started_at.desc())
        )
    )
    rank = {"critical": 0, "warning": 1, "info": 2}
    active_alerts.sort(key=lambda a: rank.get(str(a.severity), 3))
    recent_alerts = list(
        await session.scalars(
            select(Alert)
            .where(Alert.field_id == field_id, Alert.status != AlertStatus.ACTIVE)
            .order_by(Alert.started_at.desc())
            .limit(5)
        )
    )

    async def params_of(kind: AlertKind) -> set[str]:
        ids = {a.sensor_id for a in active_alerts if a.kind == kind}
        if not ids:
            return set()
        return set(await session.scalars(select(Sensor.parameter_code).where(Sensor.id.in_(ids))))

    alert_params = await params_of(AlertKind.THRESHOLD)
    nodata_params = await params_of(AlertKind.NO_DATA)
    counts: dict[int, int] = {}
    for a in await session.scalars(select(Alert).where(Alert.status == AlertStatus.ACTIVE)):
        counts[a.field_id] = counts.get(a.field_id, 0) + 1

    rec = await session.scalar(
        select(Recommendation)
        .where(
            Recommendation.field_id == field_id,
            Recommendation.status == RecommendationStatus.COMPLETED,
        )
        .order_by(Recommendation.completed_at.desc())
        .limit(1)
    )
    pending = await session.scalar(
        select(Recommendation.id)
        .where(
            Recommendation.field_id == field_id,
            Recommendation.status == RecommendationStatus.PENDING,
        )
        .limit(1)
    )

    rules = list(
        await session.scalars(
            select(Rule).where(
                Rule.enabled.is_(True),
                or_(Rule.field_id == field_id, Rule.field_id.is_(None)),
                or_(Rule.crop_id == field.crop_id, Rule.crop_id.is_(None)),
            )
        )
    )
    chart_cfg = {
        "fieldId": field_id,
        "params": {
            c.code: {
                "name": c.name,
                "unit": c.unit,
                "value": c.value,
                "spread": c.spread,
                "fresh": c.fresh,
                "sensors": c.sensors,
                "age": age(c.last_ts),
                "alert": c.code in alert_params,
            }
            for c in cards
        },
        "rules": [
            {
                "parameter": r.parameter_code,
                "name": r.name,
                "threshold": r.threshold,
                "severity": str(r.severity),
            }
            for r in rules
        ],
    }
    return templates.TemplateResponse(
        request,
        "field.html",
        {
            "field": field,
            "fields": fields,
            "alert_counts": counts,
            "cards": cards,
            "alert_params": alert_params,
            "nodata_params": nodata_params,
            "quality": (
                sum(c.fresh for c in cards) / sum(c.sensors for c in cards) if cards else None
            ),
            "active_alerts": active_alerts,
            "recent_alerts": recent_alerts,
            "rec": rec,
            "pending": pending is not None,
            "chart_cfg": json.dumps(chart_cfg, ensure_ascii=False),
            "now": datetime.now(UTC),
            "fresh_minutes": fresh_minutes,
        },
    )

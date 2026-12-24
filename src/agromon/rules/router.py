"""API керування правилами (ФВ.6) і перегляду сповіщень (ФВ.7)."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from agromon.api.deps import SessionDep
from agromon.rules.models import Alert, AlertKind, AlertStatus, Rule
from agromon.rules.schemas import AlertOut, RuleIn, RuleOut, RulePatch

router = APIRouter(tags=["rules"])


async def _rule_or_404(session: SessionDep, rule_id: int) -> Rule:
    rule = await session.get(Rule, rule_id)
    if rule is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "rule not found")
    return rule


@router.get("/rules", response_model=list[RuleOut])
async def list_rules(session: SessionDep) -> list[Rule]:
    return list(await session.scalars(select(Rule).order_by(Rule.id)))


@router.get("/rules/{rule_id}", response_model=RuleOut)
async def get_rule(rule_id: int, session: SessionDep) -> Rule:
    return await _rule_or_404(session, rule_id)


@router.post("/rules", response_model=RuleOut, status_code=201)
async def create_rule(body: RuleIn, session: SessionDep) -> Rule:
    rule = Rule(**body.model_dump())
    session.add(rule)
    try:
        await session.commit()
    except IntegrityError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, f"invalid reference: {exc.orig}") from exc
    return rule


@router.patch("/rules/{rule_id}", response_model=RuleOut)
async def patch_rule(rule_id: int, body: RulePatch, session: SessionDep) -> Rule:
    rule = await _rule_or_404(session, rule_id)
    for key, value in body.model_dump(exclude_unset=True).items():
        setattr(rule, key, value)
    await session.commit()
    return rule


@router.delete("/rules/{rule_id}", status_code=204)
async def delete_rule(rule_id: int, session: SessionDep) -> None:
    rule = await _rule_or_404(session, rule_id)
    await session.delete(rule)
    await session.commit()


@router.get("/alerts", response_model=list[AlertOut])
async def list_alerts(
    session: SessionDep,
    field_id: int | None = None,
    alert_status: Annotated[AlertStatus | None, Query(alias="status")] = None,
    kind: AlertKind | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[Alert]:
    query = select(Alert).order_by(Alert.started_at.desc()).limit(limit)
    if field_id is not None:
        query = query.where(Alert.field_id == field_id)
    if alert_status is not None:
        query = query.where(Alert.status == alert_status)
    if kind is not None:
        query = query.where(Alert.kind == kind)
    return list(await session.scalars(query))


@router.get("/alerts/{alert_id}", response_model=AlertOut)
async def get_alert(alert_id: int, session: SessionDep) -> Alert:
    alert = await session.get(Alert, alert_id)
    if alert is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "alert not found")
    return alert

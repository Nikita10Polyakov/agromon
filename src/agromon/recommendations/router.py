"""API рекомендацій агроному (ФВ.9)."""

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from agromon.api.deps import SessionDep
from agromon.catalog.models import Field
from agromon.recommendations.models import (
    Recommendation,
    RecommendationStatus,
    RecommendationTrigger,
)

router = APIRouter(tags=["recommendations"])


class RecommendationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    field_id: int
    trigger: RecommendationTrigger
    alert_id: int | None
    status: RecommendationStatus
    response: dict[str, Any] | None
    provider: str | None
    model: str | None
    prompt_tokens: int | None
    completion_tokens: int | None
    latency_ms: int | None
    error: str | None
    created_at: datetime
    completed_at: datetime | None


class RecommendationDetail(RecommendationOut):
    context: dict[str, Any] | None


@router.post(
    "/fields/{field_id}/recommendations",
    response_model=RecommendationOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def request_recommendation(field_id: int, session: SessionDep) -> Recommendation:
    """Запит агронома на рекомендацію: заявка ставиться в чергу обробника."""
    if await session.get(Field, field_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "field not found")
    rec = Recommendation(field_id=field_id, trigger=RecommendationTrigger.MANUAL)
    session.add(rec)
    await session.commit()
    return rec


@router.get("/fields/{field_id}/recommendations", response_model=list[RecommendationOut])
async def list_recommendations(
    field_id: int, session: SessionDep, limit: Annotated[int, Query(ge=1, le=100)] = 20
) -> list[Recommendation]:
    return list(
        await session.scalars(
            select(Recommendation)
            .where(Recommendation.field_id == field_id)
            .order_by(Recommendation.created_at.desc(), Recommendation.id.desc())
            .limit(limit)
        )
    )


@router.get("/fields/{field_id}/recommendations/latest", response_model=RecommendationOut)
async def latest_recommendation(field_id: int, session: SessionDep) -> Recommendation:
    rec = await session.scalar(
        select(Recommendation)
        .where(
            Recommendation.field_id == field_id,
            Recommendation.status == RecommendationStatus.COMPLETED,
        )
        .order_by(Recommendation.completed_at.desc())
        .limit(1)
    )
    if rec is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no completed recommendations")
    return rec


@router.get("/recommendations/{rec_id}", response_model=RecommendationDetail)
async def get_recommendation(rec_id: int, session: SessionDep) -> Recommendation:
    rec = await session.get(Recommendation, rec_id)
    if rec is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "recommendation not found")
    return rec

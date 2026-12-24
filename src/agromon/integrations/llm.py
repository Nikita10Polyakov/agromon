"""Інтеграція із сервісом генеративного ШІ зі структурованою відповіддю (ФВ.9).

Модель отримує контекст C(f) у форматі JSON і повертає відповідь, що відповідає
JSON-схемі RecommendationContent (режим Structured Outputs). Відповідь додатково
валідується Pydantic, тому некоректна відповідь не потрапляє до бази як рекомендація.
"""

import json
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agromon.config import Settings
from agromon.integrations.resilience import (
    CircuitBreaker,
    ExternalServiceError,
    call_with_retry,
    check_response,
)


class RiskLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class Urgency(StrEnum):
    IMMEDIATE = "immediate"
    WITHIN_24H = "within_24h"
    WITHIN_WEEK = "within_week"


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str = Field(description="Конкретна дія для агронома")
    urgency: Urgency
    rationale: str = Field(description="Обґрунтування з посиланням на показники контексту")


class RecommendationContent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str = Field(description="Стислий опис поточного стану поля")
    risk_level: RiskLevel
    actions: list[Action]
    monitoring: str = Field(description="Що варто відстежувати найближчим часом")
    data_limitations: str = Field(description="Обмеження і прогалини вхідних даних")


def strict_json_schema(model: type[BaseModel]) -> dict[str, Any]:
    """JSON-схема для строгого режиму: усі поля обов'язкові, без додаткових полів."""
    schema = model.model_json_schema()

    def fix(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("type") == "object" and "properties" in node:
                node["required"] = list(node["properties"])
                node["additionalProperties"] = False
            node.pop("title", None)
            for value in node.values():
                fix(value)
        elif isinstance(node, list):
            for item in node:
                fix(item)

    fix(schema)
    return schema


SYSTEM_PROMPT = """Ти - помічник агронома в системі агромоніторингу рослинницького підприємства.
Отримуєш JSON-контекст поля: культуру, агреговані показники датчиків за останні дні,
активні сповіщення, частку сумнівних вимірювань і метеопрогноз.
Правила:
1. Спирайся лише на дані контексту, не вигадуй показників, яких у ньому немає.
2. Кожну дію обґрунтуй конкретними значеннями з контексту.
3. Якщо даних недостатньо (пропуски, сумнівні вимірювання, відсутній прогноз), зазнач це
   в полі data_limitations і знизь категоричність порад.
4. Для опадів орієнтуйся на поле total (сума за добу, мм); нульова сума означає,
   що опадів не було, а не відсутність даних.
5. Не призначай конкретних препаратів і доз: остаточне рішення ухвалює агроном.
6. Відповідай українською мовою."""


@dataclass(frozen=True, slots=True)
class LLMResult:
    content: RecommendationContent
    provider: str
    model: str
    prompt_tokens: int | None
    completion_tokens: int | None
    latency_ms: int


class LLMProvider(Protocol):
    name: str

    async def generate(self, context: dict[str, Any]) -> LLMResult: ...


def _parse_content(service: str, raw: str) -> RecommendationContent:
    try:
        return RecommendationContent.model_validate(json.loads(raw))
    except (json.JSONDecodeError, ValidationError) as exc:
        raise ExternalServiceError(service, f"invalid structured response: {exc}") from exc


class OpenAIProvider:
    """Адаптер до OpenAI-сумісного Chat Completions API."""

    name = "openai"

    def __init__(
        self, client: httpx.AsyncClient, settings: Settings, breaker: CircuitBreaker
    ) -> None:
        self._client = client
        self._settings = settings
        self._breaker = breaker

    def build_request(self, context: dict[str, Any]) -> dict[str, Any]:
        s = self._settings
        return {
            "model": s.llm_model,
            "temperature": s.llm_temperature,
            "max_tokens": s.llm_max_output_tokens,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(context, ensure_ascii=False, default=str)},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "agronomist_recommendation",
                    "strict": True,
                    "schema": strict_json_schema(RecommendationContent),
                },
            },
        }

    async def generate(self, context: dict[str, Any]) -> LLMResult:
        s = self._settings
        body = self.build_request(context)
        headers = {"Authorization": f"Bearer {s.llm_api_key.get_secret_value()}"}
        url = f"{s.llm_base_url.rstrip('/')}/chat/completions"

        async def _call() -> dict[str, Any]:
            resp = await self._client.post(url, json=body, headers=headers)
            check_response(self.name, resp)
            data: dict[str, Any] = resp.json()
            return data

        started = time.perf_counter()
        data = await call_with_retry(
            self.name, _call, attempts=s.retry_attempts, breaker=self._breaker
        )
        latency = int((time.perf_counter() - started) * 1000)
        try:
            message = data["choices"][0]["message"]
        except (KeyError, IndexError) as exc:
            raise ExternalServiceError(self.name, "malformed response") from exc
        if message.get("refusal"):
            raise ExternalServiceError(self.name, f"model refused: {message['refusal']}")
        usage = data.get("usage") or {}
        return LLMResult(
            content=_parse_content(self.name, message.get("content") or ""),
            provider=self.name,
            model=data.get("model", s.llm_model),
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            latency_ms=latency,
        )


class FakeProvider:
    """Детермінований провайдер для демонстрації і тестів без доступу до зовнішнього API.

    Формує відповідь за тією самою схемою на основі активних сповіщень контексту.
    """

    name = "fake"

    async def generate(self, context: dict[str, Any]) -> LLMResult:
        started = time.perf_counter()
        alerts = context.get("active_alerts") or []
        critical = [a for a in alerts if a.get("severity") == "critical"]
        risk = RiskLevel.HIGH if critical else RiskLevel.MEDIUM if alerts else RiskLevel.LOW
        actions = [
            Action(
                action=f"Перевірити стан посівів у зоні датчика: {a['message']}",
                urgency=Urgency.IMMEDIATE
                if a.get("severity") == "critical"
                else Urgency.WITHIN_24H,
                rationale="Сповіщення системи моніторингу",
            )
            for a in alerts[:5]
        ]
        if context.get("forecast") is None:
            limits = "Метеопрогноз недоступний."
        else:
            limits = "Обмежень не виявлено."
        content = RecommendationContent(
            summary=f"Поле «{context.get('field', {}).get('name', '?')}»: "
            f"активних сповіщень - {len(alerts)}.",
            risk_level=risk,
            actions=actions,
            monitoring="Стежити за динамікою показників, що спричинили сповіщення.",
            data_limitations=limits,
        )
        return LLMResult(
            content=content,
            provider=self.name,
            model="fake-deterministic",
            prompt_tokens=None,
            completion_tokens=None,
            latency_ms=int((time.perf_counter() - started) * 1000),
        )

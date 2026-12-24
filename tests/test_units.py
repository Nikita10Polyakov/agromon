"""Модульні тести чистих функцій: якість даних, умови правил, стійкість інтеграцій."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from agromon.integrations.llm import RecommendationContent, strict_json_schema
from agromon.integrations.resilience import (
    BreakerState,
    CircuitBreaker,
    CircuitOpenError,
    ExternalServiceError,
    call_with_retry,
)
from agromon.rules.engine import condition_holds, is_stale
from agromon.rules.models import Operator
from agromon.telemetry.quality import ValidRange, is_valid

T0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
SKEW = timedelta(minutes=5)
RNG = ValidRange(0, 100)


class TestQuality:
    def test_value_in_range_is_valid(self) -> None:
        assert is_valid(42.0, T0, T0, RNG, SKEW)

    @pytest.mark.parametrize("value", [-0.1, 100.1, 999.0])
    def test_value_out_of_physical_range_is_suspect(self, value: float) -> None:
        assert not is_valid(value, T0, T0, RNG, SKEW)

    def test_range_bounds_are_inclusive(self) -> None:
        assert is_valid(0.0, T0, T0, RNG, SKEW) and is_valid(100.0, T0, T0, RNG, SKEW)

    def test_timestamp_from_future_is_suspect(self) -> None:
        assert not is_valid(10.0, T0 + timedelta(minutes=6), T0, RNG, SKEW)

    def test_small_clock_skew_is_tolerated(self) -> None:
        assert is_valid(10.0, T0 + timedelta(minutes=4), T0, RNG, SKEW)


class TestRuleCondition:
    def test_all_values_satisfy(self) -> None:
        assert condition_holds([-3, -2.5, -4], Operator.LT, -2)

    def test_one_value_breaks_condition(self) -> None:
        assert not condition_holds([-3, -1.0, -4], Operator.LT, -2)

    def test_empty_window_never_holds(self) -> None:
        assert not condition_holds([], Operator.GT, 0)

    @pytest.mark.parametrize(
        ("op", "value", "expected"),
        [
            (Operator.GT, 5, False),
            (Operator.GE, 5, True),
            (Operator.LT, 5, False),
            (Operator.LE, 5, True),
        ],
    )
    def test_operators_at_threshold(self, op: Operator, value: float, expected: bool) -> None:
        assert condition_holds([value], op, 5) is expected

    def test_stale(self) -> None:
        assert is_stale(T0, T0 - timedelta(minutes=31), timedelta(minutes=30))
        assert not is_stale(T0, T0 - timedelta(minutes=30), timedelta(minutes=30))


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


class TestCircuitBreaker:
    def test_opens_after_threshold_and_half_opens_after_timeout(self) -> None:
        clock = FakeClock()
        br = CircuitBreaker("svc", failure_threshold=2, reset_seconds=60, clock=clock)
        br.on_failure()
        assert br.state is BreakerState.CLOSED
        br.on_failure()
        assert br.state is BreakerState.OPEN
        with pytest.raises(CircuitOpenError):
            br.before_call()
        clock.t = 61
        assert br.state is BreakerState.HALF_OPEN
        br.before_call()  # пробне звернення дозволене
        br.on_failure()  # невдале пробне звернення знову відкриває запобіжник
        assert br.state is BreakerState.OPEN

    def test_success_closes(self) -> None:
        clock = FakeClock()
        br = CircuitBreaker("svc", failure_threshold=1, reset_seconds=10, clock=clock)
        br.on_failure()
        clock.t = 11
        br.on_success()
        assert br.state is BreakerState.CLOSED


async def _no_sleep(_: float) -> None:
    return None


class TestRetry:
    async def test_retries_transient_errors_then_succeeds(self) -> None:
        calls = 0

        async def flaky() -> str:
            nonlocal calls
            calls += 1
            if calls < 3:
                raise httpx.ConnectError("boom")
            return "ok"

        br = CircuitBreaker("svc", 5, 60)
        assert await call_with_retry("svc", flaky, attempts=3, breaker=br, sleep=_no_sleep) == "ok"
        assert calls == 3

    async def test_non_retryable_error_is_not_repeated(self) -> None:
        calls = 0

        async def bad() -> str:
            nonlocal calls
            calls += 1
            raise ExternalServiceError("svc", "HTTP 400", retryable=False)

        with pytest.raises(ExternalServiceError):
            await call_with_retry(
                "svc", bad, attempts=3, breaker=CircuitBreaker("svc", 5, 60), sleep=_no_sleep
            )
        assert calls == 1

    async def test_exhausted_retries_raise_and_count_failure(self) -> None:
        async def down() -> str:
            raise httpx.ReadTimeout("slow")

        br = CircuitBreaker("svc", 1, 60)
        with pytest.raises(ExternalServiceError) as exc:
            await call_with_retry("svc", down, attempts=2, breaker=br, sleep=_no_sleep)
        assert exc.value.retryable
        assert br.state is BreakerState.OPEN


def test_strict_schema_requires_all_fields() -> None:
    schema = strict_json_schema(RecommendationContent)
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(RecommendationContent.model_fields)
    action = schema["$defs"]["Action"]
    assert action["additionalProperties"] is False
    assert set(action["required"]) == {"action", "urgency", "rationale"}

"""Стійкість звернень до зовнішніх сервісів (НФВ.2).

- обмеження часу очікування задається в HTTP-клієнті;
- повторні спроби з експоненційною затримкою і випадковим розкидом лише для
  тимчасових помилок (мережа, тайм-аут, HTTP 429 і 5xx);
- запобіжник (circuit breaker): після N послідовних відмов звернення
  блокуються на заданий час, щоб недоступний сервіс не затримував обробку.
"""

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from enum import StrEnum

import httpx

log = logging.getLogger(__name__)


class ExternalServiceError(Exception):
    """Зовнішній сервіс недоступний або повернув некоректну відповідь."""

    def __init__(self, service: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(f"{service}: {message}")
        self.service = service
        self.retryable = retryable


class CircuitOpenError(ExternalServiceError):
    """Звернення заблоковано запобіжником; сервіс не викликався."""

    def __init__(self, service: str) -> None:
        super().__init__(service, "circuit breaker is open", retryable=True)


class BreakerState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    def __init__(
        self,
        name: str,
        failure_threshold: int,
        reset_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name = name
        self.failure_threshold = failure_threshold
        self.reset_seconds = reset_seconds
        self._clock = clock
        self._failures = 0
        self._opened_at: float | None = None

    @property
    def state(self) -> BreakerState:
        if self._opened_at is None:
            return BreakerState.CLOSED
        if self._clock() - self._opened_at >= self.reset_seconds:
            return BreakerState.HALF_OPEN
        return BreakerState.OPEN

    def before_call(self) -> None:
        if self.state is BreakerState.OPEN:
            raise CircuitOpenError(self.name)

    def on_success(self) -> None:
        self._failures = 0
        self._opened_at = None

    def on_failure(self) -> None:
        self._failures += 1
        if self.state is BreakerState.HALF_OPEN or self._failures >= self.failure_threshold:
            self._opened_at = self._clock()
            log.warning("circuit breaker opened", extra={"service": self.name})


def is_retryable_status(code: int) -> bool:
    return code == 429 or code >= 500


async def call_with_retry[T](
    name: str,
    func: Callable[[], Awaitable[T]],
    *,
    attempts: int,
    breaker: CircuitBreaker,
    base_delay: float = 0.5,
    max_delay: float = 8.0,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> T:
    breaker.before_call()
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            result = await func()
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            last_exc = ExternalServiceError(name, f"transport error: {exc!r}", retryable=True)
        except ExternalServiceError as exc:
            last_exc = exc
            if not exc.retryable:
                breaker.on_failure()
                raise
        else:
            breaker.on_success()
            return result
        if attempt < attempts:
            delay = min(max_delay, base_delay * 2 ** (attempt - 1)) * (0.5 + random.random())
            log.info(
                "retrying external call",
                extra={"service": name, "attempt": attempt, "delay_s": round(delay, 2)},
            )
            await sleep(delay)
    breaker.on_failure()
    assert last_exc is not None
    raise last_exc


def check_response(name: str, response: httpx.Response) -> None:
    if response.is_success:
        return
    raise ExternalServiceError(
        name,
        f"HTTP {response.status_code}: {response.text[:300]}",
        retryable=is_retryable_status(response.status_code),
    )

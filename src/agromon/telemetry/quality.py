"""Оцінювання якості вимірювання, формула (2.2).

q = valid,   якщо v ∈ [v_min(p), v_max(p)] ∧ t ≤ t_recv + δ,
q = suspect, інакше.

Сумнівне значення не відкидається мовчки, а зберігається з ознакою якості (ФВ.3).
"""

from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True, slots=True)
class ValidRange:
    valid_min: float
    valid_max: float


def is_valid(
    value: float, ts: datetime, received_at: datetime, rng: ValidRange, clock_skew: timedelta
) -> bool:
    in_range = rng.valid_min <= value <= rng.valid_max
    not_from_future = ts <= received_at + clock_skew
    return in_range and not_from_future

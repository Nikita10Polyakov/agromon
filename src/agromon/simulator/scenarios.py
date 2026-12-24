"""Сценарії деградації вимірювальних даних і критичних подій (ФВ.10).

Види деградації відповідають описаним у [10]: випадкові пропуски вимірювань,
адитивний шум, фізично неправдоподібні значення; додано тривалі збої зв'язку
вузлів і повторне надсилання пакетів (дублікати).
"""

from dataclasses import dataclass, replace

import numpy as np

from agromon.simulator.model import PHYSICAL_RANGE


@dataclass(frozen=True)
class Degradation:
    gap_rate: float = 0.0  # імовірність втрати окремого вимірювання
    outage_rate: float = 0.0  # очікувана кількість збоїв зв'язку вузла за добу
    outage_hours: tuple[float, float] = (1.0, 8.0)
    noise_scale: float = 1.0  # множник СКВ шуму датчика
    outlier_rate: float = 0.0  # імовірність аномального (неправдоподібного) значення
    duplicate_rate: float = 0.0  # імовірність повторного надсилання вимірювання


PROFILES = {
    "nominal": Degradation(),
    "degraded": Degradation(
        gap_rate=0.05, outage_rate=0.05, noise_scale=2.0, outlier_rate=0.002, duplicate_rate=0.02
    ),
    "harsh": Degradation(
        gap_rate=0.30, outage_rate=0.2, noise_scale=3.0, outlier_rate=0.01, duplicate_rate=0.05
    ),
}


def profile(name: str, **overrides: float) -> Degradation:
    return replace(PROFILES[name], **overrides)  # type: ignore[arg-type]


def keep_mask(t: np.ndarray, deg: Degradation, rng: np.random.Generator) -> np.ndarray:
    """Маска вимірювань, що дійшли до сервера (без пропусків і збоїв зв'язку)."""
    keep = rng.random(t.shape) >= deg.gap_rate
    if deg.outage_rate > 0 and t.size:
        days = (t.max() - t.min()) / 86400.0
        n_outages = rng.poisson(deg.outage_rate * max(days, 1e-9))
        for _ in range(n_outages):
            start = rng.uniform(t.min(), t.max())
            length = rng.uniform(*deg.outage_hours) * 3600
            keep &= ~((t >= start) & (t < start + length))
    return keep


def inject_outliers(
    values: np.ndarray, parameter: str, deg: Degradation, rng: np.random.Generator
) -> np.ndarray:
    if deg.outlier_rate <= 0:
        return values
    lo, hi = PHYSICAL_RANGE[parameter]
    mask = rng.random(values.shape) < deg.outlier_rate
    spikes = np.where(rng.random(values.shape) < 0.5, hi + 1 + abs(hi), lo - 1 - abs(lo))
    return np.where(mask, spikes, values)


@dataclass(frozen=True)
class Event:
    """Критична подія на полі: значення параметра примусово задається в межах [low, high]."""

    kind: str
    field_id: int
    start: float  # секунди Unix
    end: float


EVENT_PARAMS = {
    "frost": ("air_temperature", -6.0, -3.0),
    "drought": ("soil_moisture", 9.0, 13.0),
    "heat": ("air_temperature", 36.0, 39.0),
    "wet_leaves": ("leaf_wetness", 92.0, 100.0),
}


def apply_event(
    values: np.ndarray,
    t: np.ndarray,
    parameter: str,
    field_id: int,
    events: list[Event],
    rng: np.random.Generator,
) -> np.ndarray:
    for ev in events:
        param, low, high = EVENT_PARAMS[ev.kind]
        if param != parameter or ev.field_id != field_id:
            continue
        mask = (t >= ev.start) & (t < ev.end)
        values = np.where(mask, np.round(rng.uniform(low, high, values.shape), 2), values)
    return values

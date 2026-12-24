"""Модель ґрунтово-кліматичних параметрів для симулятора телеметрії (ФВ.10).

Значення кожного параметра - детермінована функція часу і зерна поля/вузла:
сезонний хід + добовий хід + синоптична мінливість (повільні коливання з
випадковими фазами) + випадковий шум датчика. Однакові зерна дають однакові
набори даних, що забезпечує відтворюваність експериментів (НФВ.8).
Кліматичні параметри відповідають помірному поясу (центр України).
"""

from dataclasses import dataclass

import numpy as np

DAY = 86400.0
YEAR_DAYS = 365.25
LOCAL_OFFSET_H = 2.0  # місцевий час UTC+2

PARAMETERS = (
    "air_temperature",
    "air_humidity",
    "soil_temperature",
    "soil_moisture",
    "leaf_wetness",
    "precipitation",
    "wind_speed",
    "solar_radiation",
)

# базове СКВ шуму датчика для кожного параметра
NOISE_STD = {
    "air_temperature": 0.2,
    "air_humidity": 1.5,
    "soil_temperature": 0.1,
    "soil_moisture": 0.3,
    "leaf_wetness": 2.0,
    "precipitation": 0.0,
    "wind_speed": 0.4,
    "solar_radiation": 10.0,
}

PHYSICAL_RANGE = {
    "air_temperature": (-50.0, 60.0),
    "air_humidity": (0.0, 100.0),
    "soil_temperature": (-30.0, 50.0),
    "soil_moisture": (0.0, 100.0),
    "leaf_wetness": (0.0, 100.0),
    "precipitation": (0.0, 100.0),
    "wind_speed": (0.0, 60.0),
    "solar_radiation": (0.0, 1500.0),
}


def _doy(t: np.ndarray) -> np.ndarray:
    """День року (дробовий) для часу в секундах Unix."""
    return ((t / DAY) % YEAR_DAYS) + 1.0


def _local_hour(t: np.ndarray) -> np.ndarray:
    return ((t / 3600.0) + LOCAL_OFFSET_H) % 24.0


def _season(doy: np.ndarray, phase_day: float) -> np.ndarray:
    return np.sin(2 * np.pi * (doy - phase_day) / YEAR_DAYS)


@dataclass(frozen=True)
class FieldClimate:
    """Синоптична мінливість погоди над полем (спільна для всіх вузлів поля)."""

    seed: int

    def _rng(self, salt: int) -> np.random.Generator:
        return np.random.default_rng([self.seed, salt])

    def anomaly(self, t: np.ndarray) -> np.ndarray:
        """Повільні відхилення температури від норми, °C (періоди 2.7, 5.3, 11 діб)."""
        phases = self._rng(1).uniform(0, 2 * np.pi, 3)
        days = t / DAY
        return (
            2.0 * np.sin(2 * np.pi * days / 2.7 + phases[0])
            + 1.5 * np.sin(2 * np.pi * days / 5.3 + phases[1])
            + 1.2 * np.sin(2 * np.pi * days / 11.0 + phases[2])
        )

    def rain_rate(self, t: np.ndarray) -> np.ndarray:
        """Інтенсивність опадів, мм/год. Події дощу детерміновані для кожної доби."""
        days = np.floor(t / DAY).astype(np.int64)
        rate = np.zeros_like(t, dtype=float)
        for day in np.unique(days):
            rng = self._rng(int(day) + 1000)
            if rng.random() >= 0.22:
                continue
            start = day * DAY + rng.uniform(0, DAY)
            end = start + rng.uniform(1, 6) * 3600
            intensity = rng.uniform(0.3, 3.0)
            rate[(t >= start) & (t < end)] = intensity
        return rate

    def soil_water_input(self, t: np.ndarray) -> np.ndarray:
        """Накопичений вплив опадів на вологість ґрунту з експоненційним затуханням (τ=3 доби)."""
        start = np.floor(t.min() / 3600) * 3600 - 10 * DAY
        hours = np.arange(start, t.max() + 3600, 3600.0)
        rain = self.rain_rate(hours)  # мм за годину
        decay = np.exp(-1.0 / (3 * 24))
        acc = np.empty_like(rain)
        level = 0.0
        for i, r in enumerate(rain):
            level = level * decay + r
            acc[i] = level
        return np.interp(t, hours, acc)


def generate(
    parameter: str,
    t: np.ndarray,
    climate: FieldClimate,
    node_seed: int,
    *,
    noise_scale: float = 1.0,
    interval_s: float = 600.0,
) -> np.ndarray:
    """Значення параметра в моменти t (секунди Unix, UTC)."""
    rng = np.random.default_rng([climate.seed, node_seed, PARAMETERS.index(parameter)])
    noise = rng.normal(0.0, NOISE_STD[parameter] * noise_scale, size=t.shape)
    doy, hour = _doy(t), _local_hour(t)
    anomaly = climate.anomaly(t)
    node_offset = np.random.default_rng([climate.seed, node_seed]).normal(0, 0.3)

    t_mean = 9.5 + 13.5 * _season(doy, 110)
    amplitude = 4.0 + 3.0 * _season(doy, 80)
    diurnal = np.sin(2 * np.pi * (hour - 9) / 24)
    rain = climate.rain_rate(t)
    raining = rain > 0

    if parameter == "air_temperature":
        v = t_mean + amplitude * diurnal + anomaly + node_offset - 1.5 * raining
    elif parameter == "air_humidity":
        v = 72 - 18 * diurnal - 1.2 * anomaly + 20 * raining
    elif parameter == "soil_temperature":
        v = t_mean + 0.35 * amplitude * np.sin(2 * np.pi * (hour - 12) / 24) + 0.5 * anomaly
        v = np.maximum(v, -12.0)
    elif parameter == "soil_moisture":
        base = 27 + 6 * np.cos(2 * np.pi * (doy - 30) / YEAR_DAYS) - 0.4 * np.maximum(anomaly, 0)
        v = base + 0.8 * climate.soil_water_input(t) + 2 * node_offset
    elif parameter == "leaf_wetness":
        humidity = 72 - 18 * diurnal - 1.2 * anomaly + 20 * raining
        v = np.clip((humidity - 80) * 6, 0, 100)
        v = np.where(raining, 100.0, v)
    elif parameter == "precipitation":
        v = rain * interval_s / 3600.0
    elif parameter == "wind_speed":
        v = 3.0 + 1.5 * np.sin(2 * np.pi * (hour - 14) / 24) + 0.5 * np.abs(anomaly)
        v = v + rng.gamma(2.0, 0.5, size=t.shape) - 1.0
    elif parameter == "solar_radiation":
        day_len = 12 + 3.8 * _season(doy, 80)
        sunrise = 12.5 - day_len / 2
        elevation = np.clip(np.sin(np.pi * (hour - sunrise) / day_len), 0, None)
        elevation = np.where((hour > sunrise) & (hour < sunrise + day_len), elevation, 0.0)
        s_max = 480 + 380 * _season(doy, 80)
        v = s_max * elevation * np.where(raining, 0.3, 0.9)
    else:
        raise ValueError(f"unknown parameter {parameter}")

    if parameter == "precipitation":
        return np.round(v, 2)
    lo, hi = PHYSICAL_RANGE[parameter]
    return np.round(np.clip(v + noise, lo, hi), 2)

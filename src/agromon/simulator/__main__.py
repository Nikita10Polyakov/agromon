"""Симулятор телеметрії базової станції.

Отримує перелік датчиків через API довідників і надсилає вимірювання пакетами
так само, як це робила б базова станція польової IoT-мережі.

Приклади:
    # історія за 7 діб з деградацією даних
    python -m agromon.simulator backfill --days 7 --profile degraded
    # потік у реальному часі кожні 60 с із заморозком на полі 1 протягом 40 хв
    python -m agromon.simulator live --interval 60 --event frost:1:40
"""

import argparse
import contextlib
import logging
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass

import httpx
import numpy as np

from agromon.simulator.model import FieldClimate, generate
from agromon.simulator.scenarios import (
    PROFILES,
    Degradation,
    Event,
    apply_event,
    inject_outliers,
    keep_mask,
    profile,
)

log = logging.getLogger("agromon.simulator")


@dataclass(frozen=True)
class SensorRef:
    code: str
    parameter: str
    field_id: int
    node_id: int


@dataclass
class Record:
    sensor: str
    ts: float
    value: float

    def as_json(self) -> dict[str, object]:
        iso = np.datetime_as_string(np.datetime64(int(self.ts), "s"), unit="s") + "Z"
        return {"sensor": self.sensor, "ts": iso, "value": self.value}


def fetch_sensors(client: httpx.Client) -> list[SensorRef]:
    sensors: list[SensorRef] = []
    for field in client.get("/api/v1/fields").raise_for_status().json():
        detail = client.get(f"/api/v1/fields/{field['id']}").raise_for_status().json()
        for node in detail["nodes"]:
            for s in node["sensors"]:
                if s["active"]:
                    sensors.append(
                        SensorRef(s["code"], s["parameter_code"], field["id"], node["id"])
                    )
    return sensors


class Generator:
    def __init__(
        self,
        sensors: list[SensorRef],
        deg: Degradation,
        events: list[Event],
        seed: int,
        interval_s: int,
    ) -> None:
        self.sensors = sensors
        self.deg = deg
        self.events = events
        self.seed = seed
        self.interval_s = interval_s
        self.rng = np.random.default_rng(seed)

    def records(self, t: np.ndarray) -> list[Record]:
        out: list[Record] = []
        for s in self.sensors:
            climate = FieldClimate(seed=self.seed * 1000 + s.field_id)
            values = generate(
                s.parameter,
                t,
                climate,
                s.node_id,
                noise_scale=self.deg.noise_scale,
                interval_s=self.interval_s,
            )
            values = apply_event(values, t, s.parameter, s.field_id, self.events, self.rng)
            values = inject_outliers(values, s.parameter, self.deg, self.rng)
            keep = keep_mask(t, self.deg, self.rng)
            out.extend(
                Record(s.code, float(ts), float(v))
                for ts, v in zip(t[keep], values[keep], strict=True)
            )
        out.sort(key=lambda r: r.ts)
        if self.deg.duplicate_rate > 0 and out:
            dup_idx = np.flatnonzero(self.rng.random(len(out)) < self.deg.duplicate_rate)
            out.extend(out[i] for i in dup_idx)  # повторно надіслані вимірювання
        return out


class Sender:
    def __init__(self, client: httpx.Client, key: str, batch_size: int) -> None:
        self.client = client
        self.key = key
        self.batch_size = batch_size
        self.stats: Counter[str] = Counter()

    def send(self, records: list[Record]) -> None:
        for chunk in _chunks(records, self.batch_size):
            body = {"measurements": [r.as_json() for r in chunk]}
            for attempt in range(5):
                try:
                    resp = self.client.post(
                        "/api/v1/telemetry", json=body, headers={"X-API-Key": self.key}
                    )
                    resp.raise_for_status()
                    break
                except httpx.HTTPError as exc:
                    log.warning("send failed (attempt %s): %s", attempt + 1, exc)
                    time.sleep(2**attempt)
            else:
                self.stats["lost_batches"] += 1
                continue
            result = resp.json()
            self.stats["sent"] += len(chunk)
            for k in ("stored", "duplicates", "suspect"):
                self.stats[k] += result[k]
            self.stats["rejected"] += len(result["rejected"])


def _chunks(items: list[Record], n: int) -> Iterator[list[Record]]:
    for i in range(0, len(items), n):
        yield items[i : i + n]


def parse_event(spec: str, now: float) -> Event:
    """kind:field_id:minutes - подія, що починається зараз (або minutes тому для backfill)."""
    kind, field, minutes = spec.split(":")
    return Event(
        kind=kind,
        field_id=int(field),
        start=now - 60 * float(minutes) / 2,
        end=now + 60 * float(minutes) / 2,
    )


def run_backfill(args: argparse.Namespace, gen: Generator, sender: Sender) -> None:
    end = np.floor(time.time() / args.interval) * args.interval
    t = np.arange(end - args.days * 86400, end + 1, args.interval, dtype=float)
    # генеруємо по добі, щоб не тримати в пам'яті весь масив записів
    for day_start in np.arange(t[0], t[-1] + 1, 86400.0):
        chunk_t = t[(t >= day_start) & (t < day_start + 86400)]
        sender.send(gen.records(chunk_t))
        log.info("day sent: %s", dict(sender.stats))


def run_live(args: argparse.Namespace, gen: Generator, sender: Sender) -> None:
    delayed: list[Record] = []
    while True:
        tick = np.floor(time.time() / args.interval) * args.interval
        records = gen.records(np.array([tick], dtype=float))
        late = gen.rng.random(len(records)) < args.delay_rate
        to_send = delayed + [r for r, d in zip(records, late, strict=True) if not d]
        delayed = [r for r, d in zip(records, late, strict=True) if d]
        sender.send(to_send)
        log.info("tick sent %d records; totals %s", len(to_send), dict(sender.stats))
        time.sleep(max(1.0, tick + args.interval - time.time()))


def main() -> None:
    parser = argparse.ArgumentParser(prog="agromon.simulator")
    parser.add_argument("mode", choices=["backfill", "live"])
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument("--key", default="demo-key", help="ключ базової станції")
    parser.add_argument("--interval", type=int, default=600, help="інтервал вимірювань, с")
    parser.add_argument("--days", type=float, default=7, help="глибина історії (backfill)")
    parser.add_argument("--profile", choices=sorted(PROFILES), default="nominal")
    parser.add_argument("--gap-rate", type=float)
    parser.add_argument("--noise-scale", type=float)
    parser.add_argument("--outlier-rate", type=float)
    parser.add_argument(
        "--delay-rate",
        type=float,
        default=0.0,
        help="частка вимірювань, що надходять із затримкою (live)",
    )
    parser.add_argument(
        "--event",
        action="append",
        default=[],
        help="критична подія kind:field_id:minutes, kind: frost|drought|heat|wet_leaves",
    )
    parser.add_argument("--batch-size", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    overrides = {
        k: v
        for k, v in {
            "gap_rate": args.gap_rate,
            "noise_scale": args.noise_scale,
            "outlier_rate": args.outlier_rate,
        }.items()
        if v is not None
    }
    deg = profile(args.profile, **overrides)
    now = time.time()
    events = [parse_event(e, now) for e in args.event]
    with httpx.Client(base_url=args.api, timeout=60) as client:
        sensors = fetch_sensors(client)
        log.info("sensors: %d, profile: %s, events: %s", len(sensors), deg, events)
        gen = Generator(sensors, deg, events, args.seed, args.interval)
        sender = Sender(client, args.key, args.batch_size)
        with contextlib.suppress(KeyboardInterrupt):
            (run_backfill if args.mode == "backfill" else run_live)(args, gen, sender)
    log.info("done: %s", dict(sender.stats))


if __name__ == "__main__":
    main()

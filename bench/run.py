"""Порівняльне дослідження способів зберігання часових рядів телеметрії в PostgreSQL.

Варіанти (кожен в окремій схемі однієї бази даних):
  plain       - звичайна таблиця з первинним ключем (sensor_id, ts),
                агрегати обчислюються під час запиту;
  partitioned - таблиця, секціонована за часом помісячно,
                агрегати обчислюються під час запиту;
  preagg      - секціонована таблиця + годинні й добові агрегати,
                що оновлюються під час запису (як у серверній частині системи).

Показники: швидкість запису через той самий SQL, що використовує застосунок;
час виконання типових аналітичних запитів (медіана і 95-й процентиль);
обсяг займаної дискової пам'яті.

Приклад:
    python bench/run.py --dsn postgresql://agromon:agromon@localhost:5432/agromon_bench \\
        --fields 100 --days 90
"""

import argparse
import json
import os
import platform
import random
import re
import statistics
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agromon.telemetry.service import INGEST_SQL  # noqa: E402

VARIANTS = ("plain", "partitioned", "preagg")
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
NODES_PER_FIELD = 4
INTERVAL = timedelta(minutes=10)


def _psycopg_sql(sql: str) -> str:
    """SQL застосунку (параметри :name) у формат psycopg (%(name)s)."""
    return re.sub(r"(?<!:):(\w+)", r"%(\1)s", sql)


APP_INGEST = _psycopg_sql(INGEST_SQL)
RAW_INGEST = _psycopg_sql("""
    INSERT INTO measurements (sensor_id, ts, value, is_valid, received_at)
    SELECT sensor_id, ts, value, is_valid, :received_at FROM unnest(
        CAST(:sensor_ids AS integer[]), CAST(:ts AS timestamptz[]),
        CAST(:values AS double precision[]), CAST(:valid AS boolean[])
    ) AS t(sensor_id, ts, value, is_valid)
    ORDER BY sensor_id, ts
    ON CONFLICT (sensor_id, ts) DO NOTHING
""")

# детерміноване значення: добовий хід + псевдовипадкова складова (без random())
VALUE_EXPR = """
    10 + 8 * sin(extract(epoch FROM ts) / 13751.0 + s.id)
       + 3 * (sin(extract(epoch FROM ts) * 12.9898 + s.id * 78.233) * 43758.5453
              - floor(sin(extract(epoch FROM ts) * 12.9898 + s.id * 78.233) * 43758.5453))
"""


@dataclass
class Config:
    dsn: str
    fields: int
    days: int
    write_days: float
    batch_size: int
    runs: int
    warmup: int
    seed: int
    end: datetime
    variants: list[str]

    @property
    def start(self) -> datetime:
        return self.end - timedelta(days=self.days)

    @property
    def sensors(self) -> int:
        return self.fields * NODES_PER_FIELD * len(PARAMETERS)


@dataclass
class VariantResult:
    variant: str
    rows: int = 0
    bulk_load_s: float = 0.0
    write_empty_rows_per_s: float = 0.0
    write_full_rows_per_s: float = 0.0
    storage_bytes: dict[str, int] = field(default_factory=dict)
    queries: dict[str, dict[str, float]] = field(default_factory=dict)


# ------------------------------------------------------------------ схеми


def ddl(variant: str, cfg: Config) -> list[str]:
    raw = """CREATE TABLE measurements (
        sensor_id integer NOT NULL, ts timestamptz NOT NULL, value double precision NOT NULL,
        is_valid boolean NOT NULL, received_at timestamptz NOT NULL,
        PRIMARY KEY (sensor_id, ts))"""
    if variant == "plain":
        return [raw]
    stmts = [
        raw + " PARTITION BY RANGE (ts)",
        "CREATE TABLE measurements_default PARTITION OF measurements DEFAULT",
    ]
    month = cfg.start.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last = cfg.end + timedelta(days=cfg.write_days + 1)
    while month < last:
        nxt = (month + timedelta(days=32)).replace(day=1)
        stmts.append(
            f"CREATE TABLE measurements_p{month:%Y_%m} PARTITION OF measurements "
            f"FOR VALUES FROM ('{month.isoformat()}') TO ('{nxt.isoformat()}')"
        )
        month = nxt
    if variant == "preagg":
        for name in ("measurements_hourly", "measurements_daily"):
            stmts.append(f"""CREATE TABLE {name} (
                sensor_id integer NOT NULL, bucket timestamptz NOT NULL,
                min_value double precision NOT NULL, max_value double precision NOT NULL,
                sum_value double precision NOT NULL, count bigint NOT NULL,
                PRIMARY KEY (sensor_id, bucket))""")
    return stmts


def setup(conn: psycopg.Connection[Any], cfg: Config) -> None:
    with conn.cursor() as cur:
        cur.execute("DROP SCHEMA IF EXISTS bench_meta CASCADE")
        cur.execute("CREATE SCHEMA bench_meta")
        cur.execute("""CREATE TABLE bench_meta.sensors (
            id integer PRIMARY KEY, field_id integer NOT NULL, parameter_code text NOT NULL)""")
        rows = []
        sid = 0
        for f in range(1, cfg.fields + 1):
            for _ in range(NODES_PER_FIELD):
                for p in PARAMETERS:
                    sid += 1
                    rows.append((sid, f, p))
        cur.executemany("INSERT INTO bench_meta.sensors VALUES (%s, %s, %s)", rows)
        cur.execute("CREATE INDEX ON bench_meta.sensors (field_id, parameter_code)")
        for v in cfg.variants:
            cur.execute(f"DROP SCHEMA IF EXISTS bench_{v} CASCADE")
            cur.execute(f"CREATE SCHEMA bench_{v}")
            cur.execute(f"SET search_path TO bench_{v}, bench_meta")
            for stmt in ddl(v, cfg):
                cur.execute(stmt)
    conn.commit()


def use(conn: psycopg.Connection[Any], variant: str) -> None:
    conn.execute(f"SET search_path TO bench_{variant}, bench_meta")


# ------------------------------------------------------------------ наповнення


def bulk_load(conn: psycopg.Connection[Any], cfg: Config, variant: str) -> tuple[int, float]:
    """Наповнення історією: по добі, у порядку надходження (час, потім датчик)."""
    use(conn, variant)
    started = time.perf_counter()
    day = cfg.start
    while day < cfg.end:
        nxt = min(day + timedelta(days=1), cfg.end)
        conn.execute(
            f"""INSERT INTO measurements (sensor_id, ts, value, is_valid, received_at)
                SELECT s.id, ts, {VALUE_EXPR}, true, ts
                FROM generate_series(%(a)s, %(b)s - interval '1 second', %(step)s) ts
                CROSS JOIN sensors s ORDER BY ts, s.id""",
            {"a": day, "b": nxt, "step": INTERVAL},
        )
        if variant == "preagg":
            for table, unit in (("measurements_hourly", "hour"), ("measurements_daily", "day")):
                conn.execute(
                    f"""INSERT INTO {table} AS a
                        SELECT sensor_id, date_trunc('{unit}', ts, 'UTC'), min(value),
                               max(value), sum(value), count(*)
                        FROM measurements WHERE ts >= %(a)s AND ts < %(b)s AND is_valid
                        GROUP BY 1, 2
                        ON CONFLICT (sensor_id, bucket) DO UPDATE SET
                          min_value = LEAST(a.min_value, EXCLUDED.min_value),
                          max_value = GREATEST(a.max_value, EXCLUDED.max_value),
                          sum_value = a.sum_value + EXCLUDED.sum_value,
                          count = a.count + EXCLUDED.count""",
                    {"a": day, "b": nxt},
                )
        conn.commit()
        day = nxt
    elapsed = time.perf_counter() - started
    rows = conn.execute("SELECT count(*) FROM measurements").fetchone()[0]  # type: ignore[index]
    return int(rows), elapsed


def vacuum(dsn: str, variant: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute(f"SET search_path TO bench_{variant}, bench_meta")
        c.execute("VACUUM ANALYZE")


def write_batches(cfg: Config, start: datetime, days: float, seed: int) -> list[dict[str, Any]]:
    """Пакети, як їх надсилає базова станція: по моменту часу для всіх датчиків."""
    rnd = random.Random(seed)
    params: list[dict[str, Any]] = []
    ids: list[int] = []
    ts: list[datetime] = []
    values: list[float] = []
    t = start
    end = start + timedelta(days=days)
    while t < end:
        for sid in range(1, cfg.sensors + 1):
            ids.append(sid)
            ts.append(t)
            values.append(round(rnd.uniform(-5, 30), 2))
            if len(ids) == cfg.batch_size:
                params.append(_batch(ids, ts, values))
                ids, ts, values = [], [], []
        t += INTERVAL
    if ids:
        params.append(_batch(ids, ts, values))
    return params


def _batch(ids: list[int], ts: list[datetime], values: list[float]) -> dict[str, Any]:
    return {
        "sensor_ids": ids,
        "ts": ts,
        "values": values,
        "valid": [True] * len(ids),
        "received_at": datetime.now(UTC),
    }


def measure_write(
    conn: psycopg.Connection[Any], variant: str, batches: list[dict[str, Any]]
) -> float:
    use(conn, variant)
    sql = APP_INGEST if variant == "preagg" else RAW_INGEST
    n = sum(len(b["sensor_ids"]) for b in batches)
    started = time.perf_counter()
    for b in batches:
        conn.execute(sql, b)  # type: ignore[arg-type]
        conn.commit()  # окрема транзакція на пакет, як у застосунку
    return n / (time.perf_counter() - started)


# ------------------------------------------------------------------ запити

ON_THE_FLY = {
    "Q2_sensor_hourly_7d": """
        SELECT date_trunc('hour', ts, 'UTC') AS b, min(value), max(value), avg(value), count(*)
        FROM measurements WHERE sensor_id = %(sid)s AND ts >= %(a)s AND ts < %(b)s AND is_valid
        GROUP BY 1 ORDER BY 1""",
    "Q3_sensor_daily_all": """
        SELECT date_trunc('day', ts, 'UTC') AS b, min(value), max(value), avg(value), count(*)
        FROM measurements WHERE sensor_id = %(sid)s AND ts >= %(a)s AND ts < %(b)s AND is_valid
        GROUP BY 1 ORDER BY 1""",
    "Q4_field_param_daily_30d": """
        SELECT date_trunc('day', m.ts, 'UTC') AS b, min(m.value), max(m.value), avg(m.value),
               count(*)
        FROM measurements m JOIN sensors s ON s.id = m.sensor_id
        WHERE s.field_id = %(fid)s AND s.parameter_code = %(param)s
          AND m.ts >= %(a)s AND m.ts < %(b)s AND m.is_valid
        GROUP BY 1 ORDER BY 1""",
    "Q5_enterprise_daily_7d": """
        SELECT s.parameter_code, date_trunc('day', m.ts, 'UTC') AS b, avg(m.value)
        FROM measurements m JOIN sensors s ON s.id = m.sensor_id
        WHERE m.ts >= %(a)s AND m.ts < %(b)s AND m.is_valid
        GROUP BY 1, 2 ORDER BY 1, 2""",
}

PRE_AGG = {
    "Q2_sensor_hourly_7d": """
        SELECT bucket, min_value, max_value, sum_value / count, count FROM measurements_hourly
        WHERE sensor_id = %(sid)s AND bucket >= %(a)s AND bucket < %(b)s ORDER BY bucket""",
    "Q3_sensor_daily_all": """
        SELECT bucket, min_value, max_value, sum_value / count, count FROM measurements_daily
        WHERE sensor_id = %(sid)s AND bucket >= %(a)s AND bucket < %(b)s ORDER BY bucket""",
    "Q4_field_param_daily_30d": """
        SELECT a.bucket, min(a.min_value), max(a.max_value), sum(a.sum_value) / sum(a.count),
               sum(a.count)
        FROM measurements_daily a JOIN sensors s ON s.id = a.sensor_id
        WHERE s.field_id = %(fid)s AND s.parameter_code = %(param)s
          AND a.bucket >= %(a)s AND a.bucket < %(b)s
        GROUP BY 1 ORDER BY 1""",
    "Q5_enterprise_daily_7d": """
        SELECT s.parameter_code, a.bucket, sum(a.sum_value) / sum(a.count)
        FROM measurements_daily a JOIN sensors s ON s.id = a.sensor_id
        WHERE a.bucket >= %(a)s AND a.bucket < %(b)s
        GROUP BY 1, 2 ORDER BY 1, 2""",
}

COMMON = {
    "Q1_sensor_raw_1d": """
        SELECT ts, value, is_valid FROM measurements
        WHERE sensor_id = %(sid)s AND ts >= %(a)s AND ts < %(b)s ORDER BY ts""",
    "Q6_field_state": """
        SELECT s.id, m.ts, m.value FROM sensors s
        LEFT JOIN LATERAL (SELECT ts, value FROM measurements
                           WHERE sensor_id = s.id ORDER BY ts DESC LIMIT 1) m ON true
        WHERE s.field_id = %(fid)s ORDER BY s.id""",
}

QUERY_NAMES = (
    "Q1_sensor_raw_1d",
    "Q2_sensor_hourly_7d",
    "Q3_sensor_daily_all",
    "Q4_field_param_daily_30d",
    "Q5_enterprise_daily_7d",
    "Q6_field_state",
)


def query_sql(variant: str, name: str) -> str:
    if name in COMMON:
        return COMMON[name]
    return (PRE_AGG if variant == "preagg" else ON_THE_FLY)[name]


def query_params(name: str, cfg: Config, rnd: random.Random) -> dict[str, Any]:
    end = cfg.end
    day = lambda n: end - timedelta(days=n)  # noqa: E731
    sid = rnd.randint(1, cfg.sensors)
    fid = rnd.randint(1, cfg.fields)
    param = rnd.choice(PARAMETERS)
    if name == "Q1_sensor_raw_1d":
        a = day(rnd.randint(1, cfg.days)).replace(hour=0, minute=0, second=0, microsecond=0)
        return {"sid": sid, "a": a, "b": a + timedelta(days=1)}
    if name == "Q2_sensor_hourly_7d":
        return {"sid": sid, "a": day(7), "b": end}
    if name == "Q3_sensor_daily_all":
        return {"sid": sid, "a": cfg.start, "b": end}
    if name == "Q4_field_param_daily_30d":
        return {"fid": fid, "param": param, "a": day(30), "b": end}
    if name == "Q5_enterprise_daily_7d":
        return {"a": day(7), "b": end}
    return {"fid": fid}


def measure_queries(
    conn: psycopg.Connection[Any], variant: str, cfg: Config, out_dir: Path
) -> dict[str, dict[str, float]]:
    use(conn, variant)
    results: dict[str, dict[str, float]] = {}
    for name in QUERY_NAMES:
        sql = query_sql(variant, name)
        rnd = random.Random(cfg.seed)  # однакові параметри для всіх варіантів
        params = [query_params(name, cfg, rnd) for _ in range(cfg.warmup + cfg.runs)]
        times = []
        for i, p in enumerate(params):
            started = time.perf_counter()
            conn.execute(sql, p).fetchall()
            elapsed = (time.perf_counter() - started) * 1000
            if i >= cfg.warmup:
                times.append(elapsed)
        conn.commit()
        times.sort()
        results[name] = {
            "median_ms": round(statistics.median(times), 3),
            "p95_ms": round(times[max(0, int(len(times) * 0.95) - 1)], 3),
            "min_ms": round(times[0], 3),
        }
        plan = conn.execute("EXPLAIN (ANALYZE, BUFFERS) " + sql, params[-1]).fetchall()
        conn.commit()
        (out_dir / f"plan_{variant}_{name}.txt").write_text(
            "\n".join(r[0] for r in plan), encoding="utf-8"
        )
        print(
            f"  {name:28s} median {results[name]['median_ms']:9.2f} ms   "
            f"p95 {results[name]['p95_ms']:9.2f} ms"
        )
    return results


def storage(conn: psycopg.Connection[Any], variant: str) -> dict[str, int]:
    def size(sql: str) -> int:
        return int(conn.execute(sql).fetchone()[0] or 0)  # type: ignore[index]

    if variant == "plain":
        out = {
            "raw_table": size("SELECT pg_table_size('bench_plain.measurements')"),
            "raw_indexes": size("SELECT pg_indexes_size('bench_plain.measurements')"),
        }
    else:
        leaf = (
            f"SELECT {{fn}}(relid) FROM pg_partition_tree('bench_{variant}.measurements') "
            f"WHERE isleaf"
        )
        out = {
            "raw_table": size(f"SELECT sum(x) FROM ({leaf.format(fn='pg_table_size')}) t(x)"),
            "raw_indexes": size(f"SELECT sum(x) FROM ({leaf.format(fn='pg_indexes_size')}) t(x)"),
        }
    if variant == "preagg":
        out["aggregates"] = size(
            "SELECT pg_total_relation_size('bench_preagg.measurements_hourly') + "
            "pg_total_relation_size('bench_preagg.measurements_daily')"
        )
    out["total"] = sum(out.values())
    return out


# ------------------------------------------------------------------ запуск


def environment(conn: psycopg.Connection[Any]) -> dict[str, Any]:
    settings = {}
    for name in (
        "shared_buffers",
        "work_mem",
        "effective_cache_size",
        "max_parallel_workers",
        "max_parallel_workers_per_gather",
        "jit",
    ):
        settings[name] = conn.execute(f"SHOW {name}").fetchone()[0]  # type: ignore[index]
    mem = None
    if Path("/proc/meminfo").exists():
        first = Path("/proc/meminfo").read_text().splitlines()[0]
        mem = first.split(":")[1].strip()
    return {
        "postgres": conn.execute("SELECT version()").fetchone()[0],  # type: ignore[index]
        "settings": settings,
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "cpu_count": os.cpu_count(),
        "memory": mem,
    }


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument(
        "--dsn",
        default=os.environ.get(
            "BENCH_DSN", "postgresql://agromon:agromon@localhost:5432/agromon_bench"
        ),
    )
    ap.add_argument("--fields", type=int, default=100)
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument(
        "--write-days",
        type=float,
        default=0.5,
        help="обсяг даних для вимірювання швидкості запису, діб",
    )
    ap.add_argument("--batch-size", type=int, default=1000)
    ap.add_argument("--runs", type=int, default=30)
    ap.add_argument("--warmup", type=int, default=3)
    ap.add_argument("--seed", type=int, default=2026)
    ap.add_argument("--variants", nargs="+", choices=VARIANTS, default=list(VARIANTS))
    ap.add_argument("--out", default="bench/results")
    args = ap.parse_args()

    end = datetime(2026, 10, 1, tzinfo=UTC)  # фіксована дата - відтворюваність (НФВ.8)
    cfg = Config(
        dsn=args.dsn,
        fields=args.fields,
        days=args.days,
        write_days=args.write_days,
        batch_size=args.batch_size,
        runs=args.runs,
        warmup=args.warmup,
        seed=args.seed,
        end=end,
        variants=args.variants,
    )
    out_dir = Path(args.out) / datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)
    print(
        f"sensors: {cfg.sensors}, rows per variant: "
        f"{cfg.sensors * cfg.days * 144:,}, output: {out_dir}"
    )

    results: list[VariantResult] = []
    with psycopg.connect(cfg.dsn) as conn:
        env = environment(conn)
        setup(conn, cfg)
        # запис у порожню таблицю: з моменту cfg.start, далі ці дані перезапишуться
        write_start = cfg.end
        batches = write_batches(cfg, write_start, cfg.write_days, cfg.seed)
        for v in cfg.variants:
            print(f"[{v}]")
            r = VariantResult(variant=v)
            empty_batches = write_batches(cfg, cfg.start, cfg.write_days, cfg.seed)
            r.write_empty_rows_per_s = round(measure_write(conn, v, empty_batches))
            use(conn, v)
            conn.execute("TRUNCATE measurements")
            if v == "preagg":
                conn.execute("TRUNCATE measurements_hourly, measurements_daily")
            conn.commit()
            print(f"  write (empty table): {r.write_empty_rows_per_s:,.0f} rows/s")
            r.rows, r.bulk_load_s = bulk_load(conn, cfg, v)
            vacuum(cfg.dsn, v)
            print(f"  bulk load: {r.rows:,} rows in {r.bulk_load_s:.1f} s")
            r.write_full_rows_per_s = round(measure_write(conn, v, batches))
            vacuum(cfg.dsn, v)
            print(f"  write (full table): {r.write_full_rows_per_s:,.0f} rows/s")
            r.storage_bytes = storage(conn, v)
            print(f"  storage: {r.storage_bytes}")
            r.queries = measure_queries(conn, v, cfg, out_dir)
            results.append(r)

    report = {
        "config": {
            k: (v.isoformat() if isinstance(v, datetime) else v)
            for k, v in asdict(cfg).items()
            if k != "dsn"
        },
        "environment": env,
        "results": [asdict(r) for r in results],
    }
    (out_dir / "results.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"saved {out_dir / 'results.json'}")


if __name__ == "__main__":
    main()

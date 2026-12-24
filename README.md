# Agromon

[![CI](https://github.com/Nikita10Polyakov/agromon/actions/workflows/ci.yml/badge.svg)](https://github.com/Nikita10Polyakov/agromon/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12-blue)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-336791)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

Backend for an agricultural IoT monitoring system. It ingests sensor telemetry from field
base stations, cleans and stores it as time series in PostgreSQL, raises alerts on sustained
threshold breaches, and asks an LLM to turn the field's actual data into recommendations for
the agronomist.

Built as my master's thesis at Dnipro University of Technology (2026, graded 95/100), including
a measured comparison of three ways to store time series in plain PostgreSQL.

![Agronomist dashboard](docs/dashboard.png)

*Read-only agronomist dashboard (UI in Ukrainian): current readings, a 7-day chart with the
rule threshold, the AI risk level and active alerts.*

## Highlights

- **Ingestion that tolerates dirty field data.** Batches are written with a single SQL statement:
  duplicates are dropped by the `(sensor_id, ts)` key (`ON CONFLICT DO NOTHING`), out-of-range
  or future-dated values are kept but flagged, and hourly/daily aggregates are updated
  incrementally in the same transaction.
- **Threshold rules that don't fire on gaps.** An alert needs the condition to hold for the
  whole duration τ. A *boundary measurement* before the window and a freshness limit stop a
  single reading after a data gap from raising a false alarm (the first version had exactly
  that bug, caught by tests).
- **Rules decide, the LLM explains.** Deterministic rules detect the threat; the model only
  gets compact, factual context (7-day aggregates, active alerts, data-quality share, weather
  forecast from Open-Meteo) and must answer with a strict JSON schema. Invalid answers are
  never stored.
- **Resilient integrations.** Retries, a circuit breaker and a forecast cache; alerts are
  created even when the LLM or weather service is down.
- **Benchmarked storage design** - see below.

## Tech stack

Python 3.12 · FastAPI · SQLAlchemy 2 (async) · PostgreSQL 16 · Alembic · Pydantic v2 · httpx ·
Jinja2 + Chart.js · Docker Compose · pytest · mypy (strict) · ruff · GitHub Actions

## Architecture

A modular monolith: one codebase and one Docker image, run as two processes.

- **api** (FastAPI): telemetry ingestion, time-series queries, catalog, rules, recommendations,
  dashboard.
- **worker**: periodic jobs - rule evaluation, missing-data detection, the recommendation
  queue (stored in PostgreSQL, claimed with `FOR UPDATE SKIP LOCKED`) and creating future
  monthly partitions.

```
station --POST /telemetry--> api --> quality flag --> idempotent insert + aggregates
                                                         |
                                              threshold rules --> alert --> request
                                                                               |
         dashboard <-- recommendation <-- LLM (JSON schema) <-- context <-- worker
```

| Module | Responsibility |
|---|---|
| `catalog` | fields, crops, nodes, sensors, parameters, base stations |
| `telemetry` | batch ingestion, quality flag, idempotent writes, aggregates, queries |
| `rules` | threshold rules, alerts, missing-data detection |
| `recommendations` | LLM context, request queue, stored responses and metadata |
| `integrations` | Open-Meteo, OpenAI-compatible LLM, retries, circuit breaker |
| `dashboard` | read-only agronomist UI |
| `simulator` | synthetic telemetry with configurable degradation and events |

## Benchmark: storing sensor time series in PostgreSQL

Three designs were compared on identical data: 100 fields, 3,200 sensors, one reading every
10 minutes for 90 days - **41.5 million measurements** per variant, six typical queries, 30
runs each.

![Benchmark results](docs/benchmark.png)

| Metric | Plain table | Partitioned by month | Partitioned + pre-aggregated |
|---|---:|---:|---:|
| Write throughput, measurements/s | 146,977 | 142,116 | 77,535 |
| Disk usage, MB | 4,361 | 4,358 | 5,140 |
| Q3 daily series, 1 sensor, 90 days (median, ms) | 27.4 | 27.6 | 0.46 |
| Q4 daily series, 1 field, 30 days (median, ms) | 15.7 | 16.1 | 0.20 |
| Q5 daily summary, whole enterprise, 7 days (median, ms) | 1,051 | 847 | 14 |

**Findings**

- Pre-aggregation made analytical queries **60-78× faster**: Q5 reads about 22,400 ready
  daily rows instead of scanning about 3.2 million raw measurements.
- Partitioning on its own barely helped (only Q5, by 19%). Its value here is data management:
  old data can be dropped a whole partition at a time instead of a slow `DELETE`.
- The cost of pre-aggregation is 1.9× slower writes and 18% more disk. Even so, write
  capacity is about **13,000× the load** of a 100-field farm (5.3 measurements/s).

Raw results, `EXPLAIN ANALYZE` plans and charts are in
[`bench/results/20261122-233203`](bench/results/20261122-233203). Run on PostgreSQL 16 in
Docker (WSL2, 32 logical CPUs, ~16 GB RAM); absolute numbers depend on hardware, the ratios
between variants are what matters.

## LLM scenario study

Seven scenarios (frost, drought, long leaf wetness, frost with degraded and heavily degraded
data, two controls) were run end-to-end with `gpt-4o-mini`:

- 7 of 7 answers matched the JSON schema; the risk level matched the scenario in 6 of 7
  (one control case with heavily degraded data was rated high instead of low/medium).
- Alert raised 0.26-0.27 s after the data arrived; recommendation ready in at most 8.3 s
  (generation itself: median 4.1 s).
- About 5,000 input tokens per request; all seven runs cost about $0.007.

Details: [`bench/results/genai-20261206-134335`](bench/results/genai-20261206-134335).

## Quick start

```bash
cp .env.example .env            # LLM_PROVIDER=fake by default, no API key needed
docker compose up -d --build    # db, migrations + demo catalog, api, worker
```

- API docs (Swagger): http://localhost:8000/docs
- Dashboard: http://localhost:8000/ui

Load 7 days of degraded data with a frost event on field 1:

```bash
docker compose run --rm api python -m agromon.simulator backfill \
    --api http://api:8000 --days 7 --profile degraded --event frost:1:120
```

Stream live data every 60 s:

```bash
docker compose --profile sim up -d simulator
```

To use a real model, set `AGROMON_LLM_PROVIDER=openai` and `AGROMON_LLM_API_KEY` in `.env`.
Any OpenAI-compatible Chat Completions API works (`AGROMON_LLM_BASE_URL`).

### Main endpoints

| Method | Path | Description |
|---|---|---|
| POST | `/api/v1/telemetry` | measurement batch, `X-API-Key` header |
| GET | `/api/v1/sensors/{id}/series?from&to&step=raw\|hour\|day` | sensor series |
| GET | `/api/v1/fields/{id}/series?parameter&from&to&step=hour\|day` | field series |
| GET | `/api/v1/fields/{id}/state` | latest readings of a field |
| GET/POST/PATCH/DELETE | `/api/v1/rules` | threshold rules |
| GET | `/api/v1/alerts?field_id&status&kind` | alerts |
| POST | `/api/v1/fields/{id}/recommendations` | request a recommendation (202, queued) |
| GET | `/api/v1/fields/{id}/recommendations/latest` | latest recommendation |

```bash
curl -X POST localhost:8000/api/v1/telemetry -H "X-API-Key: demo-key" \
  -H "Content-Type: application/json" \
  -d '{"measurements":[{"sensor":"F1-N1-air_temperature","ts":"2026-11-12T03:10:00Z","value":-3.4}]}'
```

## Tests and code quality

```bash
docker compose run --rm api pytest -q        # 55 tests against a real PostgreSQL
docker compose run --rm api ruff check src tests
docker compose run --rm api mypy             # strict mode
```

External services are mocked with `respx`. The same checks run in GitHub Actions on every push.

### Reproducing the benchmark

```bash
docker compose run --rm api python bench/run.py \
    --dsn postgresql://agromon:agromon@db:5432/agromon_bench --fields 100 --days 90
docker compose run --rm api python bench/report.py bench/results/<run directory>
```

About 4.5 GB of disk for all three variants at 90 days.

## Notes

- Telemetry is synthetic: the simulator models seasonal and daily cycles, weather swings and
  sensor noise, and injects gaps, outages, outliers and duplicate packets. Data is
  reproducible with a fixed seed. The weather forecast and LLM responses are real.
- Code comments, docstrings and the UI are in Ukrainian, the language of the thesis.
  References such as "formula (2.5)" or "ФВ.3" point to the thesis text. The original
  Ukrainian README is in [`docs/README.uk.md`](docs/README.uk.md).

## Project layout

```
src/agromon/       application code (api, worker, modules above)
migrations/        Alembic migrations (time-partitioned measurements table)
tests/             pytest suite
bench/             storage benchmark and LLM scenario study
docs/              screenshots, diagram sources, Ukrainian README
```

## License

[MIT](LICENSE)

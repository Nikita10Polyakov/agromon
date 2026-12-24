"""Сценарне дослідження взаємодії системи з генеративною моделлю.

Кожен сценарій проходить повний шлях обробки даних:
симульована телеметрія -> приймання та валідація -> агрегація -> порогові правила
-> сповіщення -> заявка на рекомендацію -> контекст C(f) -> генеративна модель
-> перевірка відповіді за JSON-схемою -> збереження.

Для кожного сценарію створюється окреме поле (4 вузли по 8 датчиків), тому сценарії
не впливають один на одного. Скрипт працює з системою лише через HTTP API, так само як
базова станція й агроном, і вимірює час кожного етапу.

Фон температури. У грудні модель симулятора дає природні нічні заморозки близько 20 %
часу, і правило заморозку спрацьовувало б уже під час завантаження історії. Щоб ефект
кожного сценарію був ізольованим, до температури повітря і ґрунту фонових даних
додається зсув --background-offset (за замовчуванням +6 °C). Значення під час подій
задаються діапазонами подій симулятора і зсуву не мають.

Запуск (після docker compose up -d --build, у .env AGROMON_LLM_PROVIDER=openai):
    docker compose run --rm api python bench/genai_scenarios.py --api http://api:8000
"""

import argparse
import csv
import json
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agromon.simulator.model import FieldClimate, generate  # noqa: E402
from agromon.simulator.scenarios import (  # noqa: E402
    Degradation,
    Event,
    apply_event,
    inject_outliers,
    keep_mask,
    profile,
)

PARAMETERS = (
    ("air_temperature", True),
    ("air_humidity", False),
    ("soil_temperature", True),
    ("soil_moisture", False),
    ("leaf_wetness", False),
    ("precipitation", False),
    ("wind_speed", False),
    ("solar_radiation", False),
)
NODES = 4
CROP = "Пшениця озима"


@dataclass(frozen=True)
class Scenario:
    code: str
    title: str
    profile: str
    event: str | None  # вид події симулятора
    event_minutes: int  # тривалість події до моменту останнього вимірювання
    trigger: str  # alert - автоматична заявка за критичним сповіщенням, manual - запит агронома
    expected_risk: tuple[str, ...]


SCENARIOS = (
    Scenario("S1", "Заморозок", "nominal", "frost", 120, "alert", ("high",)),
    Scenario("S2", "Посуха (нестача вологи в ґрунті)", "nominal", "drought", 240, "alert",
             ("high",)),
    Scenario("S3", "Тривале зволоження листя", "nominal", "wet_leaves", 420, "manual",
             ("medium", "high")),
    Scenario("S4", "Заморозок, деградовані дані", "degraded", "frost", 120, "alert", ("high",)),
    Scenario("S5", "Заморозок, сильно деградовані дані", "harsh", "frost", 120, "alert",
             ("medium", "high")),
    Scenario("S6", "Контроль: без подій", "nominal", None, 0, "manual", ("low", "medium")),
    Scenario("S7", "Контроль: сильно деградовані дані", "harsh", None, 0, "manual",
             ("low", "medium")),
)


@dataclass
class Result:
    scenario: str
    title: str
    profile: str
    repeat: int
    field_id: int = 0
    sent: int = 0
    stored: int = 0
    duplicates: int = 0
    suspect: int = 0
    rejected: int = 0
    ingest_s: float = 0.0
    alerts: dict[str, int] = field(default_factory=dict)
    alert_detect_s: float | None = None
    trigger: str = ""
    rec_id: int | None = None
    status: str = "timeout"
    provider: str | None = None
    model: str | None = None
    queue_s: float | None = None
    generation_s: float | None = None
    total_s: float | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    risk_level: str | None = None
    expected_risk: str = ""
    risk_match: bool | None = None
    actions: int | None = None
    urgency: dict[str, int] = field(default_factory=dict)
    numeric_rationale_share: float | None = None
    forecast_in_context: bool | None = None
    suspect_share_context: float | None = None
    error: str | None = None
    response: dict[str, Any] | None = None
    context: dict[str, Any] | None = None


def parse_ts(value: str | None) -> float | None:
    if value is None:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:  # позначки часу сервера в UTC
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def create_field(client: httpx.Client, name: str, crop_id: int, idx: int) -> list[dict[str, Any]]:
    """Створює поле з NODES вузлами по 8 датчиків; повертає перелік датчиків."""
    lat, lon = round(48.30 + 0.03 * idx, 4), round(35.20 + 0.03 * idx, 4)
    fld = client.post(
        "/api/v1/fields",
        json={"name": name, "crop_id": crop_id, "latitude": lat, "longitude": lon, "area_ha": 100},
    ).raise_for_status().json()
    sensors = []
    for j in range(1, NODES + 1):
        node = client.post(
            f"/api/v1/fields/{fld['id']}/nodes",
            json={"code": f"{name}-N{j}", "latitude": lat, "longitude": lon},
        ).raise_for_status().json()
        for param, _ in PARAMETERS:
            s = client.post(
                f"/api/v1/nodes/{node['id']}/sensors",
                json={"code": f"{name}-N{j}-{param}", "parameter_code": param},
            ).raise_for_status().json()
            sensors.append({"code": s["code"], "parameter": param,
                            "field_id": fld["id"], "node_id": node["id"]})
    return sensors


def make_records(
    sensors: list[dict[str, Any]],
    t: np.ndarray,
    deg: Degradation,
    events: list[Event],
    seed: int,
    interval: int,
    offset: float,
) -> list[tuple[str, float, float]]:
    """Те саме, що Generator симулятора, плюс зсув фону температури."""
    rng = np.random.default_rng(seed)
    shifted = {p for p, is_temp in PARAMETERS if is_temp}
    out: list[tuple[str, float, float]] = []
    for s in sensors:
        values = generate(s["parameter"], t, FieldClimate(seed=seed * 1000 + s["field_id"]),
                          s["node_id"], noise_scale=deg.noise_scale, interval_s=interval)
        if s["parameter"] in shifted:
            values = values + offset
        values = apply_event(values, t, s["parameter"], s["field_id"], events, rng)
        values = inject_outliers(values, s["parameter"], deg, rng)
        keep = keep_mask(t, deg, rng)
        out.extend((s["code"], float(a), float(b)) for a, b in zip(t[keep], values[keep],
                                                                     strict=True))
    out.sort(key=lambda r: r[1])
    if deg.duplicate_rate > 0 and out:
        idx = np.flatnonzero(rng.random(len(out)) < deg.duplicate_rate)
        out.extend(out[i] for i in idx)
    return out


def send(client: httpx.Client, key: str, records: list[tuple[str, float, float]],
         res: Result, batch: int = 1000) -> None:
    for i in range(0, len(records), batch):
        body = {"measurements": [
            {"sensor": c, "ts": datetime.fromtimestamp(ts, UTC).isoformat(), "value": v}
            for c, ts, v in records[i : i + batch]
        ]}
        r = client.post("/api/v1/telemetry", json=body, headers={"X-API-Key": key})
        r.raise_for_status()
        out = r.json()
        res.sent += len(body["measurements"])
        res.stored += out["stored"]
        res.duplicates += out["duplicates"]
        res.suspect += out["suspect"]
        res.rejected += len(out["rejected"])


def wait_for(predicate: Any, timeout: float, step: float) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(step)
    return None


def run_scenario(client: httpx.Client, args: argparse.Namespace, sc: Scenario, repeat: int,
                 idx: int, crop_id: int, stamp: str) -> Result:
    res = Result(sc.code, sc.title, sc.profile, repeat, expected_risk="/".join(sc.expected_risk))
    name = f"{sc.code}-{repeat}-{stamp}"
    sensors = create_field(client, name, crop_id, idx)
    res.field_id = fid = sensors[0]["field_id"]

    interval = 600
    end = float(np.floor(time.time() / interval) * interval)
    t = np.arange(end - args.days * 86400, end + 1, interval, dtype=float)
    events = []
    if sc.event:
        events.append(Event(sc.event, fid, end - sc.event_minutes * 60, end + interval))
    deg = profile(sc.profile)
    seed = args.seed + idx

    t0 = time.monotonic()
    for day_start in np.arange(t[0], t[-1] + 1, 86400.0):
        chunk = t[(t >= day_start) & (t < day_start + 86400)]
        send(client, args.key, make_records(sensors, chunk, deg, events, seed, interval,
                                            args.background_offset), res)
    t_ack = time.time()
    res.ingest_s = round(time.monotonic() - t0, 2)

    def threshold_alerts() -> list[dict[str, Any]]:
        return list(client.get("/api/v1/alerts", params={
            "field_id": fid, "kind": "threshold", "status": "active"}).raise_for_status().json())

    if sc.event:
        found = wait_for(threshold_alerts, args.alert_timeout, 0.25)
        if found:
            res.alert_detect_s = round(time.time() - t_ack, 2)
    for a in threshold_alerts():
        key = f"{a['severity']}: {a['message'].split(':')[0]}"
        res.alerts[key] = res.alerts.get(key, 0) + 1

    def recs() -> list[dict[str, Any]]:
        return list(client.get(f"/api/v1/fields/{fid}/recommendations")
                    .raise_for_status().json())

    res.trigger = sc.trigger
    if sc.trigger == "alert":
        # автоматична заявка створюється обробником правил за критичним сповіщенням
        if not wait_for(recs, args.alert_timeout, 0.5):
            res.trigger = "manual (автоматичну заявку не створено)"
            client.post(f"/api/v1/fields/{fid}/recommendations").raise_for_status()
    else:
        client.post(f"/api/v1/fields/{fid}/recommendations").raise_for_status()

    def done() -> dict[str, Any] | None:
        items = [r for r in recs() if r["status"] in ("completed", "failed")]
        return items[0] if items else None

    rec = wait_for(done, args.rec_timeout, 1.0)
    if rec is None:
        return res
    detail = client.get(f"/api/v1/recommendations/{rec['id']}").raise_for_status().json()
    res.rec_id, res.status, res.error = rec["id"], rec["status"], rec["error"]
    res.provider, res.model = rec["provider"], rec["model"]
    res.prompt_tokens, res.completion_tokens = rec["prompt_tokens"], rec["completion_tokens"]
    created, completed = parse_ts(rec["created_at"]), parse_ts(rec["completed_at"])
    if completed is not None and created is not None:
        res.generation_s = round((rec["latency_ms"] or 0) / 1000, 2)
        res.queue_s = round(completed - created - res.generation_s, 2)
        # критичне сповіщення і заявка можуть виникнути ще до останнього пакета,
        # щойно надійдуть вимірювання, що завершують вікно τ
        res.total_s = round(max(completed - t_ack, 0.0), 2)
    ctx = detail.get("context") or {}
    res.context = ctx
    res.forecast_in_context = ctx.get("forecast") is not None
    res.suspect_share_context = (ctx.get("data_quality_24h") or {}).get("suspect_share")
    resp = rec.get("response")
    if resp:
        res.response = resp
        res.risk_level = resp["risk_level"]
        res.risk_match = resp["risk_level"] in sc.expected_risk
        acts = resp["actions"]
        res.actions = len(acts)
        for a in acts:
            res.urgency[a["urgency"]] = res.urgency.get(a["urgency"], 0) + 1
        if acts:
            numeric = sum(1 for a in acts if re.search(r"\d", a["rationale"]))
            res.numeric_rationale_share = round(numeric / len(acts), 2)
    return res


SUMMARY_FIELDS = (
    "scenario", "title", "profile", "repeat", "field_id", "sent", "stored", "duplicates",
    "suspect", "rejected", "ingest_s", "alert_detect_s", "trigger", "status", "provider", "model",
    "queue_s", "generation_s", "total_s", "prompt_tokens", "completion_tokens", "risk_level",
    "expected_risk", "risk_match", "actions", "numeric_rationale_share",
    "forecast_in_context", "suspect_share_context", "error",
)


def write_reports(results: list[Result], out: Path, args: argparse.Namespace) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "scenarios.json").write_text(
        json.dumps({"args": vars(args), "results": [r.__dict__ for r in results]},
                   ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    with (out / "summary.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(SUMMARY_FIELDS)
        for r in results:
            w.writerow([getattr(r, k) for k in SUMMARY_FIELDS])

    ok = [r for r in results if r.status == "completed"]
    lines = [
        "# Сценарне дослідження взаємодії з генеративною моделлю", "",
        f"Провайдер: {ok[0].provider if ok else '-'}, модель: {ok[0].model if ok else '-'}; "
        f"історія {args.days} діб; зсув фону температури {args.background_offset:+} °C.", "",
        "| Сценарій | Профіль | Сповіщення | Сповіщення після передачі, с | Черга, с | "
        "Генерація, с | Від передачі до рекомендації, с | Токени (вх./вих.) | Ризик (очік.) | "
        "Дій | Частка дій з числовим обґрунт. |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in results:
        alerts = "; ".join(f"{k} x{v}" for k, v in r.alerts.items()) or "-"
        lines.append(
            f"| {r.scenario} {r.title} | {r.profile} | {alerts} | {r.alert_detect_s or '-'} | "
            f"{r.queue_s} | {r.generation_s} | {r.total_s} | "
            f"{r.prompt_tokens}/{r.completion_tokens} | {r.risk_level} ({r.expected_risk}) | "
            f"{r.actions} | {r.numeric_rationale_share} |")
    if ok:
        gen = [r.generation_s for r in ok if r.generation_s is not None]
        tot = [r.total_s for r in ok if r.total_s is not None]
        tin = sum(r.prompt_tokens or 0 for r in ok)
        tout = sum(r.completion_tokens or 0 for r in ok)
        cost = (tin * args.price_in + tout * args.price_out) / 1e6
        lines += [
            "", f"- Успішних відповідей за схемою: {len(ok)} з {len(results)}",
            f"- Відповідність рівня ризику сценарію: "
            f"{sum(1 for r in ok if r.risk_match)} з {len(ok)}",
            f"- Генерація: медіана {statistics.median(gen):.2f} с, "
            f"мін. {min(gen):.2f} с, макс. {max(gen):.2f} с" if gen else "",
            f"- Від завершення передачі даних до рекомендації: медіана "
            f"{statistics.median(tot):.2f} с, макс. {max(tot):.2f} с"
            if tot else "",
            f"- Токени: {tin} вхідних, {tout} вихідних; оцінка вартості "
            f"{cost:.4f} $ (тариф {args.price_in}/{args.price_out} $ за 1 млн)",
        ]
    (out / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    resp_lines = ["# Відповіді моделі", ""]
    for r in results:
        resp_lines.append(f"## {r.scenario}-{r.repeat}. {r.title} ({r.profile})")
        if not r.response:
            resp_lines += [f"Статус: {r.status}; помилка: {r.error}", ""]
            continue
        resp = r.response
        resp_lines += [f"**Ризик:** {resp['risk_level']}", "", f"**Стан:** {resp['summary']}", ""]
        for a in resp["actions"]:
            resp_lines.append(f"- [{a['urgency']}] {a['action']} - {a['rationale']}")
        resp_lines += ["", f"**Спостереження:** {resp['monitoring']}",
                       "", f"**Обмеження даних:** {resp['data_limitations']}", ""]
    (out / "responses.md").write_text("\n".join(resp_lines), encoding="utf-8")
    plot(results, out)


def plot(results: list[Result], out: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    ok = [r for r in results if r.total_s is not None]
    if not ok:
        return
    labels = [f"{r.scenario}{'' if r.repeat == 1 else f'-{r.repeat}'}" for r in ok]
    queue = [r.queue_s or 0 for r in ok]
    gen = [r.generation_s or 0 for r in ok]
    plt.rcParams.update({"font.family": "DejaVu Serif", "font.size": 11})

    fig, ax = plt.subplots(figsize=(8, 0.5 * len(ok) + 1.6))
    y = np.arange(len(ok))[::-1]
    ax.barh(y, queue, color="#8fa3bf", label="Очікування в черзі, прогноз погоди, контекст")
    ax.barh(y, gen, left=queue, color="#2f4b7c", label="Генерація відповіді моделлю")
    ax.set_yticks(y, labels)
    ax.set_xlabel("Час обробки заявки на рекомендацію, с")
    ax.legend(loc="lower right", fontsize=9, frameon=False)
    ax.grid(axis="x", alpha=0.3)
    fig.tight_layout()
    fig.savefig(out / "fig_latency.png", dpi=200)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(8, 3.4))
    x = np.arange(len(ok))
    pin = [r.prompt_tokens or 0 for r in ok]
    pout = [r.completion_tokens or 0 for r in ok]
    ax.bar(x, pin, color="#5b7aa3", label="Вхідні токени (контекст)")
    ax.bar(x, pout, bottom=pin, color="#2f4b7c", label="Вихідні токени (відповідь)")
    ax.set_xticks(x, labels)
    ax.set_ylabel("Кількість токенів")
    ax.legend(fontsize=9, frameon=False)
    ax.grid(axis="y", alpha=0.3)
    fig.tight_layout()
    fig.savefig(out / "fig_tokens.png", dpi=200)
    plt.close(fig)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--api", default="http://localhost:8000")
    p.add_argument("--key", default="demo-key", help="ключ базової станції")
    p.add_argument("--days", type=float, default=7)
    p.add_argument("--repeat", type=int, default=1)
    p.add_argument("--only", nargs="*", help="коди сценаріїв, наприклад S1 S6")
    p.add_argument("--background-offset", type=float, default=6.0)
    p.add_argument("--seed", type=int, default=2026)
    p.add_argument("--alert-timeout", type=float, default=90)
    p.add_argument("--rec-timeout", type=float, default=180)
    p.add_argument("--price-in", type=float, default=0.15, help="$ за 1 млн вхідних токенів")
    p.add_argument("--price-out", type=float, default=0.60, help="$ за 1 млн вихідних токенів")
    p.add_argument("--out", default=str(Path(__file__).resolve().parent / "results"))
    args = p.parse_args()

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = Path(args.out) / f"genai-{stamp}"
    scenarios = [s for s in SCENARIOS if not args.only or s.code in args.only]
    results: list[Result] = []
    with httpx.Client(base_url=args.api, timeout=60) as client:
        crops = client.get("/api/v1/crops").raise_for_status().json()
        crop_id = next(c["id"] for c in crops if c["name"] == CROP)
        idx = 0
        for repeat in range(1, args.repeat + 1):
            for sc in scenarios:
                idx += 1
                print(f"[{sc.code}-{repeat}] {sc.title} ({sc.profile}) ...", flush=True)
                r = run_scenario(client, args, sc, repeat, idx, crop_id, stamp[-6:])
                results.append(r)
                print(f"    {r.status}: alerts={r.alerts} risk={r.risk_level} "
                      f"total={r.total_s}s gen={r.generation_s}s tokens="
                      f"{r.prompt_tokens}/{r.completion_tokens} provider={r.provider}",
                      flush=True)
                if r.provider == "fake" and idx == 1:
                    print("    УВАГА: працює імітаційний провайдер (fake). Для дослідження "
                          "задайте AGROMON_LLM_PROVIDER=openai у .env і перезапустіть worker.",
                          flush=True)
                write_reports(results, out, args)  # проміжне збереження
    print(f"\nРезультати: {out}")


if __name__ == "__main__":
    main()

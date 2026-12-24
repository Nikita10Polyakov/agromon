"""Таблиці й діаграми результатів порівняльного дослідження для розділу 3.

python bench/report.py bench/results/<каталог запуску>
"""

import csv
import json
import sys
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

plt.rcParams.update(
    {
        "font.family": "serif",
        "font.serif": ["Times New Roman", "Liberation Serif", "DejaVu Serif"],
        "font.size": 11,
        "axes.grid": True,
        "grid.alpha": 0.3,
    }
)

LABELS = {
    "plain": "Звичайна таблиця",
    "partitioned": "Секціонування за часом",
    "preagg": "Секціонування + агрегати",
}
QUERY_LABELS = {
    "Q1_sensor_raw_1d": "Q1: первинні дані\nдатчика за добу",
    "Q2_sensor_hourly_7d": "Q2: погодинні\nпоказники за 7 діб",
    "Q3_sensor_daily_all": "Q3: добові\nпоказники датчика\nза весь період",
    "Q4_field_param_daily_30d": "Q4: добові\nпоказники поля\nза 30 діб",
    "Q5_enterprise_daily_7d": "Q5: зведення по\nпідприємству за 7 діб",
    "Q6_field_state": "Q6: поточний\nстан поля",
}
COLORS = {"plain": "#7f7f7f", "partitioned": "#4c72b0", "preagg": "#dd8452"}
MB = 1024 * 1024


def _bars(ax: Any, groups: list[str], series: dict[str, list[float]], width: float = 0.27) -> None:
    n = len(series)
    for i, (variant, values) in enumerate(series.items()):
        xs = [g + (i - (n - 1) / 2) * width for g in range(len(groups))]
        ax.bar(xs, values, width, label=LABELS[variant], color=COLORS[variant])
    ax.set_xticks(range(len(groups)))
    ax.set_xticklabels(groups)


def main(run_dir: Path) -> None:
    data = json.loads((run_dir / "results.json").read_text(encoding="utf-8"))
    results = {r["variant"]: r for r in data["results"]}
    variants = list(results)

    # 1. Швидкість запису
    fig, ax = plt.subplots(figsize=(7, 4))
    _bars(
        ax,
        ["Порожня таблиця", "Наповнена таблиця"],
        {
            v: [
                results[v]["write_empty_rows_per_s"] / 1000,
                results[v]["write_full_rows_per_s"] / 1000,
            ]
            for v in variants
        },
    )
    ax.set_ylabel("Швидкість запису, тис. вимірювань/с")
    ax.legend()
    fig.tight_layout()
    fig.savefig(run_dir / "write_throughput.png", dpi=300)

    # 2. Час виконання запитів (медіана), логарифмічна шкала
    queries = list(next(iter(results.values()))["queries"])
    fig, ax = plt.subplots(figsize=(10, 4.8))
    _bars(
        ax,
        [QUERY_LABELS[q] for q in queries],
        {v: [results[v]["queries"][q]["median_ms"] for q in queries] for v in variants},
    )
    ax.set_yscale("log")
    ax.set_ylabel("Медіанний час виконання, мс (лог. шкала)")
    ax.legend()
    fig.tight_layout()
    fig.savefig(run_dir / "query_latency.png", dpi=300)

    # 3. Обсяг дискової пам'яті
    fig, ax = plt.subplots(figsize=(7, 4))
    parts = [
        ("raw_table", "Таблиця вимірювань", "#4c72b0"),
        ("raw_indexes", "Індекси", "#55a868"),
        ("aggregates", "Таблиці агрегатів", "#dd8452"),
    ]
    bottom = [0.0] * len(variants)
    for key, label, color in parts:
        vals = [results[v]["storage_bytes"].get(key, 0) / MB for v in variants]
        ax.bar([LABELS[v] for v in variants], vals, bottom=bottom, label=label, color=color)
        bottom = [b + x for b, x in zip(bottom, vals, strict=True)]
    ax.set_ylabel("Обсяг, МБ")
    ax.legend()
    fig.tight_layout()
    fig.savefig(run_dir / "storage.png", dpi=300)

    # Зведена таблиця
    rows: list[list[str]] = [["Показник", *[LABELS[v] for v in variants]]]
    rows.append(
        ["Кількість вимірювань", *[f"{results[v]['rows']:,}".replace(",", " ") for v in variants]]
    )
    rows.append(
        [
            "Запис у порожню таблицю, вим./с",
            *[f"{results[v]['write_empty_rows_per_s']:,.0f}".replace(",", " ") for v in variants],
        ]
    )
    rows.append(
        [
            "Запис у наповнену таблицю, вим./с",
            *[f"{results[v]['write_full_rows_per_s']:,.0f}".replace(",", " ") for v in variants],
        ]
    )
    rows.append(
        [
            "Обсяг на диску, МБ",
            *[f"{results[v]['storage_bytes']['total'] / MB:.1f}" for v in variants],
        ]
    )
    for q in queries:
        rows.append(
            [
                QUERY_LABELS[q].replace("\n", " ") + ", мс (медіана / p95)",
                *[
                    f"{results[v]['queries'][q]['median_ms']:.2f} / "
                    f"{results[v]['queries'][q]['p95_ms']:.2f}"
                    for v in variants
                ],
            ]
        )
    with (run_dir / "summary.csv").open("w", newline="", encoding="utf-8-sig") as f:
        csv.writer(f, delimiter=";").writerows(rows)
    md = ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * len(rows[0])]
    md += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    (run_dir / "summary.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print("\n".join(md))
    print(f"\ncharts: {run_dir}/write_throughput.png, query_latency.png, storage.png")


if __name__ == "__main__":
    main(Path(sys.argv[1]))

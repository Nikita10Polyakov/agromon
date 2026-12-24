"""Службові команди: початкове наповнення довідників і створення базової станції.

python -m agromon.cli seed --fields 5
python -m agromon.cli create-station --name station-2
"""

import argparse
import asyncio
import os

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agromon.api.deps import generate_api_key, hash_api_key
from agromon.catalog.models import BaseStation, Crop, Field, Node, Parameter, Sensor
from agromon.config import get_settings
from agromon.db import Database
from agromon.rules.models import Operator, Rule, Severity

# n_p = 8 параметрів, як в оцінці обсягу даних (формула (2.8))
PARAMETERS = [
    ("air_temperature", "Температура повітря", "°C", -50, 60),
    ("air_humidity", "Відносна вологість повітря", "%", 0, 100),
    ("soil_temperature", "Температура ґрунту", "°C", -30, 50),
    ("soil_moisture", "Об'ємна вологість ґрунту", "%", 0, 100),
    ("leaf_wetness", "Зволоженість листа", "%", 0, 100),
    ("precipitation", "Опади за інтервал", "мм", 0, 100),
    ("wind_speed", "Швидкість вітру", "м/с", 0, 60),
    ("solar_radiation", "Сонячна радіація", "Вт/м²", 0, 1500),
]

CROPS = [
    ("Пшениця озима", "Озимі зернові"),
    ("Соняшник", "Олійні"),
    ("Кукурудза", "Зернові ярі"),
]

# центр ділянок - Дніпропетровська область
BASE_LAT, BASE_LON = 48.45, 35.05
NODES_PER_FIELD = 4  # n_u у формулі (2.8)


def demo_rules(crops: dict[str, Crop]) -> list[Rule]:
    return [
        Rule(
            name="Заморозок",
            parameter_code="air_temperature",
            operator=Operator.LT,
            threshold=-2,
            duration_minutes=30,
            severity=Severity.CRITICAL,
        ),
        Rule(
            name="Тепловий стрес",
            parameter_code="air_temperature",
            operator=Operator.GT,
            threshold=35,
            duration_minutes=120,
            severity=Severity.WARNING,
        ),
        Rule(
            name="Нестача вологи в ґрунті",
            parameter_code="soil_moisture",
            operator=Operator.LT,
            threshold=15,
            duration_minutes=180,
            severity=Severity.CRITICAL,
        ),
        Rule(
            name="Тривале зволоження листа (ризик хвороб)",
            parameter_code="leaf_wetness",
            operator=Operator.GT,
            threshold=90,
            duration_minutes=360,
            severity=Severity.WARNING,
            crop_id=crops["Пшениця озима"].id,
        ),
        Rule(
            name="Сильний вітер",
            parameter_code="wind_speed",
            operator=Operator.GT,
            threshold=15,
            duration_minutes=20,
            severity=Severity.INFO,
        ),
    ]


async def seed(session: AsyncSession, n_fields: int, station_key: str | None) -> str | None:
    if await session.scalar(select(Parameter.code).limit(1)) is not None:
        print("already seeded, skipping")
        return None
    session.add_all(
        Parameter(code=c, name=n, unit=u, valid_min=lo, valid_max=hi)
        for c, n, u, lo, hi in PARAMETERS
    )
    crops = {name: Crop(name=name, description=d) for name, d in CROPS}
    session.add_all(crops.values())
    await session.flush()

    crop_list = list(crops.values())
    for i in range(1, n_fields + 1):
        lat = BASE_LAT + 0.05 * ((i - 1) % 5)
        lon = BASE_LON + 0.07 * ((i - 1) // 5)
        field = Field(
            name=f"Поле {i}",
            crop_id=crop_list[(i - 1) % len(crop_list)].id,
            latitude=round(lat, 4),
            longitude=round(lon, 4),
            area_ha=80 + 10 * i,
        )
        session.add(field)
        await session.flush()
        for j in range(1, NODES_PER_FIELD + 1):
            node = Node(
                field_id=field.id,
                code=f"F{i}-N{j}",
                latitude=round(lat + 0.004 * j, 5),
                longitude=round(lon + 0.004 * j, 5),
            )
            session.add(node)
            await session.flush()
            session.add_all(
                Sensor(node_id=node.id, parameter_code=p[0], code=f"F{i}-N{j}-{p[0]}")
                for p in PARAMETERS
            )
    session.add_all(demo_rules(crops))
    key = station_key or generate_api_key()
    session.add(BaseStation(name="demo-station", api_key_hash=hash_api_key(key)))
    await session.commit()
    return key


async def create_station(session: AsyncSession, name: str) -> str:
    key = generate_api_key()
    session.add(BaseStation(name=name, api_key_hash=hash_api_key(key)))
    await session.commit()
    return key


async def _main(args: argparse.Namespace) -> None:
    db = Database(get_settings().database_url, pool_size=1)
    try:
        async with db.sessionmaker() as session:
            if args.command == "seed":
                key = await seed(session, args.fields, os.environ.get("AGROMON_DEMO_STATION_KEY"))
                if key:
                    print(f"seeded {args.fields} fields; demo station API key: {key}")
            elif args.command == "create-station":
                key = await create_station(session, args.name)
                print(f"station '{args.name}' API key: {key}")
    finally:
        await db.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="agromon")
    sub = parser.add_subparsers(dest="command", required=True)
    p_seed = sub.add_parser("seed", help="наповнити довідники демонстраційними даними")
    p_seed.add_argument("--fields", type=int, default=5)
    p_station = sub.add_parser("create-station", help="створити базову станцію і ключ")
    p_station.add_argument("--name", required=True)
    asyncio.run(_main(parser.parse_args()))


if __name__ == "__main__":
    main()

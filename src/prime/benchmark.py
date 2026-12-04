import argparse
import json
import logging
import platform
import statistics
import subprocess
import sys
import time
from datetime import date
from typing import Any

from prime.config import get_clickhouse_client, get_engine, safe_error
from prime.revenue import (
    Week,
    calendar_rows,
    compare_revenue,
    query_clickhouse,
    query_postgres,
)

logger = logging.getLogger(__name__)


def peak_mib() -> float:
    if sys.platform == "win32":
        import psutil

        return psutil.Process().memory_info().peak_wset / 2**20
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (2**20 if sys.platform == "darwin" else 2**10)


def benchmark_worker(database: str, week: Week, repeats: int) -> dict[str, Any]:
    times_ms = []
    if database == "postgresql":
        from sqlalchemy import text

        engine = get_engine()
        with engine.connect() as connection:
            connection.execute(text("SET TIME ZONE 'UTC'"))
            query_postgres(connection, week)
            for _ in range(repeats):
                started = time.perf_counter()
                rows = query_postgres(connection, week)
                times_ms.append((time.perf_counter() - started) * 1000)
        engine.dispose()
        label = "PostgreSQL"
    else:
        client = get_clickhouse_client()
        query_clickhouse(client, week)
        for _ in range(repeats):
            started = time.perf_counter()
            rows = query_clickhouse(client, week)
            times_ms.append((time.perf_counter() - started) * 1000)
        client.close()
        label = "ClickHouse"

    normalized = calendar_rows(rows, week)
    return {
        "database": label,
        "times_ms": times_ms,
        "median_ms": statistics.median(times_ms),
        "peak_mib": peak_mib(),
        "rows": [{**row, "day": row["day"].isoformat()} for row in normalized],
    }


def run_isolated(database: str, variant: int, repeats: int) -> dict[str, Any]:
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "prime.benchmark",
            str(variant),
            "--repeats",
            str(repeats),
            "--worker",
            database,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    if completed.returncode:
        raise RuntimeError(f"{database}: {completed.stderr.strip()}")
    return json.loads(completed.stdout.strip().splitlines()[-1])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Сравнение PostgreSQL и ClickHouse")
    parser.add_argument("variant", type=int, help="номер варианта")
    parser.add_argument("--repeats", type=int, default=5, help="число повторов после прогрева")
    parser.add_argument("--worker", choices=("postgresql", "clickhouse"), help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = build_parser().parse_args(argv)
    try:
        week = Week.from_variant(args.variant)
        if args.repeats < 3:
            raise ValueError("Для сравнения нужно минимум три повтора")
        if args.worker:
            result = benchmark_worker(args.worker, week, args.repeats)
            print(json.dumps(result, ensure_ascii=False))
            return 0

        results = [run_isolated(database, args.variant, args.repeats) for database in ("postgresql", "clickhouse")]
        rows = []
        for result in results:
            for row in result["rows"]:
                row["day"] = date.fromisoformat(row["day"])
            rows.append(result["rows"])
        compare_revenue(rows[0], rows[1])
    except Exception as error:
        logger.error("%s", safe_error(error))
        return 1

    from prime.report import format_table

    table = [
        {
            "Хранилище": result["database"],
            "Время повторов, мс": "; ".join(f"{value:.2f}" for value in result["times_ms"]),
            "Медиана, мс": f'{result["median_ms"]:.2f}',
            "Пик памяти клиента, МиБ": f'{result["peak_mib"]:.2f}',
        }
        for result in results
    ]
    print(f"Период: {week.first_day} — {week.last_day} UTC; 1 прогрев + {args.repeats} повторов")
    print(f"Python: локально, {platform.system()}; базы: удалённые учебные серверы")
    print(format_table(table, tuple((key, key) for key in table[0])))
    print("PostgreSQL и ClickHouse совпали по всем дням и показателям.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

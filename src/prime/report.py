import argparse
import logging
import sqlite3
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from prime.cbr import build_report, ensure_rates, open_rate_db
from prime.config import get_clickhouse_client, get_engine, safe_error
from prime.revenue import (
    Week,
    clickhouse_revenue,
    compare_revenue,
    postgres_revenue,
)

logger = logging.getLogger(__name__)

COLUMNS = (
    ("day", "day"),
    ("attempts", "attempts"),
    ("successful", "successful"),
    ("revenue_kopecks", "revenue_kopecks"),
    ("currency", "currency"),
    ("rate_date", "rate_date"),
    ("rate", "rate"),
    ("revenue_currency", "revenue_currency"),
    ("rate_error", "rate_error"),
)


def format_table(rows: list[dict[str, Any]], columns: tuple[tuple[str, str], ...]) -> str:
    def display(value: Any) -> str:
        if value is None:
            return "—"
        if isinstance(value, Decimal):
            return format(value, "f")
        return str(value)

    body = [[display(row.get(key)) for key, _ in columns] for row in rows]
    widths = [
        max(len(title), *(len(row[index]) for row in body)) if body else len(title)
        for index, (_, title) in enumerate(columns)
    ]
    lines = [
        " | ".join(title.ljust(widths[index]) for index, (_, title) in enumerate(columns)),
        "-+-".join("-" * width for width in widths),
    ]
    lines.extend(
        " | ".join(value.ljust(widths[index]) for index, value in enumerate(row))
        for row in body
    )
    return "\n".join(lines)


def format_report(rows: list[dict[str, Any]]) -> str:
    return format_table(rows, COLUMNS)


def create_report(
    week: Week,
    rates_db: str | Path,
    timeout: float,
    pause: float,
) -> tuple[list[dict[str, Any]], int]:
    engine = get_engine()
    client = get_clickhouse_client()
    try:
        try:
            postgres = postgres_revenue(engine, week)
        except Exception as error:
            logger.error("PostgreSQL: %s", safe_error(error))
            raise
        try:
            clickhouse = clickhouse_revenue(client, week)
        except Exception as error:
            logger.error("ClickHouse: %s", safe_error(error))
            raise
        compare_revenue(postgres, clickhouse)
    finally:
        client.close()
        engine.dispose()

    if str(rates_db) != ":memory:":
        Path(rates_db).parent.mkdir(parents=True, exist_ok=True)
    connection = open_rate_db(rates_db)
    try:
        rates, errors = ensure_rates(
            connection, week.days, week.currency, timeout=timeout, pause=pause
        )
        rows = build_report(postgres, rates, errors, week.currency)
        count = connection.execute("SELECT COUNT(*) FROM cbr_rates").fetchone()[0]
        return rows, count
    finally:
        connection.close()


def check_cbr(revenue_rows: list[dict[str, Any]], week: Week) -> list[dict[str, Any]]:
    import requests_mock

    failed_day = week.days[2]

    def test_xml(day: date) -> str:
        return f"""<ValCurs Date="{day:%d.%m.%Y}">
<Valute><CharCode>{week.currency}</CharCode><Nominal>1</Nominal>
<Value>80,5000</Value><VunitRate>80,5000</VunitRate></Valute>
</ValCurs>"""

    def run(connection: sqlite3.Connection, failure_status: int | None = None):
        calls = []

        def response(request, context):
            requested = parse_qs(urlparse(request.url).query)["date_req"][0]
            calls.append(requested)
            requested_day = datetime.strptime(requested, "%d/%m/%Y").date()
            if requested_day == failed_day and failure_status is not None:
                context.status_code = failure_status
                return ""
            return test_xml(requested_day)

        with requests_mock.Mocker() as api:
            api.get("https://www.cbr.ru/scripts/XML_daily.asp", text=response)
            rates, errors = ensure_rates(
                connection, week.days, week.currency, pause=0
            )
        return calls, rates, errors

    results = []

    db_503 = open_rate_db()
    calls, rates, errors = run(db_503, 503)
    report = build_report(revenue_rows, rates, errors, week.currency)
    assert calls.count(f"{failed_day:%d/%m/%Y}") == 3
    assert len(rates) == 6 and len(report) == 7
    assert all(row["revenue_kopecks"] == source["revenue_kopecks"] for row, source in zip(report, revenue_rows, strict=True))
    results.append({"Проверка": "503 на пустой базе", "Запросы за день": 3, "Курсов": 6, "Строк отчёта": 7})

    calls, rates, errors = run(db_503)
    recovered = build_report(revenue_rows, rates, errors, week.currency)
    assert calls == [f"{failed_day:%d/%m/%Y}"]
    assert len(rates) == 7 and not errors
    assert all(row["revenue_currency"] is not None for row in recovered)
    results.append({"Проверка": "Восстановление после 503", "Запросы за день": 1, "Курсов": 7, "Строк отчёта": 7})

    calls, rates, errors = run(db_503)
    repeated = build_report(revenue_rows, rates, errors, week.currency)
    assert calls == [] and len(rates) == 7 and repeated == recovered
    results.append({"Проверка": "Повтор полной недели", "Запросы за день": 0, "Курсов": 7, "Строк отчёта": 7})

    db_403 = open_rate_db()
    calls, rates, errors = run(db_403, 403)
    report = build_report(revenue_rows, rates, errors, week.currency)
    assert calls.count(f"{failed_day:%d/%m/%Y}") == 1
    assert "403" in errors[failed_day] and len(report) == 7
    assert all(row["revenue_kopecks"] == source["revenue_kopecks"] for row, source in zip(report, revenue_rows, strict=True))
    results.append({"Проверка": "403 на новой базе", "Запросы за день": 1, "Курсов": 6, "Строк отчёта": 7})

    db_503.close()
    db_403.close()
    print(f"Проверки ЦБ: подставленный день {failed_day}")
    return results


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Недельная выручка ПРАЙМ в рублях и валюте")
    parser.add_argument("variant", type=int, help="номер варианта")
    parser.add_argument("--rates-db", default="data/cbr_rates.sqlite3", help="SQLite-кеш курсов")
    parser.add_argument("--timeout", type=float, default=5, help="тайм-аут запроса ЦБ, секунды")
    parser.add_argument("--pause", type=float, default=1, help="пауза между попытками, секунды")
    parser.add_argument("--checks", action="store_true", help="проверить 503, восстановление, повтор и 403")
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = build_parser().parse_args(argv)
    try:
        week = Week.from_variant(args.variant)
        rows, stored_count = create_report(week, args.rates_db, args.timeout, args.pause)
    except Exception as error:
        print(f"Ошибка: {safe_error(error)}", file=sys.stderr)
        return 1

    print(f"Вариант {week.variant}: {week.first_day} — {week.last_day}, {week.currency}; границы по UTC")
    print("PostgreSQL и ClickHouse совпали по всем дням и показателям.")
    print(format_report(rows))
    print(f"Записей в локальном кеше: {stored_count}")
    if args.checks:
        results = check_cbr(rows, week)
        print(format_table(results, tuple((key, key) for key in results[0])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

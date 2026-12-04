import logging
import sqlite3
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import requests

CBR_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Rate:
    requested_day: date
    currency: str
    rate_date: date
    rate: Decimal


class CbrError(RuntimeError):
    pass


def open_rate_db(path: str | Path = ":memory:") -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS cbr_rates (
            requested_day TEXT NOT NULL,
            currency TEXT NOT NULL,
            rate_date TEXT NOT NULL,
            rate TEXT NOT NULL,
            PRIMARY KEY (requested_day, currency)
        )
    """)
    return connection


def parse_cbr(content: bytes | str, requested_day: date, currency: str) -> Rate:
    try:
        root = ET.fromstring(content)
        rate_date = datetime.strptime(root.attrib["Date"], "%d.%m.%Y").date()
        valute = next(
            item for item in root.findall("Valute")
            if item.findtext("CharCode") == currency
        )
        value = Decimal(valute.findtext("VunitRate").replace(",", "."))
        if not value.is_finite() or value <= 0:
            raise ValueError("Курс должен быть положительным")
    except Exception as error:
        raise CbrError(f"Некорректный ответ ЦБ: {type(error).__name__}") from error
    return Rate(requested_day, currency, rate_date, value)


def fetch_cbr(
    requested_day: date,
    currency: str,
    timeout: float = 5,
    pause: float = 1,
    session: Any = None,
) -> Rate:
    client = session or requests
    reason = "неизвестная ошибка"
    for attempt in range(3):
        try:
            response = client.get(
                CBR_URL,
                params={"date_req": requested_day.strftime("%d/%m/%Y")},
                timeout=timeout,
            )
        except requests.RequestException as error:
            reason = f"{type(error).__name__}: {error}"
        else:
            if response.status_code == 200:
                return parse_cbr(response.content, requested_day, currency)
            reason = f"HTTP {response.status_code}"
            if response.status_code != 429 and response.status_code < 500:
                break
        if attempt < 2:
            time.sleep(pause)
    raise CbrError(reason)


def cached_rates(connection: sqlite3.Connection, currency: str) -> dict[date, Rate]:
    rows = connection.execute("""
        SELECT requested_day, currency, rate_date, rate
        FROM cbr_rates
        WHERE currency = ?
    """, (currency,)).fetchall()
    return {
        date.fromisoformat(requested): Rate(
            date.fromisoformat(requested),
            stored_currency,
            date.fromisoformat(rate_date),
            Decimal(value),
        )
        for requested, stored_currency, rate_date, value in rows
    }


def save_rate(connection: sqlite3.Connection, rate: Rate) -> None:
    connection.execute("""
        INSERT INTO cbr_rates (requested_day, currency, rate_date, rate)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (requested_day, currency) DO UPDATE SET
            rate_date = excluded.rate_date,
            rate = excluded.rate
    """, (
        rate.requested_day.isoformat(),
        rate.currency,
        rate.rate_date.isoformat(),
        str(rate.rate),
    ))
    connection.commit()


def ensure_rates(
    connection: sqlite3.Connection,
    days: list[date],
    currency: str,
    timeout: float = 5,
    pause: float = 1,
    session: Any = None,
) -> tuple[dict[date, Rate], dict[date, str]]:
    rates = cached_rates(connection, currency)
    errors = {}
    for requested_day in days:
        if requested_day in rates:
            continue
        try:
            rate = fetch_cbr(requested_day, currency, timeout, pause, session)
        except CbrError as error:
            errors[requested_day] = str(error)
            logger.error("ЦБ за %s: %s", requested_day, error)
        else:
            save_rate(connection, rate)
            rates[requested_day] = rate
    return rates, errors


def build_report(
    revenue_rows: list[dict[str, Any]],
    rates: dict[date, Rate],
    errors: dict[date, str],
    currency: str,
) -> list[dict[str, Any]]:
    report = []
    for row in revenue_rows:
        day = row["day"]
        rate = rates.get(day)
        revenue_currency = None
        if rate is not None:
            revenue_currency = (
                Decimal(row["revenue_kopecks"]) / 100 / rate.rate
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        report.append({
            "day": day,
            "attempts": row["attempts"],
            "successful": row["successful"],
            "revenue_kopecks": row["revenue_kopecks"],
            "currency": currency,
            "rate_date": rate.rate_date if rate else None,
            "rate": rate.rate if rate else None,
            "revenue_currency": revenue_currency,
            "rate_error": "" if rate else errors.get(day, "курс отсутствует"),
        })
    return report

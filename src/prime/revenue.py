from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

POSTGRES_SQL = """
SELECT (paid_at AT TIME ZONE 'UTC')::date AS day,
       COUNT(*) AS attempts,
       COUNT(*) FILTER (WHERE status = 'success') AS successful,
       COALESCE(SUM(amount) FILTER (WHERE status = 'success'), 0) * 100
           AS revenue_kopecks
FROM prime.payments
WHERE paid_at >= :start_at AND paid_at < :end_at
GROUP BY 1
ORDER BY 1
"""

CLICKHOUSE_SQL = """
SELECT toDate(paid_at, 'UTC') AS day,
       count() AS attempts,
       countIf(status = 'success') AS successful,
       toInt64(sumIf(amount * 100, status = 'success')) AS revenue_kopecks
FROM prime.payments
WHERE paid_at >= {start_at:DateTime} AND paid_at < {end_at:DateTime}
GROUP BY day
ORDER BY day
"""

METRICS = ("attempts", "successful", "revenue_kopecks")


@dataclass(frozen=True)
class Week:
    variant: int
    first_day: date
    currency: str

    @classmethod
    def from_variant(cls, variant: int) -> "Week":
        if variant < 1:
            raise ValueError("Номер варианта должен быть положительным")
        return cls(
            variant=variant,
            first_day=date(2025, 4, 7) + timedelta(days=variant - 1),
            currency=("USD", "CNY", "JPY")[(variant - 1) % 3],
        )

    @property
    def last_day(self) -> date:
        return self.first_day + timedelta(days=6)

    @property
    def days(self) -> list[date]:
        return [self.first_day + timedelta(days=offset) for offset in range(7)]

    @property
    def start_at(self) -> datetime:
        return datetime.combine(self.first_day, time.min, tzinfo=timezone.utc)

    @property
    def end_at(self) -> datetime:
        return datetime.combine(self.last_day + timedelta(days=1), time.min, tzinfo=timezone.utc)


class RevenueMismatch(RuntimeError):
    def __init__(self, day: date, differences: dict[str, tuple[Any, Any]]):
        self.day = day
        self.differences = differences
        super().__init__(f"Расхождение за {day}: {differences}")


def calendar_rows(rows: list[dict[str, Any]], week: Week) -> list[dict[str, Any]]:
    by_day = {}
    for row in rows:
        raw_day = row["day"]
        day = raw_day.date() if isinstance(raw_day, datetime) else raw_day
        if isinstance(day, str):
            day = date.fromisoformat(day)
        by_day[day] = row

    result = []
    for day in week.days:
        row = by_day.get(day, {})
        result.append({
            "day": day,
            **{metric: int(row.get(metric, 0) or 0) for metric in METRICS},
        })
    return result


def compare_revenue(
    postgres_rows: list[dict[str, Any]],
    clickhouse_rows: list[dict[str, Any]],
) -> None:
    if len(postgres_rows) != len(clickhouse_rows):
        raise ValueError("Базы вернули разное число дней")
    for postgres, clickhouse in zip(postgres_rows, clickhouse_rows, strict=True):
        if postgres["day"] != clickhouse["day"]:
            raise RevenueMismatch(
                postgres["day"], {"day": (postgres["day"], clickhouse["day"])}
            )
        differences = {
            metric: (postgres[metric], clickhouse[metric])
            for metric in METRICS
            if postgres[metric] != clickhouse[metric]
        }
        if differences:
            raise RevenueMismatch(postgres["day"], differences)


def query_postgres(connection: Any, week: Week) -> list[dict[str, Any]]:
    from sqlalchemy import text

    result = connection.execute(
        text(POSTGRES_SQL), {"start_at": week.start_at, "end_at": week.end_at}
    )
    return [dict(row) for row in result.mappings().all()]


def query_clickhouse(client: Any, week: Week) -> list[dict[str, Any]]:
    result = client.query(
        CLICKHOUSE_SQL,
        parameters={"start_at": week.start_at, "end_at": week.end_at},
    )
    return [dict(zip(result.column_names, row, strict=True)) for row in result.result_rows]


def postgres_revenue(engine: Any, week: Week) -> list[dict[str, Any]]:
    from sqlalchemy import text

    with engine.connect() as connection:
        connection.execute(text("SET TIME ZONE 'UTC'"))
        return calendar_rows(query_postgres(connection, week), week)


def clickhouse_revenue(client: Any, week: Week) -> list[dict[str, Any]]:
    return calendar_rows(query_clickhouse(client, week), week)

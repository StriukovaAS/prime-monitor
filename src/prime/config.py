"""Подключение к учебной базе ПРАЙМ.

Строка подключения живёт в файле .env, а не в коде. Причина простая:
ноутбук вы покажете преподавателю, выложите на GitHub, отправите
однокурснику — и пароль поедет вместе с ним. Файл .env закрыт
в .gitignore и не уедет никуда.
"""

import os

from dotenv import find_dotenv, load_dotenv


def get_engine():
    """Вернуть движок SQLAlchemy к базе ПРАЙМ.

    Файл .env ищется вверх по дереву от текущей папки, поэтому функция
    работает и из корня проекта, и из notebooks/.
    """
    load_dotenv(find_dotenv(usecwd=True))

    dsn = os.environ.get("PRIME_DSN")
    if not dsn:
        raise RuntimeError(
            "Не найдена переменная PRIME_DSN. "
            "Скопируйте .env.example в .env и впишите строку, "
            "которую выдал бот курса по команде /db."
        )

    from sqlalchemy import create_engine

    return create_engine(dsn)


def get_clickhouse_client():
    import clickhouse_connect

    load_dotenv(find_dotenv(usecwd=True))
    names = ("CH_HOST", "CH_PORT", "CH_USER", "CH_PASSWORD", "CH_DATABASE")
    missing = [name for name in names if not os.environ.get(name)]
    if missing:
        raise RuntimeError(f"Не заданы переменные: {', '.join(missing)}")
    return clickhouse_connect.get_client(
        host=os.environ["CH_HOST"],
        port=int(os.environ["CH_PORT"]),
        username=os.environ["CH_USER"],
        password=os.environ["CH_PASSWORD"],
        database=os.environ["CH_DATABASE"],
        secure=True,
    )


def safe_error(error: Exception) -> str:
    message = f"{type(error).__name__}: {error}"
    for name in ("PRIME_DSN", "CH_PASSWORD"):
        secret = os.environ.get(name)
        if secret:
            message = message.replace(secret, "<секрет скрыт>")
    return message

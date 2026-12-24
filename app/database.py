from __future__ import annotations

import time
from collections.abc import Callable
from typing import TypeVar

from sqlalchemy import create_engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from app.config import database_url

T = TypeVar("T")

engine = create_engine(
    database_url(),
    pool_pre_ping=True,  # «протухшее» соединение (перезапуск БД) заменяется до запроса, а не падает в нём
    pool_size=10,
    max_overflow=10,
    connect_args={"connect_timeout": 5, "options": "-c lock_timeout=10000 -c timezone=UTC"},
)
SessionLocal = sessionmaker(engine, expire_on_commit=False)

SERIALIZATION_FAILURE = "40001"
DEADLOCK_DETECTED = "40P01"
MAX_ATTEMPTS = 5


class RetryTransaction(Exception):
    """Транзакцию нужно повторить целиком."""


def run_in_transaction(work: Callable[[Session], T]) -> T:
    """Одна атомарная транзакция: либо всё, либо ничего. Deadlock и конфликт сериализации повторяются."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            with SessionLocal.begin() as session:
                return work(session)
        except RetryTransaction:
            if attempt == MAX_ATTEMPTS:
                raise
        except DBAPIError as exc:
            sqlstate = getattr(exc.orig, "sqlstate", None)
            if sqlstate not in (SERIALIZATION_FAILURE, DEADLOCK_DETECTED) or attempt == MAX_ATTEMPTS:
                raise
        time.sleep(0.02 * attempt)
    raise AssertionError("unreachable")


def run_snapshot(work: Callable[[Session], T]) -> T:
    """Чтение из одного снимка: карточки и таблица не могут разойтись между собой."""
    with SessionLocal() as session:
        session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        return work(session)

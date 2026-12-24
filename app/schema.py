"""Проверка схемы перед create_all.

create_all пропускает уже существующие таблицы, даже если они остались от другой версии. Поэтому сначала
сравниваем их с моделями, а несовместимую схему пересоздаём целиком.
"""

from __future__ import annotations

from sqlalchemy import Connection, inspect, text

from app.errors import DomainError
from app.models import Base

# Автоматически очищаем только свои базы: ошибка в DATABASE_URL не должна стереть чужие данные.
OWN_DATABASE_PREFIX = "checkstock"


def find_incompatibilities(conn: Connection) -> list[str]:
    """Чем существующие таблицы отличаются от моделей. Пустая база и отсутствие части таблиц допустимы."""
    inspector = inspect(conn)
    tables, views = set(inspector.get_table_names()), set(inspector.get_view_names())
    problems: list[str] = []
    for table in Base.metadata.sorted_tables:
        if table.name in views:
            problems.append(f"{table.name}: представление вместо таблицы")
        if table.name not in tables:
            continue
        actual = {c["name"]: c for c in inspector.get_columns(table.name)}
        for column in table.columns:
            found = actual.pop(column.name, None)
            if found is None:
                problems.append(f"{table.name}.{column.name}: нет столбца")
            elif found["type"]._type_affinity is not column.type._type_affinity:
                problems.append(f"{table.name}.{column.name}: другой тип ({found['type']})")
            elif bool(found.get("computed")) != (column.computed is not None):
                problems.append(f"{table.name}.{column.name}: вычисляется иначе")
        for name, extra in actual.items():
            if not extra["nullable"] and extra["default"] is None and not extra.get("identity"):
                problems.append(f"{table.name}.{name}: лишний обязательный столбец")
        if set(inspector.get_pk_constraint(table.name)["constrained_columns"]) != set(table.primary_key.columns.keys()):
            problems.append(f"{table.name}: другой первичный ключ")
    return problems


def recreate_public_schema(conn: Connection) -> None:
    """Удаляет всё содержимое схемы public. Выполняется в транзакции: при сбое старые таблицы останутся."""
    name = conn.scalar(text("SELECT current_database()"))
    if not name.startswith(OWN_DATABASE_PREFIX):
        raise DomainError(
            f"В базе «{name}» есть таблицы с другой схемой. Автоматически очищаются только базы, имя которых "
            f"начинается с «{OWN_DATABASE_PREFIX}». Укажите в DATABASE_URL отдельную базу, например checkstock.",
            code="foreign_database",
        )
    can_drop_schema = conn.scalar(
        text("SELECT pg_has_role(nspowner, 'USAGE') FROM pg_namespace WHERE nspname = 'public'")
    )
    if can_drop_schema is not False:  # None: схемы public нет вовсе
        conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
        return
    # PostgreSQL 12-14: схема public принадлежит postgres, даже если база наша. Удаляем объекты по одному.
    kinds = {"r": "TABLE", "p": "TABLE", "v": "VIEW", "m": "MATERIALIZED VIEW", "S": "SEQUENCE", "f": "FOREIGN TABLE"}
    quote = conn.dialect.identifier_preparer.quote_identifier
    rows = conn.execute(
        text(
            "SELECT relname, relkind::text FROM pg_class"
            " WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p', 'v', 'm', 'S', 'f')"
        )
    ).all()
    for relname, kind in rows:
        conn.exec_driver_sql(f"DROP {kinds[kind]} IF EXISTS public.{quote(relname)} CASCADE")


def ensure_schema(conn: Connection) -> bool:
    """Приводит базу к текущей схеме. Возвращает True, если старые таблицы пришлось пересоздать."""
    problems = find_incompatibilities(conn)
    if problems:
        recreate_public_schema(conn)
        shown = "; ".join(problems[:5]) + (f" и ещё {len(problems) - 5}" if len(problems) > 5 else "")
        print(f"Старые таблицы несовместимы с CheckStock и пересозданы ({shown}).")
    Base.metadata.create_all(conn)
    return bool(problems)

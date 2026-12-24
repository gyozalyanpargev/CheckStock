"""Старые таблицы с другой схемой не должны мешать запуску, а совместимые данные не должны пропадать."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from app import schema, services
from app.database import SessionLocal, run_in_transaction
from app.errors import DomainError
from tests.helpers import Api

# Та самая ситуация: у старых таблиц нет столбца id, на который ссылается documents.
OLD_TABLES = """
CREATE TABLE products (sku text PRIMARY KEY, title text);
CREATE TABLE warehouses (code text PRIMARY KEY, title text);
CREATE TABLE "Old Stocks" (sku text REFERENCES products, code text REFERENCES warehouses, qty int);
CREATE VIEW old_report AS SELECT * FROM "Old Stocks";
INSERT INTO products VALUES ('OLD-1', 'Старый товар');
"""


def _run(statement: str) -> None:
    with SessionLocal.begin() as session:
        session.connection().exec_driver_sql(statement)


def _install_old_schema(tables: str = OLD_TABLES) -> None:
    _run("DROP SCHEMA public CASCADE; CREATE SCHEMA public;" + tables)


def _assert_demo_data(api: Api) -> None:
    assert [p["sku"] for p in api.overview()["products"]] == ["SKU-101", "SKU-102", "SKU-103"]
    assert api.overview()["totals"]["physical_qty"] == 25


def test_old_schema_is_recreated_on_startup(api: Api) -> None:
    _install_old_schema()
    run_in_transaction(services.init_database)
    _assert_demo_data(api)
    with SessionLocal() as session:
        assert session.scalar(text("SELECT to_regclass('public.\"Old Stocks\"')")) is None


def test_reset_button_recreates_old_schema(api: Api) -> None:
    _install_old_schema()
    api.reset()
    _assert_demo_data(api)
    assert api.receipt("SKU-101", "Север", 1).status_code == 201


def test_first_start_on_empty_database(api: Api) -> None:
    _install_old_schema(tables="")
    run_in_transaction(services.init_database)
    _assert_demo_data(api)


def test_compatible_data_survives_restart(api: Api) -> None:
    api.receipt("SKU-500", "Север", 7, name="Мой товар")
    before, history = api.overview(), api.operations()
    run_in_transaction(services.init_database)
    assert api.overview() == before
    assert api.operations() == history


@pytest.mark.parametrize(
    "change, problem",
    [
        ("ALTER TABLE products DROP COLUMN sku_key", "products.sku_key: нет столбца"),
        ("ALTER TABLE warehouses ALTER COLUMN name TYPE integer USING 0", "warehouses.name: другой тип"),
        ("ALTER TABLE products ADD COLUMN price integer NOT NULL", "products.price: лишний обязательный"),
        ("ALTER TABLE stock ALTER COLUMN physical_qty DROP EXPRESSION", "stock.physical_qty: вычисляется иначе"),
        ("ALTER TABLE stock DROP CONSTRAINT stock_pkey", "stock: другой первичный ключ"),
    ],
)
def test_incompatibility_is_detected(api: Api, change: str, problem: str) -> None:
    with SessionLocal() as session:  # изменение откатывается вместе с сессией
        conn = session.connection()
        assert schema.find_incompatibilities(conn) == []
        conn.exec_driver_sql("TRUNCATE products CASCADE")
        conn.exec_driver_sql(change)
        assert any(p.startswith(problem) for p in schema.find_incompatibilities(conn))


def test_foreign_database_is_never_wiped(api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_old_schema()
    monkeypatch.setattr(schema, "OWN_DATABASE_PREFIX", "другая")
    with pytest.raises(DomainError, match="другой схемой"):
        run_in_transaction(services.init_database)
    with SessionLocal() as session:
        assert session.scalar(text("SELECT title FROM products")) == "Старый товар"
    monkeypatch.undo()
    api.reset()

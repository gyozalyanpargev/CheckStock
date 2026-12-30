"""Тесты идут на настоящем PostgreSQL в отдельной базе checkstock_test: рабочие данные не затрагиваются."""

from __future__ import annotations

import os

import psycopg
import pytest
from sqlalchemy.engine import make_url

from app.config import DEFAULT_DATABASE_URL, normalize_url
from local_postgres import connect, create_database

_url = os.getenv("TEST_DATABASE_URL")
if _url is None:
    _work = make_url(normalize_url(os.getenv("DATABASE_URL") or DEFAULT_DATABASE_URL))
    _url = _work.set(database="checkstock_test").render_as_string(hide_password=False)
TEST_URL = make_url(normalize_url(_url))
if not (TEST_URL.database or "").endswith("_test"):
    pytest.exit("Имя тестовой базы должно заканчиваться на _test: тесты полностью очищают её.", returncode=2)


def _ensure_test_database() -> None:
    try:
        with connect(TEST_URL.set(database="postgres")) as conn:
            create_database(conn, TEST_URL.database)
    except psycopg.OperationalError as exc:
        pytest.exit("Нет PostgreSQL для тестов. Сначала запустите start.bat (или python run.py): он создаст пользователя checkstock.\n"
            f"Другой сервер можно указать в TEST_DATABASE_URL.\n{exc}", returncode=2)


_ensure_test_database()
os.environ["DATABASE_URL"] = TEST_URL.render_as_string(hide_password=False)

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from tests.helpers import Api  # noqa: E402


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def api(client: TestClient):
    """Чистые тестовые данные перед тестом и сверка журнала с остатками после него."""
    wrapper = Api(client)
    wrapper.reset()
    yield wrapper
    assert client.get("/api/ledger/check").json() == {"balanced": True, "mismatches": []}

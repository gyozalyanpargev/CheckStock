"""Запуск без Docker: поиск локального PostgreSQL, его старт и автосоздание базы."""

from __future__ import annotations

from pathlib import Path

import pytest
from psycopg import sql
from sqlalchemy.engine import make_url

import local_postgres as lp
from tests.conftest import TEST_URL


def _fake_install(root: Path, *, with_data: bool = True) -> Path:
    (root / "bin").mkdir(parents=True)
    (root / "bin" / ("pg_ctl.exe" if lp.IS_WINDOWS else "pg_ctl")).touch()
    if with_data:
        (root / "data").mkdir()
        (root / "data" / "PG_VERSION").write_text("16")
    return root


@pytest.fixture
def isolated(monkeypatch: pytest.MonkeyPatch):
    """Настоящие установки PostgreSQL на этом компьютере не должны влиять на тест."""
    monkeypatch.delenv("PGDATA", raising=False)
    monkeypatch.setattr(lp, "_from_registry", lambda: [])
    monkeypatch.setattr(lp, "is_ready", lambda host, port: False)
    monkeypatch.setattr(lp, "wait_ready", lambda host, port, seconds: True)
    return monkeypatch


def test_finds_unpacked_pgsql_folder_with_data(isolated, tmp_path: Path) -> None:
    root = _fake_install(tmp_path / "pgsql")
    isolated.setattr(lp, "_candidate_roots", lambda: [tmp_path / "нет такой", root, root])
    assert lp.find_installations() == [lp.Installation(root / "bin", root / "data")]


def test_running_port_is_read_from_pid_file(tmp_path: Path) -> None:
    assert lp.running_port(tmp_path) is None
    (tmp_path / "postmaster.pid").write_text("123\n/data\n1700000000\n5434\n\n127.0.0.1\n")
    assert lp.running_port(tmp_path) == 5434


def test_stopped_server_is_started_with_pg_ctl(isolated, tmp_path: Path) -> None:
    root = _fake_install(tmp_path / "pgsql")
    isolated.setattr(lp, "_candidate_roots", lambda: [root])
    commands = []
    isolated.setattr(lp.subprocess, "run", lambda command, **_: commands.append(command))
    assert lp.ensure_server("127.0.0.1", 5432) == 5432
    assert commands[0][1:4] == ["start", "-D", str(root / "data")]


def test_windows_service_is_preferred_over_pg_ctl(isolated, tmp_path: Path) -> None:
    root = _fake_install(tmp_path / "16")
    item = lp.Installation(root / "bin", root / "data", "postgresql-x64-16")
    isolated.setattr(lp, "_from_registry", lambda: [item])
    isolated.setattr(lp, "_candidate_roots", lambda: [root])
    started = []
    isolated.setattr(lp, "_start_service", started.append)
    assert lp.ensure_server("127.0.0.1", 5432) == 5432
    assert started == ["postgresql-x64-16"]


@pytest.mark.parametrize("installed, expected", [(False, "PGSQL_HOME"), (True, "initdb")])
def test_clear_message_when_server_cannot_be_started(isolated, tmp_path: Path, installed: bool, expected: str) -> None:
    roots = [_fake_install(tmp_path / "pgsql", with_data=False)] if installed else []
    isolated.setattr(lp, "_candidate_roots", lambda: roots)
    with pytest.raises(lp.SetupError, match=expected):
        lp.ensure_server("127.0.0.1", 5432)


def test_missing_database_is_created_automatically(monkeypatch: pytest.MonkeyPatch) -> None:
    url = TEST_URL.set(database="checkstock_autocreate_test")
    drop = sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(url.database))
    with lp.connect(TEST_URL.set(database="postgres")) as conn:
        conn.execute(drop)
        try:
            monkeypatch.setenv("DATABASE_URL", url.render_as_string(hide_password=False))
            assert lp.prepare_database() == lp.prepare_database()  # второй запуск ничего не ломает
            encoding = conn.execute(
                "SELECT pg_encoding_to_char(encoding) FROM pg_database WHERE datname = %s", (url.database,)
            ).fetchone()
            assert encoding == ("UTF8",)
        finally:
            conn.execute(drop)


def test_password_with_special_characters_survives(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пароль с пробелом, @, % и + доходит до сервера без искажений, в том числе через DATABASE_URL."""
    password = "па роль+@%/:#"
    passed = {}
    monkeypatch.setattr(lp.psycopg, "connect", lambda **params: passed.update(params))
    url = make_url(TEST_URL.set(password=password).render_as_string(hide_password=False))
    lp.connect(url)
    assert passed["password"] == password

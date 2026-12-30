"""Поиск, запуск и первичная настройка локального PostgreSQL для run.py (Docker не нужен)."""

from __future__ import annotations

import getpass
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg import pq, sql
from psycopg.conninfo import make_conninfo
from sqlalchemy import create_engine
from sqlalchemy.engine import URL, make_url
from sqlalchemy.pool import NullPool

from app.config import BASE_DIR, DEFAULT_DATABASE_URL, database_url
from app.schema import find_incompatibilities, recreate_public_schema

IS_WINDOWS = os.name == "nt"
MIN_VERSION = 12  # вычисляемые столбцы


class SetupError(Exception):
    """Понятное пользователю объяснение, почему базу не удалось подготовить."""


@dataclass(frozen=True)
class Installation:
    bin_dir: Path
    data_dir: Path | None = None
    service: str | None = None


# ---------------------------------------------------------------- подключение


def is_ready(host: str, port: int) -> bool:
    """Принимает ли сервер подключения. Логин и пароль для этой проверки не нужны."""
    dsn = make_conninfo(host=host, port=port, connect_timeout=2)
    return pq.PGconn.ping(dsn.encode()) == pq.Ping.OK


def wait_ready(host: str, port: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while not is_ready(host, port):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.5)
    return True


def connect(url: URL) -> psycopg.Connection:
    # Параметры передаются по отдельности: в пароле бывают пробелы, @ и %, которые ломают строку-адрес.
    return psycopg.connect(
        host=url.host,
        port=url.port,
        user=url.username,
        password=url.password,
        dbname=url.database,
        autocommit=True,
        connect_timeout=5,
        **url.query,
    )


def _try_connect(url: URL) -> psycopg.Connection | None:
    try:
        return connect(url)
    except psycopg.OperationalError:
        return None


def _check_version(conn: psycopg.Connection) -> None:
    version = conn.info.server_version // 10000
    if version < MIN_VERSION:
        raise SetupError(f"Нужен PostgreSQL {MIN_VERSION} или новее, а запущен {version}.")


def _can_work(conn: psycopg.Connection) -> bool:
    """Хватает ли прав: можно создавать таблицы, а уже существующие принадлежат этому пользователю."""
    return conn.execute(
        "SELECT has_schema_privilege('public', 'CREATE') AND NOT EXISTS "
        "(SELECT 1 FROM pg_tables WHERE schemaname = 'public' AND tableowner <> current_user)"
    ).fetchone()[0]


def _connect_if_usable(url: URL) -> bool:
    conn = _try_connect(url)
    if conn is None:
        return False
    with conn:
        _check_version(conn)
        return _can_work(conn)


def create_database(conn: psycopg.Connection, name: str, owner: str | None = None) -> bool:
    """Создаёт базу в UTF-8, если её ещё нет. Возвращает True, если создал."""
    if conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone():
        return False
    query = sql.SQL("CREATE DATABASE {} ENCODING 'UTF8' TEMPLATE template0").format(sql.Identifier(name))
    if owner:
        query += sql.SQL(" OWNER {}").format(sql.Identifier(owner))
    conn.execute(query)
    print(f"Создана база данных «{name}».")
    return True


# ---------------------------------------------------------------- поиск установленного PostgreSQL


def _from_registry() -> list[Installation]:
    """Официальный установщик для Windows записывает пути и имя службы в реестр."""
    if not IS_WINDOWS:
        return []
    import winreg

    found = []
    try:
        root = winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\PostgreSQL\Installations",
            0,
            winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
        )
    except OSError:
        return []
    with root:
        for index in range(winreg.QueryInfoKey(root)[0]):
            try:
                with winreg.OpenKey(root, winreg.EnumKey(root, index)) as key:
                    base = Path(winreg.QueryValueEx(key, "Base Directory")[0])
                    data = Path(winreg.QueryValueEx(key, "Data Directory")[0])
                    service = winreg.QueryValueEx(key, "Service ID")[0] or None
            except OSError:
                continue
            found.append(Installation(base / "bin", data, service))
    return found


def _candidate_roots() -> list[Path]:
    """Где обычно лежит папка с bin/pg_ctl, в том числе распакованный архив pgsql."""
    roots: list[Path] = []
    if os.getenv("PGSQL_HOME"):
        roots.append(Path(os.environ["PGSQL_HOME"]))
    on_path = shutil.which("pg_ctl") or shutil.which("psql")
    if on_path:
        roots.append(Path(on_path).resolve().parent.parent)
    home = Path.home()
    roots += [p / "pgsql" for p in (BASE_DIR, BASE_DIR.parent, home, home / "Downloads", home / "Desktop")]
    if IS_WINDOWS:
        roots += [Path(f"{drive}:/pgsql") for drive in "CDE"]
        for variable in ("ProgramFiles", "LOCALAPPDATA"):
            if os.getenv(variable):
                base = Path(os.environ[variable])
                roots.append(base / "pgsql")
                roots += sorted((base / "PostgreSQL").glob("*"), reverse=True)
    else:
        roots += sorted(Path("/usr/lib/postgresql").glob("*"), reverse=True)
    return roots


def _data_dir_for(root: Path) -> Path | None:
    candidates = [root / "data", root.parent / "data", root.parent / "pgdata", root.parent / "pgsql_data"]
    if os.getenv("PGDATA"):
        candidates.insert(0, Path(os.environ["PGDATA"]))
    for path in candidates:
        try:
            if (path / "PG_VERSION").is_file():
                return path
        except OSError:
            continue  # нет прав на чтение
    return None


def find_installations() -> list[Installation]:
    executable = "pg_ctl.exe" if IS_WINDOWS else "pg_ctl"
    found = _from_registry()
    known = {str(i.bin_dir.resolve()).lower() for i in found}
    for root in _candidate_roots():
        bin_dir = root / "bin"
        key = str(bin_dir.resolve()).lower()
        if key not in known and (bin_dir / executable).is_file():
            known.add(key)
            found.append(Installation(bin_dir, _data_dir_for(root)))
    return found


# ---------------------------------------------------------------- запуск


def running_port(data_dir: Path) -> int | None:
    """Порт из postmaster.pid (4-я строка): сервер может быть настроен не на 5432."""
    try:
        return int((data_dir / "postmaster.pid").read_text(encoding="utf-8", errors="replace").splitlines()[3])
    except (OSError, IndexError, ValueError):
        return None


def _start_service(name: str) -> None:
    print(f"Запускаю службу Windows «{name}»...")
    quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "check": False}
    if subprocess.run(["net", "start", name], **quiet).returncode != 0:
        print("Нужны права администратора: подтвердите запрос Windows.")
        command = f"Start-Process net -ArgumentList 'start \"{name}\"' -Verb RunAs -WindowStyle Hidden -Wait"
        subprocess.run(["powershell", "-NoProfile", "-Command", command], **quiet)


def _start_with_pg_ctl(installation: Installation) -> None:
    assert installation.data_dir is not None
    print(f"Запускаю PostgreSQL: {installation.data_dir}")
    # Вывод нельзя собирать через pipe: его унаследует сервер, и ожидание никогда не закончится.
    # Отдельная скрытая консоль на Windows нужна, чтобы Ctrl+C в окне CheckStock не остановил базу.
    subprocess.run(
        [
            str(installation.bin_dir / "pg_ctl"),
            "start",
            "-D",
            str(installation.data_dir),
            "-l",
            str(BASE_DIR / "postgres.log"),
            "-w",
            "-t",
            "30",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def ensure_server(host: str, port: int) -> int:
    """Возвращает порт работающего сервера, при необходимости запуская его."""
    if is_ready(host, port):
        return port

    installations = find_installations()
    for item in installations:
        other = running_port(item.data_dir) if item.data_dir else None
        if other and is_ready(host, other):
            return other

    for item in installations:
        if item.service:
            _start_service(item.service)
        elif item.data_dir:
            _start_with_pg_ctl(item)
        else:
            continue
        actual = (running_port(item.data_dir) if item.data_dir else None) or port
        if wait_ready(host, actual, 20):
            return actual

    if not installations:
        reason = "Папка PostgreSQL не найдена. Укажите её в PGSQL_HOME, например: set PGSQL_HOME=C:\\pgsql"
    elif not any(i.data_dir or i.service for i in installations):
        bin_dir = installations[0].bin_dir
        reason = (
            f"PostgreSQL найден ({bin_dir}), но не найдена папка с данными. Укажите её в PGDATA.\n"
            f'Если данных ещё нет, создайте их: "{bin_dir / "initdb"}" -D "{bin_dir.parent / "data"}" -U postgres -W -E UTF8'
        )
    else:
        reason = f"PostgreSQL найден, но не запустился. Подробности: {BASE_DIR / 'postgres.log'}"
    raise SetupError(f"PostgreSQL не отвечает на {host}:{port}.\n{reason}")


# ---------------------------------------------------------------- первичная настройка


def _admin_connection(base: URL) -> tuple[URL, psycopg.Connection]:
    """Подключение администратора: без пароля (trust, pgpass, PGPASSWORD) или с паролем с клавиатуры."""
    users = list(dict.fromkeys(filter(None, (os.getenv("PGUSER"), "postgres", getpass.getuser()))))
    for user in users:
        url = base.set(username=user, password=os.getenv("PGPASSWORD"), database="postgres")
        conn = _try_connect(url)
        if conn:
            return url, conn

    if sys.stdin is not None and sys.stdin.isatty():
        print(
            f"\nПервый запуск: нужен пароль пользователя «{users[0]}», заданный при установке PostgreSQL.\n"
            "С ним будут созданы пользователь и база checkstock. Пароль нигде не сохраняется."
        )
        for _ in range(3):
            password = getpass.getpass("Пароль (символы не отображаются, пустой ввод отменяет): ")
            if not password:
                break
            url = base.set(username=users[0], password=password, database="postgres")
            conn = _try_connect(url)
            if conn:
                return url, conn
            print("Не подошёл, попробуйте ещё раз.")
    raise SetupError(
        "Не удалось войти в PostgreSQL. Задайте пароль в PGPASSWORD или полный адрес в DATABASE_URL:\n"
        "set DATABASE_URL=postgresql://postgres:пароль@127.0.0.1:5432/checkstock"
    )


def _provision(target: URL) -> URL:
    """Создаёт отдельного пользователя и базу, чтобы приложение не работало от имени postgres."""
    admin_url, conn = _admin_connection(target)
    with conn:
        _check_version(conn)
        role = target.username
        if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone():
            # CREATEDB нужен автотестам: они создают отдельную базу checkstock_test.
            conn.execute(
                sql.SQL("CREATE ROLE {} LOGIN CREATEDB PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(target.password)
                )
            )
            print(f"Создан пользователь PostgreSQL «{role}».")
        create_database(conn, target.database, owner=role)
    if _connect_if_usable(target):
        return target

    # Базу checkstock раньше создали вручную или другой версией. Таблицы с чужой схемой удаляем, после чего
    # пустую базу передаём нашему пользователю. Базу с рабочими данными CheckStock не трогаем.
    own_url = admin_url.set(database=target.database)
    with create_engine(own_url, poolclass=NullPool).begin() as sa_conn:
        problems = find_incompatibilities(sa_conn)
        if problems:
            recreate_public_schema(sa_conn)
            print(f"Старые таблицы с другой схемой удалены ({problems[0]}).")
    with connect(own_url) as conn:
        if not conn.execute("SELECT 1 FROM pg_tables WHERE schemaname = 'public' LIMIT 1").fetchone():
            conn.execute(
                sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                    sql.Identifier(target.database), sql.Identifier(role)
                )
            )
            conn.execute(sql.SQL("ALTER SCHEMA public OWNER TO {}").format(sql.Identifier(role)))
    if _connect_if_usable(target):
        return target
    print(f"Базу «{target.database}» раньше настроили под другого пользователя, работаю под «{admin_url.username}».")
    return own_url


def _use_explicit_url(url: URL) -> URL:
    """DATABASE_URL задан явно: используем именно его и только создаём базу, если её нет."""
    host, port = url.host or "127.0.0.1", url.port or 5432
    if host in ("127.0.0.1", "localhost") and not is_ready(host, port):
        ensure_server(host, port)
    conn = _try_connect(url)
    if conn is None:
        try:
            conn = connect(url.set(database="postgres"))
        except psycopg.OperationalError as exc:
            raise SetupError(f"Не удалось подключиться по DATABASE_URL:\n{exc}") from exc
        create_database(conn, url.database)
    with conn:
        _check_version(conn)
    return url


def prepare_database() -> str:
    """Готовая к работе база: сервер запущен, база создана. Возвращает адрес подключения."""
    if os.getenv("DATABASE_URL"):
        return _use_explicit_url(make_url(database_url())).render_as_string(hide_password=False)

    target = make_url(DEFAULT_DATABASE_URL)
    port = ensure_server(target.host, int(os.getenv("PGPORT") or target.port))
    target = target.set(port=port)
    if not _connect_if_usable(target):
        target = _provision(target)
    print(f"PostgreSQL готов: {target.host}:{target.port}, база «{target.database}».")
    return target.render_as_string(hide_password=False)

"""Запуск CheckStock на локальном PostgreSQL: python run.py -> http://127.0.0.1:8085

Docker не нужен. Как находится и настраивается база, описано в local_postgres.py.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser

import psycopg
import uvicorn
from sqlalchemy.exc import SQLAlchemyError

from app.errors import DomainError
from local_postgres import SetupError, prepare_database

HOST, PORT = "127.0.0.1", 8085
URL = f"http://{HOST}:{PORT}"


def checkstock_is_running() -> bool:
    try:
        with urllib.request.urlopen(f"{URL}/api/health", timeout=2) as response:
            return json.load(response).get("app") == "CheckStock"
    except (OSError, ValueError, AttributeError):
        return False


def port_is_busy() -> bool:
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex((HOST, PORT)) == 0


def open_browser_when_ready() -> None:
    for _ in range(60):
        if checkstock_is_running():
            webbrowser.open(URL)
            return
        time.sleep(0.5)


def main() -> None:
    use_browser = "--no-browser" not in sys.argv
    if checkstock_is_running():
        print(f"CheckStock уже запущен: {URL}")
        if use_browser:
            webbrowser.open(URL)
        return
    if port_is_busy():
        sys.exit(f"Порт {PORT} занят другой программой. Закройте её и повторите запуск.")

    try:
        os.environ["DATABASE_URL"] = prepare_database()
        # Импорт только здесь: подключение создаётся по готовому DATABASE_URL.
        from app.database import run_in_transaction
        from app.services import init_database

        run_in_transaction(init_database)
    except (SetupError, DomainError, SQLAlchemyError, psycopg.Error) as exc:
        sys.exit(f"\n{exc}\n\nВсе варианты запуска описаны в README.md.")

    if use_browser:
        threading.Thread(target=open_browser_when_ready, daemon=True).start()
    print(f"CheckStock: {URL}  (остановить: Ctrl+C)")
    uvicorn.run("app.main:app", host=HOST, port=PORT)


if __name__ == "__main__":
    main()

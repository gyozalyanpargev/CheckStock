from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

# Локальный PostgreSQL. Пользователя и базу при первом запуске создаёт run.py (см. local_postgres.py).
DEFAULT_DATABASE_URL = "postgresql+psycopg://checkstock:checkstock@127.0.0.1:5432/checkstock"


def normalize_url(url: str) -> str:
    """Принимает и привычные postgres:// / postgresql://, приводя их к драйверу psycopg 3."""
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def database_url() -> str:
    return normalize_url(os.getenv("DATABASE_URL") or DEFAULT_DATABASE_URL)

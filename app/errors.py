from __future__ import annotations

from typing import Any


class DomainError(Exception):
    """Понятный пользователю отказ. Любой DomainError откатывает транзакцию целиком."""

    def __init__(self, message: str, *, status: int = 409, code: str = "conflict", **extra: Any) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.extra = extra

    def as_dict(self) -> dict[str, Any]:
        return {"detail": self.message, "code": self.code, **self.extra}


def not_found(message: str) -> DomainError:
    return DomainError(message, status=404, code="not_found")

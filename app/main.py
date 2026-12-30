from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal, get_args
from urllib.parse import urlsplit

from fastapi import FastAPI, Header, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app import services
from app.config import STATIC_DIR
from app.database import RetryTransaction, run_in_transaction, run_snapshot
from app.errors import DomainError
from app.models import OPERATION_TYPES, IdempotencyKey
from app.schemas import MAX_ID, ActorPayload, FboIn, FbsIn, ReceiptIn, TransferIn, WarehouseIn

OperationType = Literal[
    "receipt",
    "transfer_ship",
    "transfer_receive",
    "fbs_reserve",
    "fbs_cancel",
    "fbs_ship",
    "fbo_ship",
    "fbo_receive",
]
assert get_args(OperationType) == OPERATION_TYPES

IdemKey = Annotated[
    str | None,
    Header(
        alias="Idempotency-Key",
        min_length=8,
        max_length=128,
        pattern=r"^[\x21-\x7e]+$",
        description="Уникальный ключ формы или кнопки. Повтор с тем же ключом возвращает прежний результат.",
    ),
]
DocId = Annotated[int, Path(ge=1, le=MAX_ID)]


@asynccontextmanager
async def lifespan(_: FastAPI):
    run_in_transaction(services.init_database)
    yield


app = FastAPI(
    title="CheckStock",
    description="Складской учёт «Где сейчас товар?»",
    version="1.0.0",
    lifespan=lifespan,
)


# ---------------------------------------------------------------- безопасность и ошибки

CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


def _is_foreign_origin(request: Request) -> bool:
    source = request.headers.get("origin") or request.headers.get("referer")
    if source is None:
        return False  # не браузер: curl, скрипт, тесты
    try:
        return urlsplit(source).netloc.lower() != request.headers.get("host", "").lower()
    except ValueError:
        return True


@app.middleware("http")
async def security_middleware(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    if request.method not in ("GET", "HEAD", "OPTIONS") and _is_foreign_origin(request):
        response: Response = JSONResponse(
            {"detail": "Запрос с чужого сайта отклонён.", "code": "foreign_origin"}, status_code=403
        )
    else:
        response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    if not request.url.path.startswith(("/docs", "/redoc")):  # Swagger UI грузит скрипты с CDN
        response.headers["Content-Security-Policy"] = CSP
    # Браузер сверяет версию файлов при каждом открытии: после обновления не нужен Ctrl+F5.
    response.headers["Cache-Control"] = "no-store" if request.url.path.startswith("/api") else "no-cache"
    return response


@app.exception_handler(DomainError)
def handle_domain_error(_: Request, exc: DomainError) -> JSONResponse:
    return JSONResponse(exc.as_dict(), status_code=exc.status)


@app.exception_handler(OperationalError)
def handle_database_down(_: Request, __: OperationalError) -> JSONResponse:
    return JSONResponse(
        {"detail": "База данных недоступна или занята. Повторите попытку.", "code": "database_unavailable"},
        status_code=503,
    )


FIELD_LABELS = {
    "qty": "Количество",
    "product_id": "Товар",
    "warehouse_id": "ФФ",
    "from_warehouse_id": "Откуда",
    "to_warehouse_id": "Куда",
    "sku": "Артикул",
    "name": "Название",
    "actor": "Сотрудник",
    "comment": "Комментарий",
    "marketplace": "Маркетплейс",
    "Idempotency-Key": "Idempotency-Key",
}


def _translate_validation(error: dict[str, Any]) -> str:
    ctx = error.get("ctx", {})
    message = {
        "missing": "обязательное поле",
        "greater_than_equal": f"не меньше {ctx.get('ge')}",
        "less_than_equal": f"не больше {ctx.get('le')}",
        "int_type": "нужно целое число",
        "int_parsing": "нужно целое число",
        "int_from_float": "нужно целое число",
        "string_too_short": "не должно быть пустым",
        "string_too_long": f"не длиннее {ctx.get('max_length')} символов",
        "literal_error": "недопустимое значение",
        "extra_forbidden": "неизвестное поле",
    }.get(error["type"])
    if message is None:
        message = str(ctx["error"]) if "error" in ctx else "недопустимое значение"
    field = next((str(x) for x in reversed(error["loc"]) if x in FIELD_LABELS), None)
    return f"{FIELD_LABELS[field]}: {message}" if field else message


@app.exception_handler(RequestValidationError)
def handle_validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    messages = list(dict.fromkeys(_translate_validation(e) for e in exc.errors()))
    return JSONResponse({"detail": "; ".join(messages), "code": "validation_error"}, status_code=422)


# ---------------------------------------------------------------- идемпотентность


def execute_once(
    key: str | None, action: str, payload: BaseModel, work: Callable[[Session], dict[str, Any]], status: int = 201
) -> JSONResponse:
    """Выполняет команду ровно один раз для данного Idempotency-Key.

    Ключ вставляется в той же транзакции, что и движение товара. Параллельный запрос с тем же ключом
    ждёт на уникальном индексе: если первый зафиксирован, получит его ответ, если откатился, выполнится сам.
    """
    canonical = json.dumps(payload.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    request_hash = hashlib.sha256(canonical.encode()).hexdigest()

    def transaction(s: Session) -> tuple[dict[str, Any], int, bool]:
        if key is None:
            return work(s), status, False
        inserted = s.scalar(
            pg_insert(IdempotencyKey)
            .values(key=key, action=action, request_hash=request_hash)
            .on_conflict_do_nothing()
            .returning(IdempotencyKey.key)
        )
        record = s.get(IdempotencyKey, key)
        if record is None:
            raise RetryTransaction  # ключ исчез между двумя запросами: базу только что сбросили
        if inserted is None:
            if (record.action, record.request_hash) != (action, request_hash):
                raise DomainError(
                    "Эта форма уже была подтверждена с другими данными. Проверьте историю операций.",
                    status=422,
                    code="idempotency_key_reused",
                )
            assert record.response is not None and record.status_code is not None
            return record.response, record.status_code, True
        result = work(s)
        record.response, record.status_code = result, status
        return result, status, False

    body, code, replayed = run_in_transaction(transaction)
    return JSONResponse(body, status_code=code, headers={"Idempotency-Replayed": "true"} if replayed else None)


# ---------------------------------------------------------------- чтение


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
def health() -> dict[str, str]:
    run_snapshot(lambda s: s.execute(text("SELECT 1")))
    return {"status": "ok", "app": "CheckStock"}


@app.get("/api/overview")
def overview() -> dict[str, Any]:
    return run_snapshot(services.get_overview)


@app.get("/api/operations")
def operations(
    product_id: Annotated[int | None, Query(ge=1, le=MAX_ID)] = None,
    type: Annotated[OperationType | None, Query()] = None,
    before_id: Annotated[int | None, Query(ge=1, le=MAX_ID)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    return run_snapshot(
        lambda s: services.list_operations(s, product_id=product_id, type_=type, before_id=before_id, limit=limit)
    )


@app.get("/api/ledger/check")
def ledger_check() -> dict[str, Any]:
    return run_snapshot(services.check_ledger)


# ---------------------------------------------------------------- движение товара


@app.post("/api/receipts", status_code=201)
def post_receipt(data: ReceiptIn, key: IdemKey = None) -> JSONResponse:
    return execute_once(key, "receipt", data, lambda s: services.create_receipt(s, data))


@app.post("/api/transfers", status_code=201)
def post_transfer(data: TransferIn, key: IdemKey = None) -> JSONResponse:
    return execute_once(key, "transfer_ship", data, lambda s: services.ship_transfer(s, data))


@app.post("/api/transfers/{document_id}/receive")
def post_transfer_receive(document_id: DocId, data: ActorPayload | None = None, key: IdemKey = None) -> JSONResponse:
    data = data or ActorPayload()
    return execute_once(
        key,
        f"transfer_receive:{document_id}",
        data,
        lambda s: services.receive_transfer(s, document_id, data.actor),
        200,
    )


@app.post("/api/fbs", status_code=201)
def post_fbs_reserve(data: FbsIn, key: IdemKey = None) -> JSONResponse:
    return execute_once(key, "fbs_reserve", data, lambda s: services.reserve_fbs(s, data))


@app.post("/api/fbs/{document_id}/ship")
def post_fbs_ship(document_id: DocId, data: ActorPayload | None = None, key: IdemKey = None) -> JSONResponse:
    data = data or ActorPayload()
    return execute_once(
        key, f"fbs_ship:{document_id}", data, lambda s: services.ship_fbs(s, document_id, data.actor), 200
    )


@app.post("/api/fbs/{document_id}/cancel")
def post_fbs_cancel(document_id: DocId, data: ActorPayload | None = None, key: IdemKey = None) -> JSONResponse:
    data = data or ActorPayload()
    return execute_once(
        key, f"fbs_cancel:{document_id}", data, lambda s: services.cancel_fbs(s, document_id, data.actor), 200
    )


@app.post("/api/fbo", status_code=201)
def post_fbo_ship(data: FboIn, key: IdemKey = None) -> JSONResponse:
    return execute_once(key, "fbo_ship", data, lambda s: services.ship_fbo(s, data))


@app.post("/api/fbo/{document_id}/receive")
def post_fbo_receive(document_id: DocId, data: ActorPayload | None = None, key: IdemKey = None) -> JSONResponse:
    data = data or ActorPayload()
    return execute_once(
        key, f"fbo_receive:{document_id}", data, lambda s: services.receive_fbo(s, document_id, data.actor), 200
    )


# ---------------------------------------------------------------- склады ФФ и сброс


@app.post("/api/warehouses", status_code=201)
def post_warehouse(data: WarehouseIn, key: IdemKey = None) -> JSONResponse:
    return execute_once(key, "warehouse_create", data, lambda s: services.create_warehouse(s, data.name))


@app.patch("/api/warehouses/{warehouse_id}")
def patch_warehouse(warehouse_id: DocId, data: WarehouseIn) -> dict[str, Any]:
    return run_in_transaction(lambda s: services.rename_warehouse(s, warehouse_id, data.name))


@app.delete("/api/warehouses/{warehouse_id}")
def remove_warehouse(warehouse_id: DocId) -> dict[str, Any]:
    return run_in_transaction(lambda s: services.delete_warehouse(s, warehouse_id))


@app.post("/api/reset")
def post_reset(x_requested_with: Annotated[str | None, Header()] = None) -> dict[str, Any]:
    # Чужая страница не может добавить свой заголовок без CORS-разрешения, которого приложение не даёт.
    if not x_requested_with:
        raise DomainError(
            "Сброс отклонён: нужен заголовок X-Requested-With.", status=403, code="missing_requested_with"
        )
    run_in_transaction(services.reset_demo_data)
    return run_snapshot(services.get_overview)


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

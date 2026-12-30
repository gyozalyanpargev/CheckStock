"""Бизнес-логика склада.

Порядок блокировок во всех операциях одинаков (документ -> склады -> остатки по возрастанию id),
поэтому параллельные операции ждут друг друга, а не попадают во взаимную блокировку.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from app import models as m
from app.errors import DomainError, not_found
from app.schema import ensure_schema
from app.schemas import FboIn, FbsIn, ReceiptIn, TransferIn

OPERATION_LABELS = {
    "receipt": "Приход на ФФ",
    "transfer_ship": "Отправка перемещения",
    "transfer_receive": "Приёмка перемещения",
    "fbs_reserve": "Резерв FBS",
    "fbs_cancel": "Отмена резерва FBS",
    "fbs_ship": "Отправка FBS",
    "fbo_ship": "Отправка FBO",
    "fbo_receive": "Приёмка FBO",
}
STATUS_LABELS = {
    ("transfer", "in_transit"): "В пути между ФФ",
    ("transfer", "received"): "Принято на ФФ",
    ("fbs", "reserved"): "В резерве",
    ("fbs", "cancelled"): "Резерв отменён",
    ("fbs", "in_transit"): "В пути к клиенту",
    ("fbo", "in_transit"): "В пути на МП",
    ("fbo", "received"): "Принято на МП",
}
KIND_LABELS = {"transfer": "Перемещение", "fbs": "Заказ FBS", "fbo": "Поставка FBO"}


def fold(value: str) -> str:
    """Ключ сравнения без учёта регистра, корректный и для кириллицы."""
    return value.strip().casefold()


def display_name(warehouse: m.Warehouse) -> str:
    return f"{warehouse.name} (удалён)" if warehouse.is_deleted else warehouse.name


# ---------------------------------------------------------------- блокировки


def _lock_warehouses(s: Session, ids: Iterable[int]) -> dict[int, m.Warehouse]:
    """FOR SHARE: операции не мешают друг другу, но удаление склада дождётся их завершения."""
    wanted = sorted(set(ids))
    rows = s.scalars(
        select(m.Warehouse).where(m.Warehouse.id.in_(wanted)).order_by(m.Warehouse.id).with_for_update(read=True)
    ).all()
    found = {w.id: w for w in rows}
    if len(found) != len(wanted):
        raise not_found("ФФ не найден. Обновите страницу.")
    return found


def _lock_stock(s: Session, product_id: int, warehouse_id: int) -> m.Stock:
    s.execute(
        pg_insert(m.Stock)
        .values(product_id=product_id, warehouse_id=warehouse_id, available_qty=0, reserved_fbs_qty=0)
        .on_conflict_do_nothing()
    )
    return s.scalars(
        select(m.Stock)
        .where(m.Stock.product_id == product_id, m.Stock.warehouse_id == warehouse_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()


def _lock_document(s: Session, document_id: int, kind: str) -> m.Document:
    doc = s.scalars(
        select(m.Document).where(m.Document.id == document_id, m.Document.kind == kind).with_for_update()
    ).one_or_none()
    if doc is None:
        raise not_found(f"{KIND_LABELS[kind]} №{document_id}: документ не найден.")
    return doc


def _get_product(s: Session, product_id: int) -> m.Product:
    product = s.get(m.Product, product_id)
    if product is None:
        raise not_found("Товар не найден. Обновите страницу.")
    return product


# ---------------------------------------------------------------- проверки


def _require_active(warehouse: m.Warehouse, action: str) -> None:
    if warehouse.is_deleted:
        raise DomainError(
            f"ФФ «{warehouse.name}» удалён: {action} нельзя. "
            "С удалённого склада можно только переместить остатки на активный ФФ.",
            code="warehouse_deleted",
        )


def _require_status(doc: m.Document, expected: str, action: str) -> None:
    if doc.status != expected:
        raise DomainError(
            f"{KIND_LABELS[doc.kind]} №{doc.id}: {action} нельзя, текущий статус «{STATUS_LABELS[(doc.kind, doc.status)]}».",
            code="wrong_status",
            status_now=doc.status,
        )


def _require_available(
    s: Session,
    *,
    product: m.Product,
    warehouse: m.Warehouse,
    stock: m.Stock,
    qty: int,
    destination: m.Warehouse | None = None,
) -> None:
    """Хватает ли доступного остатка именно на выбранном ФФ. Если нет, объясняет, где товар и что делать."""
    here = stock.available_qty
    if qty <= here:
        return

    rows = s.execute(
        select(m.Warehouse, m.Stock.available_qty)
        .join(m.Stock, m.Stock.warehouse_id == m.Warehouse.id)
        .where(
            m.Stock.product_id == product.id, m.Stock.warehouse_id != warehouse.id, m.Stock.available_qty > 0
        )
        .order_by(m.Warehouse.is_deleted, m.Stock.available_qty.desc(), m.Warehouse.id)
    ).all()
    elsewhere = sum(q for w, q in rows if not w.is_deleted)
    shortage = qty - here

    # Везти товар можно только на активный склад; забирать его у получателя перемещения бессмысленно.
    sources = [] if warehouse.is_deleted else [(w, q) for w, q in rows if destination is None or w.id != destination.id]
    suggestions: list[dict[str, Any]] = []
    uncovered = shortage
    for source, available in sources:
        take = min(available, uncovered)
        if take <= 0:
            break
        suggestions.append(
            {
                "from_warehouse_id": source.id,
                "from_warehouse_name": display_name(source),
                "to_warehouse_id": warehouse.id,
                "to_warehouse_name": warehouse.name,
                "available_qty": available,
                "move_qty": take,
            }
        )
        uncovered -= take

    reserved = f" (ещё {stock.reserved_fbs_qty} шт. в резерве FBS)" if stock.reserved_fbs_qty else ""
    parts = [
        f"Недостаточно {product.sku} на ФФ «{display_name(warehouse)}»: "
        f"доступно {here} шт.{reserved}, запрошено {qty} шт., не хватает {shortage} шт.",
        f"На остальных активных ФФ суммарно доступно {elsewhere} шт.",
    ]
    if suggestions:
        moves = ", ".join(f"{x['move_qty']} шт. с ФФ «{x['from_warehouse_name']}»" for x in suggestions)
        parts.append(f"Подсказка: переместите на «{warehouse.name}» {moves}.")
        if uncovered:
            parts.append(f"После этого всё ещё не хватит {uncovered} шт.: уменьшите количество или оформите приход.")
    elif destination is not None and any(w.id == destination.id for w, _ in rows):
        already = next(q for w, q in rows if w.id == destination.id)
        parts.append(f"На складе-получателе «{destination.name}» уже есть {already} шт. Укажите не больше {here} шт.")
    elif here:
        parts.append(f"Подсказка: укажите не больше {here} шт. или оформите приход.")
    else:
        parts.append("Подсказка: перемещать неоткуда, оформите приход.")

    raise DomainError(
        " ".join(parts),
        code="insufficient_stock",
        shortage={
            "product_id": product.id,
            "sku": product.sku,
            "warehouse_id": warehouse.id,
            "warehouse_name": display_name(warehouse),
            "requested_qty": qty,
            "available_here": here,
            "available_elsewhere": elsewhere,
            "missing_qty": shortage,
            "suggestions": suggestions,
        },
    )


# ---------------------------------------------------------------- журнал


def _post(
    s: Session,
    *,
    type_: str,
    product: m.Product,
    qty: int,
    entries: list[tuple[str, int, int]],
    stocks: dict[int, m.Stock],
    actor: str,
    comment: str = "",
    source: int | None = None,
    target: int | None = None,
    document: m.Document | None = None,
) -> m.Operation:
    """Единственное место, где меняются остатки: проводка и остаток пишутся вместе."""
    operation = m.Operation(
        type=type_,
        product_id=product.id,
        qty=qty,
        from_warehouse_id=source,
        to_warehouse_id=target,
        document_id=document.id if document else None,
        actor=actor or "Оператор",
        comment=comment,
    )
    s.add(operation)
    s.flush()
    for bucket, warehouse_id, delta in entries:
        s.add(
            m.LedgerEntry(
                operation_id=operation.id,
                product_id=product.id,
                warehouse_id=warehouse_id,
                bucket=bucket,
                delta=delta,
            )
        )
        if bucket == m.AVAILABLE:
            stocks[warehouse_id].available_qty += delta
        elif bucket == m.RESERVED_FBS:
            stocks[warehouse_id].reserved_fbs_qty += delta
    s.flush()
    return operation


def _result(s: Session, operation: m.Operation, document: m.Document | None = None) -> dict[str, Any]:
    product = _get_product(s, operation.product_id)
    result: dict[str, Any] = {
        "operation_id": operation.id,
        "type": operation.type,
        "type_label": OPERATION_LABELS[operation.type],
        "product_id": product.id,
        "sku": product.sku,
        "qty": operation.qty,
    }
    if document is not None:
        result["document"] = {
            "id": document.id,
            "kind": document.kind,
            "status": document.status,
            "status_label": STATUS_LABELS[(document.kind, document.status)],
        }
    return result


# ---------------------------------------------------------------- приход


def _resolve_receipt_product(s: Session, data: ReceiptIn) -> m.Product:
    if data.product_id is not None:
        return _get_product(s, data.product_id)

    assert data.sku is not None
    key = fold(data.sku)
    existing = s.scalars(select(m.Product).where(m.Product.sku_key == key)).one_or_none()
    if existing is None:
        if not data.name:
            raise DomainError("Укажите название нового товара.", status=422, code="name_required")
        s.execute(
            pg_insert(m.Product).values(sku=data.sku, sku_key=key, name=data.name).on_conflict_do_nothing()
        )
        existing = s.scalars(select(m.Product).where(m.Product.sku_key == key)).one()
    if data.name and fold(data.name) != fold(existing.name):
        raise DomainError(
            f"Артикул {existing.sku} уже занят товаром «{existing.name}». "
            "Выберите его из списка или укажите другой артикул.",
            code="sku_exists",
            product_id=existing.id,
        )
    return existing


def create_receipt(s: Session, data: ReceiptIn) -> dict[str, Any]:
    warehouse = _lock_warehouses(s, [data.warehouse_id])[data.warehouse_id]
    _require_active(warehouse, "оформить приход")
    product = _resolve_receipt_product(s, data)
    stock = _lock_stock(s, product.id, warehouse.id)
    operation = _post(
        s,
        type_="receipt",
        product=product,
        qty=data.qty,
        entries=[(m.AVAILABLE, warehouse.id, data.qty)],
        stocks={warehouse.id: stock},
        target=warehouse.id,
        actor=data.actor,
        comment=data.comment,
    )
    return _result(s, operation)


# ---------------------------------------------------------------- перемещение между ФФ


def ship_transfer(s: Session, data: TransferIn) -> dict[str, Any]:
    if data.from_warehouse_id == data.to_warehouse_id:
        raise DomainError("Склад-отправитель и склад-получатель совпадают.", status=422, code="same_warehouse")
    warehouses = _lock_warehouses(s, [data.from_warehouse_id, data.to_warehouse_id])
    source, target = warehouses[data.from_warehouse_id], warehouses[data.to_warehouse_id]
    # Отправитель может быть удалён: это единственный способ вывезти с него остатки.
    _require_active(target, "перемещать на него товар")
    product = _get_product(s, data.product_id)
    stock = _lock_stock(s, product.id, source.id)
    _require_available(s, product=product, warehouse=source, stock=stock, qty=data.qty, destination=target)

    doc = m.Document(
        kind="transfer",
        status="in_transit",
        product_id=product.id,
        qty=data.qty,
        from_warehouse_id=source.id,
        to_warehouse_id=target.id,
        comment=data.comment,
    )
    s.add(doc)
    s.flush()
    operation = _post(
        s,
        type_="transfer_ship",
        product=product,
        qty=data.qty,
        entries=[(m.AVAILABLE, source.id, -data.qty), (m.IN_TRANSIT_FF, target.id, data.qty)],
        stocks={source.id: stock},
        source=source.id,
        target=target.id,
        document=doc,
        actor=data.actor,
        comment=data.comment,
    )
    return _result(s, operation, doc)


def receive_transfer(s: Session, document_id: int, actor: str) -> dict[str, Any]:
    doc = _lock_document(s, document_id, "transfer")
    _require_status(doc, "in_transit", "принять")
    assert doc.to_warehouse_id is not None
    # Если получателя удалили, пока товар ехал, приёмка завершается: иначе товар навсегда завис бы «в пути».
    _lock_warehouses(s, [doc.to_warehouse_id])
    product = _get_product(s, doc.product_id)
    stock = _lock_stock(s, product.id, doc.to_warehouse_id)
    doc.status = "received"
    operation = _post(
        s,
        type_="transfer_receive",
        product=product,
        qty=doc.qty,
        entries=[(m.IN_TRANSIT_FF, doc.to_warehouse_id, -doc.qty), (m.AVAILABLE, doc.to_warehouse_id, doc.qty)],
        stocks={doc.to_warehouse_id: stock},
        source=doc.from_warehouse_id,
        target=doc.to_warehouse_id,
        document=doc,
        actor=actor,
    )
    return _result(s, operation, doc)


# ---------------------------------------------------------------- FBS


def reserve_fbs(s: Session, data: FbsIn) -> dict[str, Any]:
    warehouse = _lock_warehouses(s, [data.warehouse_id])[data.warehouse_id]
    _require_active(warehouse, "зарезервировать товар")
    product = _get_product(s, data.product_id)
    stock = _lock_stock(s, product.id, warehouse.id)
    _require_available(s, product=product, warehouse=warehouse, stock=stock, qty=data.qty)

    doc = m.Document(
        kind="fbs",
        status="reserved",
        product_id=product.id,
        qty=data.qty,
        from_warehouse_id=warehouse.id,
        marketplace=data.marketplace,
        comment=data.comment,
    )
    s.add(doc)
    s.flush()
    operation = _post(
        s,
        type_="fbs_reserve",
        product=product,
        qty=data.qty,
        entries=[(m.AVAILABLE, warehouse.id, -data.qty), (m.RESERVED_FBS, warehouse.id, data.qty)],
        stocks={warehouse.id: stock},
        source=warehouse.id,
        target=warehouse.id,
        document=doc,
        actor=data.actor,
        comment=data.comment,
    )
    return _result(s, operation, doc)


def _finish_fbs(s: Session, document_id: int, actor: str, *, ship: bool) -> dict[str, Any]:
    doc = _lock_document(s, document_id, "fbs")
    _require_status(doc, "reserved", "отправить" if ship else "отменить резерв")
    # Удалённый склад не мешает закончить уже начатый заказ.
    warehouse_id = doc.from_warehouse_id
    _lock_warehouses(s, [warehouse_id])
    product = _get_product(s, doc.product_id)
    stock = _lock_stock(s, product.id, warehouse_id)
    doc.status = "in_transit" if ship else "cancelled"
    operation = _post(
        s,
        type_="fbs_ship" if ship else "fbs_cancel",
        product=product,
        qty=doc.qty,
        entries=[
            (m.RESERVED_FBS, warehouse_id, -doc.qty),
            (m.IN_TRANSIT_FBS if ship else m.AVAILABLE, warehouse_id, doc.qty),
        ],
        stocks={warehouse_id: stock},
        source=warehouse_id,
        target=None if ship else warehouse_id,
        document=doc,
        actor=actor,
    )
    return _result(s, operation, doc)


def ship_fbs(s: Session, document_id: int, actor: str) -> dict[str, Any]:
    return _finish_fbs(s, document_id, actor, ship=True)


def cancel_fbs(s: Session, document_id: int, actor: str) -> dict[str, Any]:
    return _finish_fbs(s, document_id, actor, ship=False)


# ---------------------------------------------------------------- FBO


def ship_fbo(s: Session, data: FboIn) -> dict[str, Any]:
    warehouse = _lock_warehouses(s, [data.warehouse_id])[data.warehouse_id]
    _require_active(warehouse, "отправить поставку FBO")
    product = _get_product(s, data.product_id)
    stock = _lock_stock(s, product.id, warehouse.id)
    _require_available(s, product=product, warehouse=warehouse, stock=stock, qty=data.qty)

    doc = m.Document(
        kind="fbo",
        status="in_transit",
        product_id=product.id,
        qty=data.qty,
        from_warehouse_id=warehouse.id,
        marketplace=data.marketplace,
        comment=data.comment,
    )
    s.add(doc)
    s.flush()
    operation = _post(
        s,
        type_="fbo_ship",
        product=product,
        qty=data.qty,
        entries=[(m.AVAILABLE, warehouse.id, -data.qty), (m.IN_TRANSIT_FBO, warehouse.id, data.qty)],
        stocks={warehouse.id: stock},
        source=warehouse.id,
        document=doc,
        actor=data.actor,
        comment=data.comment,
    )
    return _result(s, operation, doc)


def receive_fbo(s: Session, document_id: int, actor: str) -> dict[str, Any]:
    doc = _lock_document(s, document_id, "fbo")
    _require_status(doc, "in_transit", "принять")
    product = _get_product(s, doc.product_id)
    doc.status = "received"
    operation = _post(
        s,
        type_="fbo_receive",
        product=product,
        qty=doc.qty,
        entries=[(m.IN_TRANSIT_FBO, doc.from_warehouse_id, -doc.qty)],
        stocks={},
        source=doc.from_warehouse_id,
        document=doc,
        actor=actor,
    )
    return _result(s, operation, doc)


# ---------------------------------------------------------------- склады ФФ


def _warehouse_dict(w: m.Warehouse) -> dict[str, Any]:
    return {
        "id": w.id,
        "name": w.name,
        "display_name": display_name(w),
        "is_deleted": w.is_deleted,
        "deleted_at": w.deleted_at.isoformat() if w.deleted_at else None,
    }


def _flush_unique_name(s: Session, name: str) -> None:
    try:
        s.flush()
    except IntegrityError as exc:
        raise DomainError(f"Активный ФФ «{name}» уже существует.", code="name_exists") from exc


def _lock_warehouse_for_change(s: Session, warehouse_id: int) -> m.Warehouse:
    warehouse = s.scalars(select(m.Warehouse).where(m.Warehouse.id == warehouse_id).with_for_update()).one_or_none()
    if warehouse is None:
        raise not_found("ФФ не найден. Обновите страницу.")
    return warehouse


def create_warehouse(s: Session, name: str) -> dict[str, Any]:
    warehouse = m.Warehouse(name=name, name_key=fold(name), is_deleted=False)
    s.add(warehouse)
    _flush_unique_name(s, name)
    return _warehouse_dict(warehouse)


def rename_warehouse(s: Session, warehouse_id: int, name: str) -> dict[str, Any]:
    warehouse = _lock_warehouse_for_change(s, warehouse_id)
    if warehouse.is_deleted:
        raise DomainError("Удалённый ФФ нельзя переименовать.", code="warehouse_deleted")
    warehouse.name, warehouse.name_key = name, fold(name)
    _flush_unique_name(s, name)
    return _warehouse_dict(warehouse)


def delete_warehouse(s: Session, warehouse_id: int) -> dict[str, Any]:
    """Мягкое удаление: остатки, документы и журнал не трогаем. Повторное удаление безвредно."""
    warehouse = _lock_warehouse_for_change(s, warehouse_id)
    if not warehouse.is_deleted:
        warehouse.is_deleted = True
        warehouse.deleted_at = dt.datetime.now(dt.timezone.utc)
        s.flush()
    left = s.scalar(select(func.coalesce(func.sum(m.Stock.physical_qty), 0)).where(m.Stock.warehouse_id == warehouse_id))
    return {**_warehouse_dict(warehouse), "physical_qty_left": int(left or 0)}


# ---------------------------------------------------------------- чтение


def _in_transit(s: Session) -> dict[tuple[int, str], int]:
    rows = s.execute(
        select(m.Document.product_id, m.Document.kind, func.sum(m.Document.qty))
        .where(m.Document.status == "in_transit")
        .group_by(m.Document.product_id, m.Document.kind)
    )
    return {(pid, kind): int(q) for pid, kind, q in rows}


def _document_dict(doc: m.Document, product: m.Product, source: m.Warehouse, target: m.Warehouse | None) -> dict[str, Any]:
    return {
        "id": doc.id,
        "kind": doc.kind,
        "kind_label": KIND_LABELS[doc.kind],
        "status": doc.status,
        "status_label": STATUS_LABELS[(doc.kind, doc.status)],
        "sku": product.sku,
        "product_name": product.name,
        "qty": doc.qty,
        "from_label": display_name(source),
        "to_label": display_name(target) if target else (doc.marketplace if doc.kind == "fbo" else "Клиент"),
        "marketplace": doc.marketplace,
        "comment": doc.comment,
    }


def get_overview(s: Session) -> dict[str, Any]:
    warehouses = s.scalars(select(m.Warehouse).order_by(m.Warehouse.is_deleted, m.Warehouse.id)).all()
    products = s.scalars(select(m.Product).order_by(m.Product.sku_key)).all()
    stock = {(x.product_id, x.warehouse_id): x for x in s.scalars(select(m.Stock))}
    transit = _in_transit(s)

    product_rows = []
    per_warehouse = {w.id: {"physical_qty": 0, "available_qty": 0, "reserved_fbs_qty": 0, "sku_count": 0} for w in warehouses}
    for p in products:
        rows = []
        for w in warehouses:
            item = stock.get((p.id, w.id))
            available, reserved = (item.available_qty, item.reserved_fbs_qty) if item else (0, 0)
            if w.is_deleted and not (available or reserved):
                continue  # пустой удалённый склад в таблице остатков только мешает
            rows.append(
                {
                    "warehouse_id": w.id,
                    "warehouse_name": w.name,
                    "is_deleted": w.is_deleted,
                    "physical_qty": available + reserved,
                    "available_qty": available,
                    "reserved_fbs_qty": reserved,
                }
            )
            total = per_warehouse[w.id]
            total["physical_qty"] += available + reserved
            total["available_qty"] += available
            total["reserved_fbs_qty"] += reserved
            total["sku_count"] += 1 if available + reserved else 0
        product_rows.append(
            {
                "id": p.id,
                "sku": p.sku,
                "name": p.name,
                "physical_qty": sum(r["physical_qty"] for r in rows),
                "available_qty": sum(r["available_qty"] for r in rows),
                "reserved_fbs_qty": sum(r["reserved_fbs_qty"] for r in rows),
                "in_transit_ff_qty": transit.get((p.id, "transfer"), 0),
                "in_transit_fbo_qty": transit.get((p.id, "fbo"), 0),
                "in_transit_fbs_qty": transit.get((p.id, "fbs"), 0),
                "stock": rows,
            }
        )

    totals_keys = (
        "physical_qty",
        "available_qty",
        "reserved_fbs_qty",
        "in_transit_ff_qty",
        "in_transit_fbo_qty",
        "in_transit_fbs_qty",
    )
    source, target = aliased(m.Warehouse), aliased(m.Warehouse)
    pending = s.execute(
        select(m.Document, m.Product, source, target)
        .join(m.Product, m.Product.id == m.Document.product_id)
        .join(source, source.id == m.Document.from_warehouse_id)
        .outerjoin(target, target.id == m.Document.to_warehouse_id)
        .where(
            (m.Document.status == "reserved")
            | ((m.Document.status == "in_transit") & m.Document.kind.in_(("transfer", "fbo")))
        )
        .order_by(m.Document.id.desc())
    ).all()
    return {
        "totals": {k: sum(p[k] for p in product_rows) for k in totals_keys},
        "warehouses": [{**_warehouse_dict(w), **per_warehouse[w.id]} for w in warehouses],
        "products": product_rows,
        "pending_documents": [_document_dict(*row) for row in pending],
    }


def list_operations(
    s: Session, *, product_id: int | None, type_: str | None, before_id: int | None, limit: int
) -> dict[str, Any]:
    source, target = aliased(m.Warehouse), aliased(m.Warehouse)
    query = (
        select(m.Operation, m.Product, m.Document, source, target)
        .join(m.Product, m.Product.id == m.Operation.product_id)
        .outerjoin(m.Document, m.Document.id == m.Operation.document_id)
        .outerjoin(source, source.id == m.Operation.from_warehouse_id)
        .outerjoin(target, target.id == m.Operation.to_warehouse_id)
        .order_by(m.Operation.id.desc())
        .limit(limit + 1)
    )
    if product_id is not None:
        query = query.where(m.Operation.product_id == product_id)
    if type_ is not None:
        query = query.where(m.Operation.type == type_)
    if before_id is not None:
        query = query.where(m.Operation.id < before_id)
    rows = s.execute(query).all()

    items = []
    for op, product, doc, src, dst in rows[:limit]:
        items.append(
            {
                "id": op.id,
                "created_at": op.created_at.isoformat(),
                "type": op.type,
                "type_label": OPERATION_LABELS[op.type],
                "sku": product.sku,
                "product_name": product.name,
                "qty": op.qty,
                "from_label": _from_label(op, src),
                "to_label": _to_label(op, doc, dst),
                "document_id": op.document_id,
                "document_label": f"{KIND_LABELS[doc.kind]} №{doc.id}" if doc else None,
                "status": doc.status if doc else "received",
                "status_label": STATUS_LABELS[(doc.kind, doc.status)] if doc else "Оприходовано",
                "actor": op.actor,
                "comment": op.comment,
            }
        )
    return {"items": items, "next_before_id": items[-1]["id"] if len(rows) > limit else None}


def _from_label(op: m.Operation, source: m.Warehouse | None) -> str:
    if source is None:
        return "Поставщик"
    name = display_name(source)
    return {
        "fbs_reserve": f"{name}: доступно",
        "fbs_cancel": f"{name}: резерв",
        "fbs_ship": f"{name}: резерв",
    }.get(op.type, name)


def _to_label(op: m.Operation, doc: m.Document | None, target: m.Warehouse | None) -> str:
    if op.type == "fbs_ship":
        return "Клиент"
    if op.type in ("fbo_ship", "fbo_receive"):
        return f"Склад {doc.marketplace}" if doc and doc.marketplace else "Склад МП"
    assert target is not None
    name = display_name(target)
    return {"fbs_reserve": f"{name}: резерв", "fbs_cancel": f"{name}: доступно"}.get(op.type, name)


def check_ledger(s: Session) -> dict[str, Any]:
    """Сверка: сумма проводок журнала должна совпадать с остатками и товаром в пути."""
    rows = s.execute(
        select(m.LedgerEntry.product_id, m.LedgerEntry.warehouse_id, m.LedgerEntry.bucket, func.sum(m.LedgerEntry.delta))
        .group_by(m.LedgerEntry.product_id, m.LedgerEntry.warehouse_id, m.LedgerEntry.bucket)
    )
    ledger = {(pid, wid, bucket): int(q) for pid, wid, bucket, q in rows if q}
    actual: dict[tuple[int, int, str], int] = {}
    for x in s.scalars(select(m.Stock)):
        actual[(x.product_id, x.warehouse_id, m.AVAILABLE)] = x.available_qty
        actual[(x.product_id, x.warehouse_id, m.RESERVED_FBS)] = x.reserved_fbs_qty
    bucket_of = {"transfer": m.IN_TRANSIT_FF, "fbo": m.IN_TRANSIT_FBO, "fbs": m.IN_TRANSIT_FBS}
    for doc in s.scalars(select(m.Document).where(m.Document.status == "in_transit")):
        warehouse_id = doc.to_warehouse_id if doc.kind == "transfer" else doc.from_warehouse_id
        key = (doc.product_id, warehouse_id, bucket_of[doc.kind])
        actual[key] = actual.get(key, 0) + doc.qty
    mismatches = [
        {"product_id": k[0], "warehouse_id": k[1], "bucket": k[2], "ledger": ledger.get(k, 0), "actual": actual.get(k, 0)}
        for k in sorted(ledger.keys() | actual.keys())
        if ledger.get(k, 0) != actual.get(k, 0)
    ]
    return {"balanced": not mismatches, "mismatches": mismatches}


# ---------------------------------------------------------------- тестовые данные

DEMO_PRODUCTS = (("SKU-101", "Органайзер"), ("SKU-102", "Контейнер"), ("SKU-103", "Корзина"))
DEMO_RECEIPTS = (("SKU-101", "Север", 10), ("SKU-101", "Юг", 6), ("SKU-102", "Север", 5), ("SKU-103", "Юг", 4))


def seed_demo_data(s: Session) -> None:
    """Тестовый приход идёт через обычную операцию прихода, поэтому сразу попадает в журнал."""
    warehouses = {name: create_warehouse(s, name)["id"] for name in ("Север", "Юг")}
    names = dict(DEMO_PRODUCTS)
    for sku, warehouse, qty in DEMO_RECEIPTS:
        create_receipt(
            s,
            ReceiptIn(
                warehouse_id=warehouses[warehouse],
                sku=sku,
                name=names[sku],
                qty=qty,
                actor="Система",
                comment="Тестовый приход",
            ),
        )


def _lock_schema(s: Session) -> None:
    """Защищает от одновременного старта процессов и сброса."""
    s.execute(text("SELECT pg_advisory_xact_lock(8085)"))


def reset_demo_data(s: Session) -> None:
    _lock_schema(s)
    ensure_schema(s.connection())
    tables = ", ".join(t.name for t in m.Base.metadata.sorted_tables)
    s.execute(text(f"TRUNCATE {tables} RESTART IDENTITY"))
    seed_demo_data(s)


def init_database(s: Session) -> None:
    """Готовит схему (несовместимую старую пересоздаёт) и наполняет пустую базу. Совместимые данные не трогает."""
    _lock_schema(s)
    ensure_schema(s.connection())
    if s.scalar(select(func.count()).select_from(m.Warehouse)) == 0:
        seed_demo_data(s)

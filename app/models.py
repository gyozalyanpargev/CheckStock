from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import (
    DDL,
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    event,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Корзины журнала: где физически или логически находится товар.
AVAILABLE = "available"
RESERVED_FBS = "reserved_fbs"
IN_TRANSIT_FF = "in_transit_ff"
IN_TRANSIT_FBO = "in_transit_fbo"
IN_TRANSIT_FBS = "in_transit_fbs"
BUCKETS = (AVAILABLE, RESERVED_FBS, IN_TRANSIT_FF, IN_TRANSIT_FBO, IN_TRANSIT_FBS)

OPERATION_TYPES = (
    "receipt",
    "transfer_ship",
    "transfer_receive",
    "fbs_reserve",
    "fbs_cancel",
    "fbs_ship",
    "fbo_ship",
    "fbo_receive",
)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Base(DeclarativeBase):
    pass


class Warehouse(Base):
    __tablename__ = "warehouses"
    __table_args__ = (
        CheckConstraint("is_deleted = (deleted_at IS NOT NULL)", name="ck_warehouse_deleted_at"),
        # Имя уникально только среди активных: после удаления «Юг» можно завести новый «Юг».
        Index("uq_warehouse_active_name", "name_key", unique=True, postgresql_where=text("NOT is_deleted")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    name_key: Mapped[str] = mapped_column(String(240))
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    deleted_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Product(Base):
    __tablename__ = "products"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    sku: Mapped[str] = mapped_column(String(40))
    sku_key: Mapped[str] = mapped_column(String(120), unique=True)
    name: Mapped[str] = mapped_column(String(120))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Stock(Base):
    """Текущий остаток товара на ФФ. Меняется только вместе с записью в журнал (services._post)."""

    __tablename__ = "stock"
    __table_args__ = (
        CheckConstraint("available_qty >= 0", name="ck_stock_available"),
        CheckConstraint("reserved_fbs_qty >= 0", name="ck_stock_reserved"),
    )

    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"), primary_key=True)
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("warehouses.id", ondelete="RESTRICT"), primary_key=True)
    available_qty: Mapped[int] = mapped_column(BigInteger, default=0)
    reserved_fbs_qty: Mapped[int] = mapped_column(BigInteger, default=0)
    # Инвариант «физически = доступно + резерв» считает сама база, рассинхронизировать его нельзя.
    physical_qty: Mapped[int] = mapped_column(
        BigInteger, Computed("available_qty + reserved_fbs_qty", persisted=True)
    )


class Document(Base):
    """Перемещение, заказ FBS или поставка FBO: то, у чего есть жизненный цикл."""

    __tablename__ = "documents"
    __table_args__ = (
        CheckConstraint("qty > 0", name="ck_document_qty"),
        CheckConstraint(
            "(kind = 'transfer' AND status IN ('in_transit', 'received') AND to_warehouse_id IS NOT NULL"
            " AND to_warehouse_id <> from_warehouse_id)"
            " OR (kind = 'fbs' AND status IN ('reserved', 'cancelled', 'in_transit') AND to_warehouse_id IS NULL)"
            " OR (kind = 'fbo' AND status IN ('in_transit', 'received') AND to_warehouse_id IS NULL)",
            name="ck_document_lifecycle",
        ),
        Index("ix_documents_status", "status", "kind"),
        Index("ix_documents_product", "product_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(12))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"))
    qty: Mapped[int] = mapped_column(BigInteger)
    from_warehouse_id: Mapped[int] = mapped_column(ForeignKey("warehouses.id", ondelete="RESTRICT"))
    to_warehouse_id: Mapped[int | None] = mapped_column(ForeignKey("warehouses.id", ondelete="RESTRICT"))
    marketplace: Mapped[str | None] = mapped_column(String(20))
    comment: Mapped[str] = mapped_column(String(240), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Operation(Base):
    """Шапка записи журнала: кто, что, сколько, откуда и куда."""

    __tablename__ = "operations"
    __table_args__ = (
        CheckConstraint("qty > 0", name="ck_operation_qty"),
        CheckConstraint(_in("type", OPERATION_TYPES), name="ck_operation_type"),
        Index("ix_operations_product", "product_id", "id"),
        Index("ix_operations_type", "type", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    type: Mapped[str] = mapped_column(String(20))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"))
    qty: Mapped[int] = mapped_column(BigInteger)
    from_warehouse_id: Mapped[int | None] = mapped_column(ForeignKey("warehouses.id", ondelete="RESTRICT"))
    to_warehouse_id: Mapped[int | None] = mapped_column(ForeignKey("warehouses.id", ondelete="RESTRICT"))
    document_id: Mapped[int | None] = mapped_column(ForeignKey("documents.id", ondelete="RESTRICT"))
    actor: Mapped[str] = mapped_column(String(60))
    comment: Mapped[str] = mapped_column(String(240), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class LedgerEntry(Base):
    """Проводка: изменение одной корзины. Сумма проводок обязана равняться остаткам."""

    __tablename__ = "ledger_entries"
    __table_args__ = (
        CheckConstraint("delta <> 0", name="ck_ledger_delta"),
        CheckConstraint(_in("bucket", BUCKETS), name="ck_ledger_bucket"),
        Index("ix_ledger_balance", "product_id", "warehouse_id", "bucket"),
        Index("ix_ledger_operation", "operation_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    operation_id: Mapped[int] = mapped_column(ForeignKey("operations.id", ondelete="RESTRICT"))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"))
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("warehouses.id", ondelete="RESTRICT"))
    bucket: Mapped[str] = mapped_column(String(16))
    delta: Mapped[int] = mapped_column(BigInteger)


class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    action: Mapped[str] = mapped_column(String(80))
    request_hash: Mapped[str] = mapped_column(String(64))
    status_code: Mapped[int | None] = mapped_column(Integer)
    response: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# Журнал только пополняется: UPDATE и DELETE запрещены самой базой, а не договорённостью в коде.
event.listen(
    Base.metadata,
    "after_create",
    DDL(
        """
        CREATE OR REPLACE FUNCTION checkstock_ledger_is_append_only() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'Журнал операций нельзя изменять: %% на %%', TG_OP, TG_TABLE_NAME;
        END;
        $$ LANGUAGE plpgsql;
        DROP TRIGGER IF EXISTS operations_append_only ON operations;
        CREATE TRIGGER operations_append_only BEFORE UPDATE OR DELETE ON operations
            FOR EACH ROW EXECUTE FUNCTION checkstock_ledger_is_append_only();
        DROP TRIGGER IF EXISTS ledger_entries_append_only ON ledger_entries;
        CREATE TRIGGER ledger_entries_append_only BEFORE UPDATE OR DELETE ON ledger_entries
            FOR EACH ROW EXECUTE FUNCTION checkstock_ledger_is_append_only();
        """
    ),
)

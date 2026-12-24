from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

MAX_ID = 2_147_483_647
MAX_QTY = 1_000_000
CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def _no_control_chars(value: str) -> str:
    if CONTROL_CHARS.search(value):
        raise ValueError("Недопустимые управляющие символы.")
    return value


Id = Annotated[int, Field(ge=1, le=MAX_ID, strict=True)]
Qty = Annotated[int, Field(ge=1, le=MAX_QTY, strict=True)]
Name = Annotated[str, Field(min_length=1, max_length=80), AfterValidator(_no_control_chars)]
Marketplace = Literal["Ozon", "Wildberries", "Яндекс Маркет"]


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ActorPayload(Payload):
    actor: Annotated[str, Field(max_length=60), AfterValidator(_no_control_chars)] = "Оператор"


class OperationPayload(ActorPayload):
    comment: Annotated[str, Field(max_length=240), AfterValidator(_no_control_chars)] = ""


class ReceiptIn(OperationPayload):
    """Приход: существующий product_id либо sku (+ name для нового артикула)."""

    warehouse_id: Id
    qty: Qty
    product_id: Id | None = None
    sku: Annotated[str, Field(min_length=1, max_length=40), AfterValidator(_no_control_chars)] | None = None
    name: Annotated[str, Field(max_length=120), AfterValidator(_no_control_chars)] | None = None

    @model_validator(mode="after")
    def _one_product_reference(self) -> "ReceiptIn":
        if (self.product_id is None) == (self.sku is None):
            raise ValueError("Выберите существующий товар или укажите артикул нового.")
        return self


class TransferIn(OperationPayload):
    product_id: Id
    from_warehouse_id: Id
    to_warehouse_id: Id
    qty: Qty


class FbsIn(OperationPayload):
    product_id: Id
    warehouse_id: Id
    qty: Qty
    marketplace: Marketplace = "Ozon"


class FboIn(FbsIn):
    pass


class WarehouseIn(Payload):
    name: Name

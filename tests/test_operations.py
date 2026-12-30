"""Жизненный цикл товара: приход, перемещение, FBS, FBO."""

from __future__ import annotations

import pytest

from tests.helpers import Api, doc_id


# ---------- приход ----------


def test_receipt_increases_available_and_physical(api: Api) -> None:
    resp = api.receipt("SKU-102", "Юг", 7)
    assert resp.status_code == 201
    assert api.stock("SKU-102", "Юг") == (7, 7, 0)
    assert api.stock("SKU-102", "Север") == (5, 5, 0)


def test_receipt_by_product_id(api: Api) -> None:
    product_id = api.product("SKU-103")["id"]
    assert api.post("/api/receipts", product_id=product_id, warehouse_id=api.wh("Север"), qty=2).status_code == 201
    assert api.stock("SKU-103", "Север") == (2, 2, 0)


def test_receipt_creates_new_sku_inline(api: Api) -> None:
    resp = api.receipt("SKU-200", "Север", 3, name="Крючок")
    assert resp.status_code == 201
    product = api.product("SKU-200")
    assert (product["name"], product["physical_qty"]) == ("Крючок", 3)
    assert api.stock("SKU-200", "Юг") == (0, 0, 0)


def test_inline_sku_is_matched_case_insensitively(api: Api) -> None:
    assert api.receipt("Арт-1", "Север", 1, name="Полка").status_code == 201
    assert api.receipt("  АРТ-1 ", "Юг", 2, name="полка").status_code == 201
    assert len(api.overview()["products"]) == 4
    assert api.product("Арт-1")["physical_qty"] == 3


def test_inline_sku_with_other_name_is_rejected(api: Api) -> None:
    resp = api.receipt("sku-101", "Север", 1, name="Совсем другой товар")
    assert resp.status_code == 409
    assert "Органайзер" in resp.json()["detail"]
    assert api.product("SKU-101")["physical_qty"] == 16


def test_new_sku_requires_name(api: Api) -> None:
    assert api.receipt("SKU-NEW", "Север", 1).status_code == 422
    assert len(api.overview()["products"]) == 3


@pytest.mark.parametrize("qty", [0, -1, 1.5, "5", True, None, 1_000_001])
def test_invalid_quantity_is_rejected(api: Api, qty) -> None:
    resp = api.receipt("SKU-101", "Север", qty)
    assert resp.status_code == 422
    assert "Количество" in resp.json()["detail"]


def test_control_characters_are_rejected(api: Api) -> None:
    assert api.receipt("SKU\x00", "Север", 1, name="x").status_code == 422


# ---------- перемещение ----------


def test_transfer_ship_and_receive(api: Api) -> None:
    doc = doc_id(api.transfer("SKU-101", "Север", "Юг", 4))
    assert api.stock("SKU-101", "Север") == (6, 6, 0)
    assert api.stock("SKU-101", "Юг") == (6, 6, 0)  # товар ещё едет
    assert api.transit("SKU-101") == (4, 0, 0)

    assert api.post(f"/api/transfers/{doc}/receive").status_code == 200
    assert api.stock("SKU-101", "Юг") == (10, 10, 0)
    assert api.transit("SKU-101") == (0, 0, 0)


def test_transfer_to_same_warehouse_is_rejected(api: Api) -> None:
    assert api.transfer("SKU-101", "Север", "Север", 1).status_code == 422


# ---------- FBS ----------


def test_fbs_reserve_keeps_physical_quantity(api: Api) -> None:
    assert api.reserve("SKU-101", "Север", 3).status_code == 201
    assert api.stock("SKU-101", "Север") == (10, 7, 3)


def test_fbs_cancel_returns_reserve_to_available(api: Api) -> None:
    doc = doc_id(api.reserve("SKU-101", "Север", 3))
    assert api.post(f"/api/fbs/{doc}/cancel").status_code == 200
    assert api.stock("SKU-101", "Север") == (10, 10, 0)
    assert api.transit("SKU-101") == (0, 0, 0)


def test_fbs_ship_moves_reserve_to_customer(api: Api) -> None:
    doc = doc_id(api.reserve("SKU-101", "Север", 3))
    assert api.post(f"/api/fbs/{doc}/ship").status_code == 200
    assert api.stock("SKU-101", "Север") == (7, 7, 0)
    assert api.transit("SKU-101") == (0, 0, 3)


def test_reserved_goods_cannot_be_taken_by_other_operations(api: Api) -> None:
    assert api.reserve("SKU-102", "Север", 4).status_code == 201
    for resp in (
        api.reserve("SKU-102", "Север", 2),
        api.fbo("SKU-102", "Север", 2),
        api.transfer("SKU-102", "Север", "Юг", 2),
    ):
        assert resp.status_code == 409
        assert resp.json()["shortage"]["available_here"] == 1
    assert api.stock("SKU-102", "Север") == (5, 1, 4)


@pytest.mark.parametrize("first, second", [("ship", "cancel"), ("cancel", "ship"), ("ship", "ship")])
def test_finished_fbs_order_cannot_change_again(api: Api, first: str, second: str) -> None:
    doc = doc_id(api.reserve("SKU-101", "Север", 3))
    assert api.post(f"/api/fbs/{doc}/{first}").status_code == 200
    before = api.overview()
    assert api.post(f"/api/fbs/{doc}/{second}").status_code == 409
    assert api.overview() == before


# ---------- FBO ----------


def test_fbo_ship_and_receive(api: Api) -> None:
    doc = doc_id(api.fbo("SKU-103", "Юг", 3, marketplace="Wildberries"))
    assert api.stock("SKU-103", "Юг") == (1, 1, 0)
    assert api.transit("SKU-103") == (0, 3, 0)

    assert api.post(f"/api/fbo/{doc}/receive").status_code == 200
    assert api.transit("SKU-103") == (0, 0, 0)
    assert api.product("SKU-103")["physical_qty"] == 1
    assert api.operations(type="fbo_receive")[0]["status_label"] == "Принято на МП"


def test_document_of_another_kind_is_not_found(api: Api) -> None:
    doc = doc_id(api.fbo("SKU-103", "Юг", 1))
    assert api.post(f"/api/transfers/{doc}/receive").status_code == 404
    assert api.post(f"/api/fbs/{doc}/ship").status_code == 404


# ---------- журнал ----------


def test_history_shows_who_what_where_and_filters(api: Api) -> None:
    doc = doc_id(api.transfer("SKU-101", "Север", "Юг", 4, actor="Анна", comment="Паллета 7"))
    api.reserve("SKU-102", "Север", 1)
    op = api.operations(type="transfer_ship")[0]
    assert (op["sku"], op["qty"], op["from_label"], op["to_label"]) == ("SKU-101", 4, "Север", "Юг")
    assert (op["actor"], op["comment"], op["status_label"]) == ("Анна", "Паллета 7", "В пути между ФФ")

    api.post(f"/api/transfers/{doc}/receive", actor="Борис")
    assert api.operations(type="transfer_receive")[0]["actor"] == "Борис"
    product_id = api.product("SKU-102")["id"]
    assert {o["sku"] for o in api.operations(product_id=product_id)} == {"SKU-102"}
    assert [o["type"] for o in api.operations(product_id=product_id, type="fbs_reserve")] == ["fbs_reserve"]
    assert api.client.get("/api/operations", params={"type": "unknown"}).status_code == 422


def test_history_pagination(api: Api) -> None:
    first = api.client.get("/api/operations", params={"limit": 3}).json()
    second = api.client.get("/api/operations", params={"limit": 3, "before_id": first["next_before_id"]}).json()
    assert [len(first["items"]), len(second["items"]), second["next_before_id"]] == [3, 1, None]
    assert len({o["id"] for o in first["items"] + second["items"]}) == 4

"""Три критичных сценария ТЗ: нехватка на ФФ, удаление ФФ с остатком, повторное подтверждение."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.database import SessionLocal, engine
from local_postgres import connect
from tests.helpers import RESET_HEADERS, Api, doc_id

# ---------- 1. Удаление ФФ с остатком ----------


def test_deleted_warehouse_keeps_stock_and_history(api: Api) -> None:
    api.reserve("SKU-101", "Юг", 2)
    totals, history = api.overview()["totals"], api.operations()
    resp = api.delete_warehouse("Юг")
    assert resp.status_code == 200
    assert (resp.json()["is_deleted"], resp.json()["physical_qty_left"]) == (True, 10)
    assert resp.json()["deleted_at"] is not None

    assert api.overview()["totals"] == totals
    assert api.stock("SKU-101", "Юг") == (6, 4, 2)
    row = next(r for r in api.product("SKU-101")["stock"] if r["warehouse_name"] == "Юг")
    assert row["is_deleted"] is True
    after = api.operations()
    assert [o["id"] for o in after] == [o["id"] for o in history]
    assert any(o["to_label"] == "Юг (удалён)" for o in after)


def test_deleted_warehouse_rejects_new_operations(api: Api) -> None:
    api.delete_warehouse("Юг")
    for resp in (
        api.receipt("SKU-101", "Юг", 1),
        api.reserve("SKU-101", "Юг", 1),
        api.fbo("SKU-101", "Юг", 1),
        api.transfer("SKU-101", "Север", "Юг", 1),
    ):
        assert resp.status_code == 409
        assert resp.json()["code"] == "warehouse_deleted"
    assert api.stock("SKU-101", "Юг") == (6, 6, 0)


def test_stock_can_be_moved_out_of_deleted_warehouse(api: Api) -> None:
    api.delete_warehouse("Юг")
    doc = doc_id(api.transfer("SKU-101", "Юг", "Север", 6))
    assert api.post(f"/api/transfers/{doc}/receive").status_code == 200
    product = api.product("SKU-101")
    assert product["physical_qty"] == 16
    assert [r["warehouse_name"] for r in product["stock"]] == ["Север"]  # пустой удалённый склад скрыт


def test_started_fbs_order_can_be_finished_on_deleted_warehouse(api: Api) -> None:
    ship, cancel = doc_id(api.reserve("SKU-101", "Юг", 2)), doc_id(api.reserve("SKU-101", "Юг", 1))
    api.delete_warehouse("Юг")
    assert api.post(f"/api/fbs/{ship}/ship").status_code == 200
    assert api.post(f"/api/fbs/{cancel}/cancel").status_code == 200
    assert api.stock("SKU-101", "Юг") == (4, 4, 0)


def test_transfer_on_the_way_is_not_lost_when_target_is_deleted(api: Api) -> None:
    doc = doc_id(api.transfer("SKU-102", "Север", "Юг", 2))
    api.delete_warehouse("Юг")
    assert api.transit("SKU-102") == (2, 0, 0)
    assert api.post(f"/api/transfers/{doc}/receive").status_code == 200
    assert api.stock("SKU-102", "Юг") == (2, 2, 0)


def test_warehouse_create_rename_delete(api: Api) -> None:
    created = api.post("/api/warehouses", name="  Запад ")
    assert (created.status_code, created.json()["name"]) == (201, "Запад")
    url = f"/api/warehouses/{created.json()['id']}"
    assert api.client.patch(url, json={"name": "Восток"}).json()["name"] == "Восток"
    assert api.client.patch(url, json={"name": "СЕВЕР"}).status_code == 409
    assert api.post("/api/warehouses", name="юг").status_code == 409
    assert api.post("/api/warehouses", name="   ").status_code == 422
    first = api.client.delete(url).json()
    assert api.client.delete(url).json() == first  # повторное удаление безвредно
    assert api.client.patch(url, json={"name": "Центр"}).status_code == 409
    assert api.client.delete("/api/warehouses/9999").status_code == 404


def test_name_of_deleted_warehouse_can_be_reused(api: Api) -> None:
    api.delete_warehouse("Юг")
    assert api.post("/api/warehouses", name="Юг").status_code == 201
    rows = [r for r in api.product("SKU-101")["stock"] if r["warehouse_name"] == "Юг"]
    assert sorted((r["is_deleted"], r["physical_qty"]) for r in rows) == [(False, 0), (True, 6)]


# ---------- 2. Нехватка на выбранном ФФ при достаточном общем остатке ----------


@pytest.mark.parametrize("action", ["reserve", "fbo"])
def test_shortage_explains_where_goods_are(api: Api, action: str) -> None:
    before, history = api.overview(), api.operations()
    resp = getattr(api, action)("SKU-101", "Север", 12)  # на Севере 10, всего 16
    assert resp.status_code == 409
    body = resp.json()
    assert body["code"] == "insufficient_stock"
    shortage = body["shortage"]
    assert (shortage["requested_qty"], shortage["available_here"]) == (12, 10)
    assert (shortage["available_elsewhere"], shortage["missing_qty"]) == (6, 2)
    assert [(x["from_warehouse_name"], x["to_warehouse_name"], x["move_qty"]) for x in shortage["suggestions"]] == [
        ("Юг", "Север", 2)
    ]
    for fragment in ("«Север»", "доступно 10 шт.", "суммарно доступно 6 шт.", "2 шт. с ФФ «Юг»"):
        assert fragment in body["detail"]
    assert api.overview() == before  # транзакция откатилась целиком
    assert api.operations() == history


def test_shortage_can_be_solved_by_following_the_hint(api: Api) -> None:
    hint = api.reserve("SKU-101", "Север", 12).json()["shortage"]["suggestions"][0]
    doc = doc_id(api.transfer("SKU-101", hint["from_warehouse_name"], hint["to_warehouse_name"], hint["move_qty"]))
    api.post(f"/api/transfers/{doc}/receive")
    assert api.reserve("SKU-101", "Север", 12).status_code == 201
    assert api.stock("SKU-101", "Север") == (12, 0, 12)


def test_shortage_hint_combines_several_warehouses(api: Api) -> None:
    api.post("/api/warehouses", name="Запад")
    api.receipt("SKU-101", "Запад", 3)
    shortage = api.reserve("SKU-101", "Север", 18).json()["shortage"]
    assert shortage["available_elsewhere"] == 9
    assert [(x["from_warehouse_name"], x["move_qty"]) for x in shortage["suggestions"]] == [("Юг", 6), ("Запад", 2)]


def test_shortage_when_total_is_not_enough(api: Api) -> None:
    body = api.reserve("SKU-101", "Север", 20).json()
    assert body["shortage"]["suggestions"][0]["move_qty"] == 6
    assert "не хватит 4 шт." in body["detail"]


def test_transfer_shortage_does_not_suggest_taking_from_destination(api: Api) -> None:
    resp = api.transfer("SKU-101", "Север", "Юг", 12)
    assert resp.status_code == 409
    assert resp.json()["shortage"]["suggestions"] == []
    assert resp.json()["shortage"]["available_elsewhere"] == 6
    assert "На складе-получателе «Юг» уже есть 6 шт." in resp.json()["detail"]


def test_shortage_counts_deleted_warehouse_separately(api: Api) -> None:
    api.delete_warehouse("Юг")
    shortage = api.reserve("SKU-101", "Север", 12).json()["shortage"]
    assert shortage["available_elsewhere"] == 0  # только активные ФФ
    assert shortage["suggestions"][0]["from_warehouse_name"] == "Юг (удалён)"  # но вывезти оттуда можно


# ---------- 3. Повторное подтверждение ----------


def test_every_operation_is_idempotent(api: Api) -> None:
    """Каждый POST отправляется дважды с одним ключом: второй ответ тот же, остатки не меняются."""

    def twice(send) -> int | None:
        first = send()
        assert first.status_code in (200, 201), first.text
        snapshot = api.overview()
        second = send()
        assert (second.status_code, second.json()) == (first.status_code, first.json())
        assert second.headers["Idempotency-Replayed"] == "true"
        assert "Idempotency-Replayed" not in first.headers
        assert api.overview() == snapshot
        return first.json().get("document", {}).get("id")

    twice(lambda: api.receipt("SKU-101", "Север", 5, "key-receipt"))
    transfer = twice(lambda: api.transfer("SKU-101", "Север", "Юг", 2, "key-transfer"))
    twice(lambda: api.post(f"/api/transfers/{transfer}/receive", "key-transfer-receive"))
    order = twice(lambda: api.reserve("SKU-101", "Север", 2, "key-reserve-1"))
    twice(lambda: api.post(f"/api/fbs/{order}/ship", "key-fbs-ship"))
    order = twice(lambda: api.reserve("SKU-101", "Север", 1, "key-reserve-2"))
    twice(lambda: api.post(f"/api/fbs/{order}/cancel", "key-fbs-cancel"))
    supply = twice(lambda: api.fbo("SKU-101", "Север", 3, "key-fbo-ship"))
    twice(lambda: api.post(f"/api/fbo/{supply}/receive", "key-fbo-receive"))
    twice(lambda: api.post("/api/warehouses", "key-warehouse", name="Запад"))

    assert api.stock("SKU-101", "Север") == (8, 8, 0)  # 10 + 5 - 2 - 2 - 3
    assert api.stock("SKU-101", "Юг") == (8, 8, 0)
    assert api.transit("SKU-101") == (0, 0, 2)


def test_same_key_with_other_data_is_rejected(api: Api) -> None:
    assert api.receipt("SKU-101", "Север", 5, "same-key-1").status_code == 201
    assert api.receipt("SKU-101", "Север", 6, "same-key-1").status_code == 422
    assert api.reserve("SKU-101", "Север", 5, "same-key-1").status_code == 422
    assert api.stock("SKU-101", "Север") == (15, 15, 0)


def test_failed_request_does_not_consume_key(api: Api) -> None:
    assert api.reserve("SKU-101", "Север", 12, "retry-key-1").status_code == 409
    assert api.reserve("SKU-101", "Север", 10, "retry-key-1").status_code == 201


def test_different_keys_are_different_operations(api: Api) -> None:
    api.receipt("SKU-101", "Север", 5, "form-key-1")
    api.receipt("SKU-101", "Север", 5, "form-key-2")
    assert api.stock("SKU-101", "Север") == (20, 20, 0)


# ---------- параллельная работа ----------


def _parallel(count: int, send) -> list:
    with ThreadPoolExecutor(count) as pool:
        return list(pool.map(send, range(count)))


def test_simultaneous_double_click_is_executed_once(api: Api) -> None:
    body = {"product_id": api.product("SKU-101")["id"], "warehouse_id": api.wh("Север"), "qty": 2}
    responses = _parallel(8, lambda _: api.post("/api/fbs", "double-click-1", **body))
    assert {r.status_code for r in responses} == {201}
    assert len({r.json()["document"]["id"] for r in responses}) == 1
    assert api.stock("SKU-101", "Север") == (10, 8, 2)


def test_parallel_reserves_cannot_oversell(api: Api) -> None:
    body = {"product_id": api.product("SKU-101")["id"], "warehouse_id": api.wh("Север"), "qty": 3}
    codes = [r.status_code for r in _parallel(8, lambda i: api.post("/api/fbs", f"buyer-key-{i}", **body))]
    assert sorted(codes) == [201] * 3 + [409] * 5
    assert api.stock("SKU-101", "Север") == (10, 1, 9)


def test_parallel_ship_without_keys_is_executed_once(api: Api) -> None:
    doc = doc_id(api.reserve("SKU-101", "Север", 3))
    codes = [r.status_code for r in _parallel(6, lambda _: api.post(f"/api/fbs/{doc}/ship"))]
    assert sorted(codes) == [200] + [409] * 5
    assert api.transit("SKU-101") == (0, 0, 3)


def test_counter_transfers_do_not_deadlock(api: Api) -> None:
    product, north, south = api.product("SKU-101")["id"], api.wh("Север"), api.wh("Юг")

    def move(i: int):
        a, b = (north, south) if i % 2 else (south, north)
        sent = api.post("/api/transfers", product_id=product, from_warehouse_id=a, to_warehouse_id=b, qty=1)
        return sent.status_code, api.post(f"/api/transfers/{doc_id(sent)}/receive").status_code

    assert set(_parallel(8, move)) == {(201, 200)}
    assert api.product("SKU-101")["physical_qty"] == 16


def test_parallel_receipts_create_one_new_sku(api: Api) -> None:
    body = {"sku": "SKU-RACE", "name": "Гонка", "warehouse_id": api.wh("Север"), "qty": 1}
    assert {r.status_code for r in _parallel(6, lambda _: api.post("/api/receipts", **body))} == {201}
    assert api.product("SKU-RACE")["physical_qty"] == 6


# ---------- сброс и защита ----------


def test_reset_restores_exact_demo_data(api: Api) -> None:
    api.receipt("SKU-999", "Север", 50, name="Лишний")
    api.transfer("SKU-101", "Север", "Юг", 3)
    api.delete_warehouse("Юг")
    api.post("/api/warehouses", name="Запад")
    data = api.reset()

    assert [(w["name"], w["is_deleted"]) for w in data["warehouses"]] == [("Север", False), ("Юг", False)]
    actual = {
        (p["sku"], p["name"]): ({r["warehouse_name"]: r["physical_qty"] for r in p["stock"]}, p["physical_qty"])
        for p in data["products"]
    }
    assert actual == {
        ("SKU-101", "Органайзер"): ({"Север": 10, "Юг": 6}, 16),
        ("SKU-102", "Контейнер"): ({"Север": 5, "Юг": 0}, 5),
        ("SKU-103", "Корзина"): ({"Север": 0, "Юг": 4}, 4),
    }
    assert data["totals"] == {
        "physical_qty": 25,
        "available_qty": 25,
        "reserved_fbs_qty": 0,
        "in_transit_ff_qty": 0,
        "in_transit_fbo_qty": 0,
        "in_transit_fbs_qty": 0,
    }
    assert data["pending_documents"] == []
    assert [o["type"] for o in api.operations()] == ["receipt"] * 4


def test_reset_forgets_idempotency_keys(api: Api) -> None:
    api.receipt("SKU-101", "Север", 5, "before-reset")
    api.reset()
    assert api.receipt("SKU-101", "Север", 5, "before-reset").status_code == 201
    assert api.stock("SKU-101", "Север") == (15, 15, 0)


@pytest.mark.parametrize(
    "headers", [{}, RESET_HEADERS | {"Origin": "https://evil.example"}, RESET_HEADERS | {"Origin": "null"}]
)
def test_reset_is_protected(api: Api, headers: dict[str, str]) -> None:
    api.receipt("SKU-101", "Север", 1)
    assert api.client.post("/api/reset", headers=headers).status_code == 403
    assert api.product("SKU-101")["physical_qty"] == 17


def test_foreign_origin_cannot_change_stock(api: Api) -> None:
    resp = api.client.delete(f"/api/warehouses/{api.wh('Юг')}", headers={"Origin": "https://evil.example"})
    assert resp.status_code == 403
    assert not any(w["is_deleted"] for w in api.overview()["warehouses"])


def test_ledger_is_append_only_and_stock_cannot_be_negative(api: Api) -> None:
    for statement in (
        "UPDATE ledger_entries SET delta = 100",
        "DELETE FROM operations",
        "UPDATE stock SET available_qty = -1",
    ):
        with pytest.raises(DBAPIError), SessionLocal.begin() as session:
            session.execute(text(statement))


def test_connection_pool_survives_lost_connections(api: Api) -> None:
    """pool_pre_ping: сервер разорвал соединения (как при перезапуске БД), следующий запрос проходит."""
    with connect(engine.url) as admin:
        killed = admin.execute(
            "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity"
            " WHERE datname = current_database() AND usename = current_user AND pid <> pg_backend_pid()"
        ).fetchone()[0]
    assert killed >= 1
    assert api.client.get("/api/health").status_code == 200

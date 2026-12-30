from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

RESET_HEADERS = {"X-Requested-With": "CheckStock"}


class Api:
    """Тонкая обёртка: тесты обращаются к товарам и складам по имени, а не по id."""

    def __init__(self, client: TestClient) -> None:
        self.client = client

    def reset(self) -> dict[str, Any]:
        resp = self.client.post("/api/reset", headers=RESET_HEADERS)
        assert resp.status_code == 200, resp.text
        return resp.json()

    def overview(self) -> dict[str, Any]:
        return self.client.get("/api/overview").json()

    def product(self, sku: str) -> dict[str, Any]:
        return next(p for p in self.overview()["products"] if p["sku"] == sku)

    def wh(self, name: str) -> int:
        return next(w["id"] for w in self.overview()["warehouses"] if w["name"] == name)

    def stock(self, sku: str, warehouse: str) -> tuple[int, int, int]:
        """(физически, доступно, резерв FBS)"""
        row = next(r for r in self.product(sku)["stock"] if r["warehouse_name"] == warehouse)
        return row["physical_qty"], row["available_qty"], row["reserved_fbs_qty"]

    def transit(self, sku: str) -> tuple[int, int, int]:
        """(между ФФ, FBO, FBS)"""
        p = self.product(sku)
        return p["in_transit_ff_qty"], p["in_transit_fbo_qty"], p["in_transit_fbs_qty"]

    def post(self, path: str, key: str | None = None, **body: Any):
        return self.client.post(path, json=body, headers={"Idempotency-Key": key} if key else {})

    def receipt(self, sku: str, warehouse: str, qty: Any, key: str | None = None, **extra: Any):
        return self.post("/api/receipts", key, sku=sku, warehouse_id=self.wh(warehouse), qty=qty, **extra)

    def reserve(self, sku: str, warehouse: str, qty: int, key: str | None = None, **extra: Any):
        return self.post(
            "/api/fbs", key, product_id=self.product(sku)["id"], warehouse_id=self.wh(warehouse), qty=qty, **extra
        )

    def fbo(self, sku: str, warehouse: str, qty: int, key: str | None = None, **extra: Any):
        return self.post(
            "/api/fbo", key, product_id=self.product(sku)["id"], warehouse_id=self.wh(warehouse), qty=qty, **extra
        )

    def transfer(self, sku: str, source: str, target: str, qty: int, key: str | None = None, **extra: Any):
        return self.post(
            "/api/transfers",
            key,
            product_id=self.product(sku)["id"],
            from_warehouse_id=self.wh(source),
            to_warehouse_id=self.wh(target),
            qty=qty,
            **extra,
        )

    def delete_warehouse(self, name: str):
        return self.client.delete(f"/api/warehouses/{self.wh(name)}")

    def operations(self, **params: Any) -> list[dict[str, Any]]:
        return self.client.get("/api/operations", params=params).json()["items"]


def doc_id(resp) -> int:
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["document"]["id"]

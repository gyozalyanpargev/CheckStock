"""Структура интерфейса: ровно две вкладки, каждый блок на своём месте."""

from __future__ import annotations

import re

from app.config import STATIC_DIR

HTML = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
JS = (STATIC_DIR / "app.js").read_text(encoding="utf-8")


def test_exactly_two_tabs_with_expected_blocks() -> None:
    tabs = re.findall(r'data-tab="([^"]+)"[^>]*>([^<]+)</button>', HTML)
    assert tabs == [("stock", "Остатки и движение"), ("history", "Склады и история")]
    assert re.findall(r'id="panel-([^"]+)" role="tabpanel"', HTML) == ["stock", "history"]

    header, rest = HTML.split('id="panel-stock"')
    stock, history = rest.split("</main>")[0].split('id="panel-history"')
    expected = {
        header: ["actor", "btn-reset", "btn-theme"],
        stock: ["totals", "stock-body", "action-form", "pending"],
        history: ["warehouse-form", "warehouses-body", "ledger-status", "filter-product", "filter-type", "history-body"],
    }
    for block, ids in expected.items():
        for element_id in ids:
            assert HTML.count(f'id="{element_id}"') == 1
            assert f'id="{element_id}"' in block
    assert history.index("warehouses-body") < history.index("history-body")  # склады сверху, история под ними


def test_every_element_used_by_script_exists() -> None:
    static_ids = set(re.findall(r'\bid="([^"]+)"', HTML))
    used = set(re.findall(r'\$\("([^"]+)"\)', JS))
    created_by_script = {i for i in used if i.startswith(("field-", "form-"))}
    assert used - created_by_script <= static_ids


def test_no_html_injection_sinks() -> None:
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert sink not in JS

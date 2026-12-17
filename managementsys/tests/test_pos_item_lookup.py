"""GET /api/pos/items/ — the till asks "can I sell this from my warehouse?" first.

The answer must be the sale guard's own (``free_quantity``): a till told
"sellable" must not then be refused at invoice create, and an item the guard
would refuse must be reported as not sellable before the goods leave.
"""
from decimal import Decimal

import pytest

from managementsys.services.stock_reconciliation import free_quantity

from .factories import InventoryBatchFactory, InventoryItemFactory, WarehouseFactory
from .test_journal_preview import _create_invoice

pytestmark = pytest.mark.django_db
URL = "/api/pos/items/"


def _one(resp, code):
    assert resp.status_code == 200, resp.data
    return next(r for r in resp.data["items"] if r["code"] == code)


def test_physical_item_reports_free_quantity_of_that_warehouse(auth_api, stock):
    row = _one(auth_api.get(URL, {"code": stock["item"].code, "warehouse_id": stock["warehouse"].id}),
               stock["item"].code)
    assert row["available_quantity"] == 100
    assert row["sellable"] is True
    assert row["id"] == stock["item"].id


def test_unposted_sale_is_taken_off(auth_api, stock, gl_accounts):
    _create_invoice(auth_api, stock, gl_accounts, quantity=7, grand_total=70000)
    row = _one(auth_api.get(URL, {"code": stock["item"].code, "warehouse_id": stock["warehouse"].id}),
               stock["item"].code)
    assert row["available_quantity"] == 93
    assert Decimal(str(row["available_quantity"])) == free_quantity(stock["item"].id, stock["warehouse"].id)


def test_stock_in_another_warehouse_does_not_count(auth_api, stock):
    other = WarehouseFactory()
    row = _one(auth_api.get(URL, {"code": stock["item"].code, "warehouse_id": other.id}), stock["item"].code)
    assert row["available_quantity"] == 0
    assert row["sellable"] is False


def test_no_stock_anywhere_is_not_sellable(auth_api, stock):
    empty = InventoryItemFactory(code="KOSONG")
    row = _one(auth_api.get(URL, {"code": "KOSONG", "warehouse_id": stock["warehouse"].id}), "KOSONG")
    assert row["available_quantity"] == 0 and row["sellable"] is False


def test_service_is_always_sellable_and_has_no_quantity(auth_api, stock):
    InventoryItemFactory(code="JASA-1", is_service=True)
    row = _one(auth_api.get(URL, {"code": "JASA-1", "warehouse_id": stock["warehouse"].id}), "JASA-1")
    assert row["available_quantity"] is None and row["sellable"] is True


def test_physical_without_warehouse_is_not_sellable(auth_api, stock):
    row = _one(auth_api.get(URL, {"code": stock["item"].code}), stock["item"].code)
    assert row["sellable"] is False and row["available_quantity"] is None


def test_sellable_agrees_with_the_sale_guard(auth_api, stock, gl_accounts):
    """Take the item down to exactly 0 free: lookup says not sellable, and the
    create endpoint refuses one more — the two answers cannot disagree."""
    _create_invoice(auth_api, stock, gl_accounts, quantity=100, grand_total=1000000)
    row = _one(auth_api.get(URL, {"code": stock["item"].code, "warehouse_id": stock["warehouse"].id}),
               stock["item"].code)
    assert row["sellable"] is False
    resp = auth_api.post("/api/invoices/create/", {
        "warehouse_id": stock["warehouse"].id,
        "payment_method_id": gl_accounts["cash_method"].id,
        "discount": 0, "tax": 0, "additional_charges": 0, "grand_total": 10000,
        "items": [{"item_id": stock["item"].id, "price": 10000, "quantity": 1}],
    }, format="json")
    assert resp.status_code == 400 and "stock" in resp.json()


def test_search_puts_exact_code_first_and_hides_inactive(auth_api, stock):
    InventoryItemFactory(code="KIL M2", name="KIL M2")
    InventoryItemFactory(code="KIL M", name="ZZZ last by name")
    InventoryItemFactory(code="KIL MX", name="KIL MX", is_active=False)
    resp = auth_api.get(URL, {"search": "KIL M", "warehouse_id": stock["warehouse"].id})
    codes = [r["code"] for r in resp.data["items"]]
    assert codes[0] == "KIL M"
    assert "KIL MX" not in codes


def test_code_lookup_puts_the_exact_case_first(auth_api, stock):
    """BOTOX (Rp 1.500.000) and Botox (Rp 750.000) are different items. The till
    takes the first row whose code matches ignoring case, so the row whose code
    matches exactly must come first — even when the other sorts first by name.
    Before this, billing BOTOX moved Botox's Rp 750.000 onto the till."""
    InventoryItemFactory(code="BOTOX", name="Z BOTOX", is_service=True, selling_price=Decimal("1500000"))
    InventoryItemFactory(code="Botox", name="A Botox", is_service=True, selling_price=Decimal("750000"))
    for code, price in (("BOTOX", "1500000.00"), ("Botox", "750000.00")):
        rows = auth_api.get(URL, {"code": code, "warehouse_id": stock["warehouse"].id}).data["items"]
        assert {r["code"] for r in rows} == {"BOTOX", "Botox"}
        assert rows[0]["code"] == code and rows[0]["selling_price"] == price


def test_unknown_or_inactive_warehouse_is_refused(auth_api, stock):
    assert auth_api.get(URL, {"code": "X", "warehouse_id": 999999}).status_code == 400
    closed = WarehouseFactory(is_active=False)
    assert auth_api.get(URL, {"code": "X", "warehouse_id": closed.id}).status_code == 400


def test_no_search_lists_the_whole_active_catalogue(auth_api, stock, gl_accounts):
    """The browse picker: every active item, each with the same free quantity
    a per-item lookup (and the sale guard) gives."""
    _create_invoice(auth_api, stock, gl_accounts, quantity=4, grand_total=40000)
    InventoryItemFactory(code="LAIN")
    InventoryItemFactory(code="MATI", is_active=False)
    resp = auth_api.get(URL, {"warehouse_id": stock["warehouse"].id})
    codes = {r["code"]: r for r in resp.data["items"]}
    assert "LAIN" in codes and "MATI" not in codes
    assert codes[stock["item"].code]["available_quantity"] == 96
    assert Decimal("96") == free_quantity(stock["item"].id, stock["warehouse"].id)

"""Stock pages show what is really left, not just what the batches hold.

A sale moves stock only when the journal run posts it, so between the sale and
the run its units are still in the batches. Every stock read the operator sees —
the per-warehouse table, the item list, the low-stock dashboard — must take
those units off, or a sold item looks untouched until the next run (which can
be weeks away). The figure is the sale guard's own ``free_quantity``, so what
the page shows and what a sale may take cannot disagree.
"""
from decimal import Decimal

import pytest
from django.urls import reverse

from managementsys.models import Invoice, InventoryItem
from managementsys.services.stock_reconciliation import free_quantity

from .test_journal_preview import _create_invoice


def _row(rows, stock):
    return next(r for r in rows
                if r["item_id"] == stock["item"].id
                and r["warehouse_id"] == stock["warehouse"].id)


@pytest.mark.django_db
class TestStockLevels:
    def test_unposted_sale_is_taken_off_available(self, auth_api, stock, gl_accounts):
        _create_invoice(auth_api, stock, gl_accounts, quantity=7, grand_total=70000)

        row = _row(auth_api.get(reverse("inventory-stock")).json(), stock)

        assert row["total_quantity"] == 100          # batches untouched until the run
        assert row["pending_sale_quantity"] == 7
        assert row["available_quantity"] == 93
        assert Decimal(str(row["available_quantity"])) == free_quantity(
            stock["item"].id, stock["warehouse"].id)

    def test_voided_and_excluded_sales_are_not_pending(self, auth_api, stock, gl_accounts):
        voided = _create_invoice(auth_api, stock, gl_accounts, quantity=3, grand_total=30000)
        excluded = _create_invoice(auth_api, stock, gl_accounts, quantity=4, grand_total=40000)
        Invoice.objects.filter(pk=voided.pk).update(is_voided=True)
        Invoice.objects.filter(pk=excluded.pk).update(posting_status="excluded")

        row = _row(auth_api.get(reverse("inventory-stock")).json(), stock)

        assert row["pending_sale_quantity"] == 0
        assert row["available_quantity"] == 100

    def test_sale_without_a_warehouse_is_not_pending(self, auth_api, stock, gl_accounts):
        # It will never draw stock (the run cannot pick a warehouse for it), so
        # counting it here would show a deduction that never happens.
        inv = _create_invoice(auth_api, stock, gl_accounts, quantity=5, grand_total=50000)
        Invoice.objects.filter(pk=inv.pk).update(warehouse=None)

        row = _row(auth_api.get(reverse("inventory-stock")).json(), stock)

        assert row["pending_sale_quantity"] == 0


@pytest.mark.django_db
class TestItemList:
    def test_item_carries_pending_and_available(self, auth_api, stock, gl_accounts):
        _create_invoice(auth_api, stock, gl_accounts, quantity=6, grand_total=60000)

        items = auth_api.get(reverse("inventory-items")).json()
        item = next(i for i in items if i["id"] == stock["item"].id)

        assert item["total_stock"] == 100
        assert item["pending_sale_qty"] == 6
        assert item["available_stock"] == 94

    def test_search_scopes_the_same_figures(self, auth_api, stock, gl_accounts):
        _create_invoice(auth_api, stock, gl_accounts, quantity=2, grand_total=20000)

        items = auth_api.get(reverse("inventory-items"),
                             {"search": stock["item"].code}).json()

        assert [i["available_stock"] for i in items if i["id"] == stock["item"].id] == [98]

    def test_single_item_response_has_nothing_committed(self, auth_api, stock):
        res = auth_api.get(reverse("inventory-item-detail", args=[stock["item"].id]))
        assert res.status_code == 200
        assert res.json()["pending_sale_qty"] == 0


@pytest.mark.django_db
class TestDashboard:
    def test_low_stock_is_judged_on_available(self, auth_api, stock, gl_accounts):
        InventoryItem.objects.filter(pk=stock["item"].pk).update(min_stock=50)
        # 100 on hand looks healthy; 60 of it is already sold.
        _create_invoice(auth_api, stock, gl_accounts, quantity=60, grand_total=600000)

        body = auth_api.get(reverse("inventory-dashboard")).json()
        alert = next(a for a in body["alerts"] if a["item_id"] == stock["item"].id)

        assert alert["status"] == "below"
        assert Decimal(alert["quantity"]) == 40
        assert Decimal(alert["pending_sale_quantity"]) == 60

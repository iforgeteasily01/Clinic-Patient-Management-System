"""Real-time sale stock (migration 0130): what the other suites do not pin.

A sale draws its units when it is saved and a return puts them back when it is
saved; the journal run only books the cost stored on each line. The journal,
stock-card and return suites cover create / post / void. This file covers the
edit paths and ``manage.py apply_pending_sale_stock``, which moves the backlog
of sales saved before 0130.
"""
from decimal import Decimal
from io import StringIO

import pytest
from django.core.management import call_command
from django.urls import reverse

from managementsys.models import EXCLUDED, AuditLog, InventoryBatch, Invoice, InvoiceItem, SalesReturn

from .test_invoice_edit import _create_payload, _run_journal
from .test_journal_preview import _as_pre_0130

pytestmark = pytest.mark.django_db


def _sell(auth_api, stock, gl_accounts, qty=2):
    res = auth_api.post(
        reverse("invoice-create"),
        _create_payload(stock, gl_accounts, quantity=qty, price=10000, grand_total=10000 * qty),
        format="json",
    )
    assert res.status_code in (200, 201), res.content
    return Invoice.objects.latest("id")


def _left(stock):
    return InventoryBatch.objects.get(pk=stock["batch"].pk).quantity_remaining


def _balance(account):
    account.refresh_from_db()
    return account.balance


class TestEditsMoveStockAtOnce:
    def test_editing_an_unposted_sale_redraws_and_the_run_books_the_new_cost(
            self, auth_api, stock, gl_accounts):
        inv = _sell(auth_api, stock, gl_accounts, qty=2)
        assert _left(stock) == Decimal("98")

        res = auth_api.put(reverse("invoice-detail", args=[inv.pk]), {
            "grand_total": 50000,
            "items": [{"item_id": stock["item"].id, "quantity": 5, "price": 10000}],
        }, format="json")
        assert res.status_code == 200, res.content

        # Before any journal: the shelf already shows the edit.
        assert _left(stock) == Decimal("95")
        assert InvoiceItem.objects.get(invoice=inv).cogs == Decimal("25000.00")

        _run_journal(auth_api)
        assert _left(stock) == Decimal("95")          # the run moved nothing
        assert _balance(gl_accounts["cogs"]) == Decimal("25000")
        assert _balance(gl_accounts["inventory_asset"]) == Decimal("-25000")

    def test_an_edit_that_leaves_the_lines_alone_moves_no_stock(
            self, auth_api, stock, gl_accounts):
        inv = _sell(auth_api, stock, gl_accounts, qty=2)
        _run_journal(auth_api)
        cogs_before = _balance(gl_accounts["cogs"])

        # Same item, same quantity — only the price discount changes.
        res = auth_api.put(reverse("invoice-detail", args=[inv.pk]), {
            "items": [{"item_id": stock["item"].id, "quantity": 2, "price": 10000,
                       "discount_pct": "15.00"}],
        }, format="json")
        assert res.status_code == 200, res.content

        assert _left(stock) == Decimal("98")
        line = InvoiceItem.objects.get(invoice=inv)
        assert line.cogs == Decimal("10000.00")       # carried onto the re-created line
        assert _balance(gl_accounts["cogs"]) == cogs_before

    def test_voiding_a_journalled_sale_puts_back_what_it_drew(
            self, auth_api, stock, gl_accounts):
        inv = _sell(auth_api, stock, gl_accounts, qty=3)
        _run_journal(auth_api)
        assert _left(stock) == Decimal("97")

        res = auth_api.delete(reverse("invoice-detail", args=[inv.pk]))
        assert res.status_code == 200, res.content
        assert _left(stock) == Decimal("100")
        assert _balance(gl_accounts["cogs"]) == Decimal("0")
        assert _balance(gl_accounts["inventory_asset"]) == Decimal("0")


class TestApplyPendingSaleStock:
    def _run(self, *args):
        out = StringIO()
        call_command("apply_pending_sale_stock", *args, stdout=out)
        return out.getvalue()

    def test_dry_run_changes_nothing(self, auth_api, stock, gl_accounts):
        inv = _as_pre_0130(_sell(auth_api, stock, gl_accounts), stock)

        out = self._run()

        assert "DRY RUN" in out and "Invoices drawn now:          1" in out
        assert _left(stock) == Decimal("100")
        inv.refresh_from_db()
        assert inv.stock_moved_at is None
        assert not AuditLog.objects.filter(metadata__repair="apply_pending_sale_stock").exists()

    def test_apply_draws_the_old_sale_and_the_run_does_not_draw_it_again(
            self, auth_api, stock, gl_accounts):
        inv = _as_pre_0130(_sell(auth_api, stock, gl_accounts), stock)

        self._run("--apply")

        assert _left(stock) == Decimal("98")
        inv.refresh_from_db()
        assert inv.stock_moved_at is not None
        assert InvoiceItem.objects.get(invoice=inv).cogs == Decimal("10000.00")
        log = AuditLog.objects.get(metadata__repair="apply_pending_sale_stock")
        assert log.metadata["invoices"] == 1

        _run_journal(auth_api)
        assert _left(stock) == Decimal("98")
        assert _balance(gl_accounts["cogs"]) == Decimal("10000")

    def test_ipos_and_excluded_invoices_are_never_drawn(self, auth_api, stock, gl_accounts):
        ipos = _as_pre_0130(_sell(auth_api, stock, gl_accounts), stock)
        Invoice.objects.filter(pk=ipos.pk).update(invoice_number="IPOS-0001")
        manual = _as_pre_0130(_sell(auth_api, stock, gl_accounts), stock)
        Invoice.objects.filter(pk=manual.pk).update(posting_status=EXCLUDED)

        out = self._run("--apply")

        assert _left(stock) == Decimal("100")
        assert "1 IPOS-* invoice(s) are still unposted" in out
        assert not Invoice.objects.filter(stock_moved_at__isnull=False).exists()

    def test_an_old_return_is_restocked_after_its_sale_is_drawn(
            self, auth_api, stock, gl_accounts):
        inv = _as_pre_0130(_sell(auth_api, stock, gl_accounts, qty=2), stock)
        line = InvoiceItem.objects.get(invoice=inv)
        res = auth_api.post(reverse("sales-returns"), {
            "invoice": inv.pk, "refund_account": gl_accounts["cash"].id,
            "reason": "customer_change",
            "items": [{"invoice_item_id": line.pk, "quantity": 1, "restock": True}],
        }, format="json")
        assert res.status_code == 201, res.content
        rtn = SalesReturn.objects.get(pk=res.json()["id"])
        # The sale has not drawn, so the return waits too.
        assert rtn.stock_moved_at is None and _left(stock) == Decimal("100")

        out = self._run("--apply")

        assert "Returns restocked now:       1" in out
        assert _left(stock) == Decimal("99")
        rtn.refresh_from_db()
        assert rtn.stock_moved_at is not None

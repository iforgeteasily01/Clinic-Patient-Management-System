"""Completing a stock opname moves the stock at once (migration 0134).

User decision 2026-12-17: stock never waits — not for the journal run and not
for a manager's decision. Each difference is applied when the count is
completed and booked to Koreksi 5000900; the account can be switched to HPP
until the journal posts it, and switching never moves stock.
"""
import datetime
from decimal import Decimal

import pytest
from django.urls import reverse

from managementsys.models import InventoryBatch, StockOpnameItem, StockOpnameSession, StockReconciliation
from managementsys.services.journal_engine import build_stock_reconciliation_legs
from managementsys.services.stock_reconciliation import (
    ReconciliationError, free_quantity, set_treatment,
)

from .factories import ChartOfAccountsFactory, InventoryBatchFactory

pytestmark = pytest.mark.django_db


def _complete(auth_api, stock, physical, *, system=100, date=None):
    row = {"item_id": stock["item"].id, "shelf1_qty": physical, "shelf2_qty": 0,
           "system_qty": system}
    res = auth_api.post("/api/stock-opname/", {
        "date": (date or datetime.date.today()).isoformat(), "conducted_by": "Tes",
        "warehouse_id": stock["warehouse"].id, "items": [row]}, format="json")
    assert res.status_code == 201, res.content
    sid = res.json()["id"]
    res = auth_api.post(reverse("stock-opname-complete", args=[sid]), {"items": [row]},
                        format="json")
    assert res.status_code == 200, res.content
    return res.json(), StockReconciliation.objects.filter(session_id=sid).first()


def _on_hand(stock):
    return sum(b.quantity_remaining for b in InventoryBatch.objects.filter(item=stock["item"]))


class TestCompletionMovesStock:
    def test_a_shortage_is_deducted_when_the_count_is_completed(self, auth_api, stock):
        body, case = _complete(auth_api, stock, physical=93)
        assert _on_hand(stock) == Decimal("93")
        assert case.status == StockReconciliation.STATUS_RESOLVED
        assert case.treatment == StockReconciliation.TREATMENT_CORRECTION
        assert case.posting_status == "unposted"
        assert case.value == Decimal("35000.00")           # 7 × Rp 5.000 FIFO
        assert case.adjustment_date == datetime.date.today()
        assert body["reconciliation_cases"] == 1
        # Nothing is held back as an open shortage any more.
        assert free_quantity(stock["item"].id, stock["warehouse"].id) == Decimal("93")

    def test_a_surplus_becomes_a_batch_at_once(self, auth_api, stock):
        _body, case = _complete(auth_api, stock, physical=104)
        assert _on_hand(stock) == Decimal("104")
        assert case.batch is not None and case.batch.quantity_remaining == Decimal("4")
        assert case.status == StockReconciliation.STATUS_RESOLVED

    def test_a_count_dated_earlier_is_journalled_on_its_own_date(self, auth_api, stock):
        day = datetime.date.today() - datetime.timedelta(days=3)
        _body, case = _complete(auth_api, stock, physical=98, date=day)
        assert case.adjustment_date == day

    def test_no_difference_no_case(self, auth_api, stock):
        _body, case = _complete(auth_api, stock, physical=100)
        assert case is None
        assert _on_hand(stock) == Decimal("100")


class TestTreatmentWaitsForTheJournal:
    def test_switching_to_cogs_changes_the_account_not_the_stock(self, auth_api, stock):
        _body, case = _complete(auth_api, stock, physical=95)
        res = auth_api.post(reverse("stock-reconciliation-resolve"),
                            {"ids": [case.id], "treatment": "cogs"}, format="json")
        assert res.status_code == 200, res.content
        case.refresh_from_db()
        assert case.treatment == "cogs"
        assert _on_hand(stock) == Decimal("95")

    def test_a_posted_case_cannot_be_switched(self, auth_api, stock):
        _body, case = _complete(auth_api, stock, physical=95)
        StockReconciliation.objects.filter(pk=case.pk).update(posting_status="posted")
        with pytest.raises(ReconciliationError):
            set_treatment(case, "cogs", None)
        res = auth_api.post(reverse("stock-reconciliation-resolve"),
                            {"ids": [case.id], "treatment": "cogs"}, format="json")
        assert res.status_code == 400

    def test_the_worklist_lists_what_the_journal_has_not_posted(self, auth_api, stock):
        _body, case = _complete(auth_api, stock, physical=95)
        res = auth_api.get(reverse("stock-reconciliation-list"))
        assert res.status_code == 200
        data = res.json()
        assert [r["id"] for r in data["results"]] == [case.id]
        assert data["results"][0]["can_change"] is True
        assert data["pending_count"] == 1

    def test_the_default_books_correction_against_inventory(self, auth_api, stock, gl_accounts):
        ChartOfAccountsFactory(account_number=5000900, name="Koreksi", account_type="expense")
        _body, case = _complete(auth_api, stock, physical=96)
        legs = build_stock_reconciliation_legs(case)
        sides = {(l.account.account_number, l.entry_type): l.amount for l in legs.legs}
        assert sides == {(5000900, "debit"): Decimal("20000.00"),
                         (1300000, "credit"): Decimal("20000.00")}


class TestLegacyOpenCase:
    def test_an_open_case_from_before_0134_is_applied_by_the_same_call(self, auth_api, stock):
        session = StockOpnameSession.objects.create(
            date=datetime.date.today(), conducted_by="Lama", status="completed",
            warehouse=stock["warehouse"])
        row = StockOpnameItem.objects.create(
            session=session, item=stock["item"], warehouse=stock["warehouse"],
            shelf1_qty=97, system_qty=100)
        case = StockReconciliation.objects.create(
            session=session, opname_item=row, item=stock["item"], warehouse=stock["warehouse"],
            system_qty=100, physical_qty=97, difference=-3)
        assert free_quantity(stock["item"].id, stock["warehouse"].id) == Decimal("97")
        res = auth_api.post(reverse("stock-reconciliation-resolve"),
                            {"ids": [case.id], "treatment": "correction"}, format="json")
        assert res.status_code == 200, res.content
        assert _on_hand(stock) == Decimal("97")


def test_a_shortage_larger_than_the_batches_takes_what_is_there(auth_api, stock):
    # A second, empty batch changes nothing; the book says 120, the shelf 10.
    InventoryBatchFactory(item=stock["item"], warehouse=stock["warehouse"],
                          quantity_initial=Decimal("5"), quantity_remaining=Decimal("0"),
                          value=Decimal("0"))
    _body, case = _complete(auth_api, stock, physical=10, system=120)
    # Wants 110 out, only 100 exist: the batches end empty and the case says so.
    assert _on_hand(stock) == Decimal("0")
    assert "tidak ada di batch" in case.resolution_notes


class TestKartuStokShowsOneDeduction:
    def test_a_ticked_loss_row_is_not_listed_twice(self, auth_api, stock):
        """An old client may still send is_loss=True. Since 0123 the tick moves
        nothing — the case does — so the kartu stok must list the case only."""
        from managementsys.services.stock_card import item_movements
        row = {"item_id": stock["item"].id, "shelf1_qty": 96, "shelf2_qty": 0,
               "system_qty": 100, "is_loss": True}
        res = auth_api.post("/api/stock-opname/", {
            "date": datetime.date.today().isoformat(), "conducted_by": "Tes",
            "warehouse_id": stock["warehouse"].id, "items": [row]}, format="json")
        sid = res.json()["id"]
        res = auth_api.post(reverse("stock-opname-complete", args=[sid]), {"items": [row]},
                            format="json")
        assert res.status_code == 200, res.content
        StockOpnameItem.objects.filter(session_id=sid).update(is_loss=True)
        kinds = [m.kind for m in item_movements(stock["item"])
                 if m.kind in ("opname", "opname_adj")]
        assert kinds == ["opname_adj"]
        assert _on_hand(stock) == Decimal("96")

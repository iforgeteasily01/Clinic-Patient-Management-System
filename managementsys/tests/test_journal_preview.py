"""Phase 4: two-phase journal run (preview → review → commit).

Covers the invariants the whole feature rests on:
  * a preview writes nothing to the ledger, moves no document, and consumes no
    stock — running it twice produces the same numbers
  * committing a reviewed draft posts exactly what was staged, grouped under
    JournalEntry headers
  * a source document edited after review blocks the commit rather than posting
    numbers nobody approved
  * a sale's COGS is the cost it stored when its stock left the batches on save:
    read in the preview, never an estimate; only an invoice saved before
    real-time stock (migration 0130) still has its FIFO cost estimated in the
    preview and drawn at commit
  * a failed day leaves earlier days posted and is resumable
"""
import datetime
from decimal import Decimal

import pytest
from django.db.models import F
from django.urls import reverse
from django.utils import timezone

from managementsys.models import (
    InventoryBatch, Invoice, InvoiceItem, JournalDayLog, JournalEntry, JournalStagingBatch,
    LedgerEntry, StagedJournalEntry,
)
from managementsys.services import journal_preview


def _create_invoice(auth_api, stock, gl_accounts, *, dt=None, quantity=2,
                    price=10000, grand_total=20000):
    payload = {
        "warehouse_id": stock["warehouse"].id,
        "payment_method_id": gl_accounts["cash_method"].id,
        "discount": 0, "tax": 0, "additional_charges": 0,
        "grand_total": grand_total,
        "items": [{"item_id": stock["item"].id, "price": price, "quantity": quantity}],
    }
    if dt is not None:
        payload["datetime"] = dt.isoformat()
    res = auth_api.post(reverse("invoice-create"), payload, format="json")
    assert res.status_code in (200, 201), res.content
    return Invoice.objects.get(pk=res.json()["id"])


def _as_pre_0130(invoice, stock):
    """Make a just-created invoice look like one saved before real-time stock
    (migration 0130): its units back in the batch, no stored cost, not marked
    moved — so the journal run draws it at posting, the old way."""
    drawn = sum((l.quantity - l.stock_shortfall for l in invoice.items.all()
                 if l.item_id == stock["item"].id), Decimal("0"))
    InventoryBatch.objects.filter(pk=stock["batch"].pk).update(
        quantity_remaining=F("quantity_remaining") + drawn)
    invoice.items.update(cogs=0, stock_shortfall=0)
    Invoice.objects.filter(pk=invoice.pk).update(stock_moved_at=None)
    invoice.refresh_from_db()
    return invoice


def _drain(generator):
    """Collect a preview/commit generator's events into a list."""
    return list(generator)


def _terminal(events):
    return events[-1]


def _preview(actor, date_to):
    return _drain(journal_preview.build_preview(actor, date_to))


def _commit(actor, batch):
    from managementsys.views.accounting_page import _build_journal_summary
    return _drain(journal_preview.commit_preview(actor, batch, _build_journal_summary))


@pytest.mark.django_db
class TestPreviewIsSideEffectFree:
    def test_preview_writes_no_ledger_rows_and_moves_no_document(
        self, auth_api, stock, gl_accounts
    ):
        invoice = _create_invoice(auth_api, stock, gl_accounts,
                                  dt=datetime.datetime(2026, 7, 1, 10, 0))
        stock["batch"].refresh_from_db()
        batch_before = stock["batch"].quantity_remaining

        events = _preview(None, datetime.date(2026, 7, 31))
        done = _terminal(events)

        assert done["type"] == "done"
        assert done["entry_count"] == 1
        # Nothing reached the ledger.
        assert LedgerEntry.objects.count() == 0
        assert JournalEntry.objects.count() == 0
        assert JournalDayLog.objects.count() == 0
        invoice.refresh_from_db()
        assert invoice.posting_status == "unposted"
        # …and no stock was consumed.
        stock["batch"].refresh_from_db()
        assert stock["batch"].quantity_remaining == batch_before

    def test_preview_is_repeatable_and_supersedes_the_previous_draft(
        self, auth_api, stock, gl_accounts
    ):
        _create_invoice(auth_api, stock, gl_accounts,
                        dt=datetime.datetime(2026, 7, 1, 10, 0))

        first = _terminal(_preview(None, datetime.date(2026, 7, 31)))
        second = _terminal(_preview(None, datetime.date(2026, 7, 31)))

        assert first["total_debit"] == second["total_debit"]
        assert first["total_credit"] == second["total_credit"]
        assert first["entry_count"] == second["entry_count"]
        # Only one draft is ever open — accounting is a single set of books.
        assert JournalStagingBatch.objects.filter(status="draft").count() == 1
        assert journal_preview.open_draft().id == second["staging_batch_id"]

    def test_staged_entry_is_balanced_and_carries_its_lines(
        self, auth_api, stock, gl_accounts
    ):
        _create_invoice(auth_api, stock, gl_accounts,
                        dt=datetime.datetime(2026, 7, 1, 10, 0))
        _preview(None, datetime.date(2026, 7, 31))

        entry = StagedJournalEntry.objects.get()
        assert entry.is_balanced
        assert entry.total_debit == entry.total_credit
        assert entry.lines.count() >= 2
        assert entry.source_model == "invoice"
        assert entry.source_fingerprint


@pytest.mark.django_db
class TestCommitPostsWhatWasReviewed:
    def test_commit_creates_journal_entries_and_posts_the_documents(
        self, auth_api, stock, gl_accounts
    ):
        invoice = _create_invoice(auth_api, stock, gl_accounts,
                                  dt=datetime.datetime(2026, 7, 1, 10, 0))
        _preview(None, datetime.date(2026, 7, 31))
        draft = journal_preview.open_draft()
        staged_debit = draft.total_debit

        done = _terminal(_commit(None, draft))

        assert done["type"] == "done"
        assert done["status"] == "completed"
        entry = JournalEntry.objects.get()
        assert entry.entry_number.startswith("JE-2026-")
        assert entry.total_debit == entry.total_credit
        assert entry.date == datetime.date(2026, 7, 1)
        # Every ledger line now hangs off a header.
        assert LedgerEntry.objects.filter(journal_entry__isnull=True).count() == 0
        assert entry.lines.count() == LedgerEntry.objects.count()

        invoice.refresh_from_db()
        assert invoice.posting_status == "posted"
        assert JournalDayLog.objects.filter(date=datetime.date(2026, 7, 1),
                                            is_posted=True).exists()

        draft.refresh_from_db()
        assert draft.status == "committed"
        # The reviewed total is what actually landed.
        posted = sum(l.amount for l in LedgerEntry.objects.filter(entry_type="debit"))
        assert posted == staged_debit

    def test_the_sale_moves_stock_and_the_journal_moves_none(
        self, auth_api, stock, gl_accounts
    ):
        before = stock["batch"].quantity_remaining
        invoice = _create_invoice(auth_api, stock, gl_accounts,
                                  dt=datetime.datetime(2026, 7, 1, 10, 0), quantity=2)
        stock["batch"].refresh_from_db()
        assert stock["batch"].quantity_remaining == before - 2   # on save
        assert invoice.stock_moved_at is not None

        _preview(None, datetime.date(2026, 7, 31))
        _commit(None, journal_preview.open_draft())
        stock["batch"].refresh_from_db()
        assert stock["batch"].quantity_remaining == before - 2   # not again

    def test_the_stored_cost_is_what_the_journal_books(self, auth_api, stock, gl_accounts):
        invoice = _create_invoice(auth_api, stock, gl_accounts,
                                  dt=datetime.datetime(2026, 7, 1, 10, 0), quantity=2)
        stored = invoice.items.get().cogs
        assert stored == Decimal("2") * stock["batch"].value / stock["batch"].quantity_initial
        # Revaluing the batch afterwards changes nothing: the cost was fixed
        # when the units left it.
        InventoryBatch.objects.filter(pk=stock["batch"].pk).update(value=Decimal("1"))

        _preview(None, datetime.date(2026, 7, 31))
        entry = StagedJournalEntry.objects.get()
        assert not entry.has_estimate
        done = _terminal(_commit(None, journal_preview.open_draft()))
        assert done["variances"] == []
        posted = LedgerEntry.objects.get(entry_type="debit", description__contains="COGS")
        assert posted.amount == stored

    def test_an_old_sale_is_drawn_at_commit_and_stamped(self, auth_api, stock, gl_accounts):
        invoice = _as_pre_0130(_create_invoice(
            auth_api, stock, gl_accounts,
            dt=datetime.datetime(2026, 7, 1, 10, 0), quantity=2), stock)
        stock["batch"].refresh_from_db()
        before = stock["batch"].quantity_remaining

        _preview(None, datetime.date(2026, 7, 31))
        stock["batch"].refresh_from_db()
        assert stock["batch"].quantity_remaining == before   # preview: untouched

        _commit(None, journal_preview.open_draft())
        stock["batch"].refresh_from_db()
        assert stock["batch"].quantity_remaining == before - 2   # commit: consumed
        # …and from now on it behaves like a new sale: cost stored, stock moved.
        invoice.refresh_from_db()
        assert invoice.stock_moved_at is not None
        posted = LedgerEntry.objects.get(entry_type="debit", description__contains="COGS")
        assert invoice.items.get().cogs == posted.amount

    def test_an_old_sales_cogs_is_flagged_as_an_estimate_in_the_preview(
        self, auth_api, stock, gl_accounts
    ):
        _as_pre_0130(_create_invoice(auth_api, stock, gl_accounts,
                                     dt=datetime.datetime(2026, 7, 1, 10, 0)), stock)
        _preview(None, datetime.date(2026, 7, 31))

        entry = StagedJournalEntry.objects.get()
        assert entry.has_estimate
        assert entry.lines.filter(is_estimated=True).exists()
        # Revenue/cash legs are deterministic and must NOT be flagged.
        assert entry.lines.filter(is_estimated=False).exists()

    def test_empty_range_still_records_a_batch(self, auth_api, gl_accounts):
        _preview(None, datetime.date(2026, 7, 31))
        done = _terminal(_commit(None, journal_preview.open_draft()))
        assert done["type"] == "done"
        assert done["documents_posted"] == 0


@pytest.mark.django_db
class TestSubCentFifoCostIsNotAVariance:
    """A unit cost that does not divide to the cent must not raise a variance.

    Rp 100.000 for 3 units is 33333.333… a unit. The preview stores 2 decimals;
    an unrounded figure at commit used to compare unequal and was reported as
    "berbeda dari pratinjau" with two identical amounts on screen.
    """

    def _odd_unit_cost(self, stock):
        InventoryBatch.objects.filter(pk=stock["batch"].pk).update(
            quantity_initial=Decimal("3"), quantity_remaining=Decimal("3"),
            value=Decimal("100000"))

    def test_commit_reports_no_variance_and_posts_the_cost_to_the_cent(
        self, auth_api, stock, gl_accounts
    ):
        self._odd_unit_cost(stock)
        # A pre-0130 sale: its cost is still computed at commit.
        _as_pre_0130(_create_invoice(auth_api, stock, gl_accounts,
                                     dt=datetime.datetime(2026, 7, 1, 10, 0), quantity=1,
                                     price=50000, grand_total=50000), stock)
        _preview(None, datetime.date(2026, 7, 31))
        staged_cogs = StagedJournalEntry.objects.get().lines.get(
            is_estimated=True, entry_type="debit").amount
        assert staged_cogs == Decimal("33333.33")

        done = _terminal(_commit(None, journal_preview.open_draft()))

        assert done["type"] == "done"
        assert done["variances"] == []
        entry = JournalEntry.objects.get()
        assert entry.total_debit == entry.total_credit
        posted_cogs = LedgerEntry.objects.get(
            entry_type="debit", description__contains="COGS").amount
        assert posted_cogs == staged_cogs

    def test_a_real_cost_change_between_preview_and_commit_is_still_reported(
        self, auth_api, stock, gl_accounts
    ):
        self._odd_unit_cost(stock)
        # A pre-0130 sale: a new one fixed its cost on save and cannot vary.
        _as_pre_0130(_create_invoice(auth_api, stock, gl_accounts,
                                     dt=datetime.datetime(2026, 7, 1, 10, 0), quantity=1,
                                     price=50000, grand_total=50000), stock)
        _preview(None, datetime.date(2026, 7, 31))
        # The batch is revalued after review (a purchase edit, say). The invoice
        # itself is unchanged, so the commit goes ahead — and must say so.
        InventoryBatch.objects.filter(pk=stock["batch"].pk).update(value=Decimal("120000"))

        done = _terminal(_commit(None, journal_preview.open_draft()))

        assert done["type"] == "done"
        assert len(done["variances"]) == 1
        note = done["variances"][0]
        assert Decimal(note["posted_debit"]) - Decimal(note["preview_debit"]) == Decimal("6666.67")


@pytest.mark.django_db
class TestPreviewSimulatesFifoAcrossDocuments:
    def test_second_invoice_does_not_see_stock_the_first_already_claimed(
        self, auth_api, stock, gl_accounts
    ):
        """Two invoices drawing on one batch must not both book full COGS.

        Without the shared FifoSimulation each dry run would re-read the
        untouched batch row and the preview would overstate COGS — the exact
        bug the simulation exists to prevent.
        """
        on_hand = int(stock["batch"].quantity_remaining)
        _create_invoice(auth_api, stock, gl_accounts,
                        dt=datetime.datetime(2026, 7, 1, 10, 0), quantity=on_hand)
        # The sale guard would refuse the second sale outright. A temporary batch
        # lets it through; removing it again leaves two invoices competing for
        # one batch — the state the simulation exists for (legacy invoices, or
        # stock that left by another door after the sale).
        extra = InventoryBatch.objects.create(
            item=stock["item"], warehouse=stock["warehouse"],
            input_date=datetime.date(2026, 7, 1), quantity_initial=on_hand,
            quantity_remaining=on_hand, value=0)
        _create_invoice(auth_api, stock, gl_accounts,
                        dt=datetime.datetime(2026, 7, 2, 10, 0), quantity=on_hand)
        extra.delete()
        # Both as pre-0130 sales the journal has yet to draw — the only kind
        # whose preview still simulates FIFO.
        Invoice.objects.update(stock_moved_at=None)
        InvoiceItem.objects.update(cogs=0, stock_shortfall=0)
        InventoryBatch.objects.filter(pk=stock["batch"].pk).update(quantity_remaining=on_hand)

        _preview(None, datetime.date(2026, 7, 31))

        first, second = StagedJournalEntry.objects.order_by("date")
        first_cogs = sum(l.amount for l in first.lines.filter(is_estimated=True,
                                                              entry_type="debit"))
        second_cogs = sum(l.amount for l in second.lines.filter(is_estimated=True,
                                                                entry_type="debit"))
        # The first invoice drains the batch; the second finds nothing left.
        assert first_cogs > 0
        assert second_cogs == 0


@pytest.mark.django_db
class TestStalenessBlocksTheCommit:
    def test_editing_the_source_document_after_review_refuses_the_commit(
        self, auth_api, stock, gl_accounts
    ):
        invoice = _create_invoice(auth_api, stock, gl_accounts,
                                  dt=datetime.datetime(2026, 7, 1, 10, 0))
        _preview(None, datetime.date(2026, 7, 31))
        draft = journal_preview.open_draft()

        # Someone changes the invoice between review and commit.
        Invoice.objects.filter(pk=invoice.pk).update(grand_total=Decimal("999999"))

        events = _commit(None, draft)
        terminal = _terminal(events)

        assert terminal["type"] == "stale"
        assert len(terminal["stale"]) == 1
        assert terminal["stale"][0]["source_label"]
        # Nothing was posted, and the draft is still reviewable.
        assert LedgerEntry.objects.count() == 0
        assert JournalEntry.objects.count() == 0
        draft.refresh_from_db()
        assert draft.status == "draft"

    def test_untouched_documents_pass_the_freshness_check(
        self, auth_api, stock, gl_accounts
    ):
        _create_invoice(auth_api, stock, gl_accounts,
                        dt=datetime.datetime(2026, 7, 1, 10, 0))
        _preview(None, datetime.date(2026, 7, 31))
        assert journal_preview.check_freshness(journal_preview.open_draft()) == []


@pytest.mark.django_db
class TestDraftLifecycle:
    def test_expired_drafts_are_purged(self, auth_api, stock, gl_accounts):
        _create_invoice(auth_api, stock, gl_accounts,
                        dt=datetime.datetime(2026, 7, 1, 10, 0))
        _preview(None, datetime.date(2026, 7, 31))
        draft = journal_preview.open_draft()
        JournalStagingBatch.objects.filter(pk=draft.pk).update(
            expires_at=timezone.now() - datetime.timedelta(hours=1))

        journal_preview.purge_expired_drafts()

        assert not JournalStagingBatch.objects.filter(pk=draft.pk).exists()
        assert journal_preview.open_draft() is None
        # Cascade cleared the staged rows with it.
        assert StagedJournalEntry.objects.count() == 0

    def test_expired_draft_is_not_returned_as_open(self, auth_api, stock, gl_accounts):
        _create_invoice(auth_api, stock, gl_accounts,
                        dt=datetime.datetime(2026, 7, 1, 10, 0))
        _preview(None, datetime.date(2026, 7, 31))
        JournalStagingBatch.objects.all().update(
            expires_at=timezone.now() - datetime.timedelta(seconds=1))
        assert journal_preview.open_draft() is None


@pytest.mark.django_db
class TestPreviewEndpoints:
    def test_get_preview_returns_204_when_no_draft(self, auth_api):
        res = auth_api.get(reverse("accounting-journal-preview"))
        assert res.status_code == 204

    def test_entries_endpoint_pages_and_filters(self, auth_api, stock, gl_accounts):
        _create_invoice(auth_api, stock, gl_accounts,
                        dt=datetime.datetime(2026, 7, 1, 10, 0))
        _create_invoice(auth_api, stock, gl_accounts,
                        dt=datetime.datetime(2026, 7, 2, 10, 0))
        _preview(None, datetime.date(2026, 7, 31))

        res = auth_api.get(reverse("accounting-journal-preview-entries"))
        assert res.status_code == 200
        assert res.json()["count"] == 2

        res = auth_api.get(reverse("accounting-journal-preview-entries"),
                           {"date": "2026-07-01"})
        assert res.json()["count"] == 1

        res = auth_api.get(reverse("accounting-journal-preview-entries"),
                           {"source_type": "purchase"})
        assert res.json()["count"] == 0

    def test_day_rollup_flagged_count_matches_the_only_warnings_filter(
        self, auth_api, stock, gl_accounts,
    ):
        """The rail badges a day "N perlu diperiksa" and clicking it filters to
        that day with only_warnings — the two numbers must agree, or the
        operator opens a day the rail promised had problems and finds none."""
        _create_invoice(auth_api, stock, gl_accounts,
                        dt=datetime.datetime(2026, 7, 1, 10, 0))
        _create_invoice(auth_api, stock, gl_accounts,
                        dt=datetime.datetime(2026, 7, 2, 10, 0))
        _preview(None, datetime.date(2026, 7, 31))

        days = auth_api.get(reverse("accounting-journal-preview")).json()["days"]
        assert days, "the draft should roll up at least one day"

        for day in days:
            assert day["flagged"] <= day["entries"]
            res = auth_api.get(reverse("accounting-journal-preview-entries"),
                               {"date": day["date"], "only_warnings": "1"})
            assert res.json()["count"] == day["flagged"], day["date"]

    def test_staged_entry_detail_returns_lines(self, auth_api, stock, gl_accounts):
        _create_invoice(auth_api, stock, gl_accounts,
                        dt=datetime.datetime(2026, 7, 1, 10, 0))
        _preview(None, datetime.date(2026, 7, 31))
        entry = StagedJournalEntry.objects.get()

        res = auth_api.get(reverse("accounting-journal-preview-entry", args=[entry.id]))
        assert res.status_code == 200
        body = res.json()
        assert len(body["lines"]) == entry.lines.count()
        assert body["batch"]["status"] == "draft"

    def test_discard_closes_the_draft(self, auth_api, stock, gl_accounts):
        _create_invoice(auth_api, stock, gl_accounts,
                        dt=datetime.datetime(2026, 7, 1, 10, 0))
        _preview(None, datetime.date(2026, 7, 31))

        res = auth_api.post(reverse("accounting-journal-preview-discard"), {}, format="json")
        assert res.status_code == 200
        assert journal_preview.open_draft() is None

    def test_commit_endpoint_rejects_an_already_committed_draft(
        self, auth_api, stock, gl_accounts
    ):
        _create_invoice(auth_api, stock, gl_accounts,
                        dt=datetime.datetime(2026, 7, 1, 10, 0))
        _preview(None, datetime.date(2026, 7, 31))
        draft = journal_preview.open_draft()
        _commit(None, draft)

        res = auth_api.post(reverse("accounting-journal-preview-commit"),
                            {"staging_batch_id": draft.id}, format="json")
        assert res.status_code == 409


@pytest.mark.django_db
class TestPreviewWindowStart:
    """``date_from`` bounds the sweep's reach backwards.

    Without it a preview picks up stragglers of any age — correct for the
    unattended run, wrong for an operator who asked for one month.
    """

    def test_documents_before_date_from_are_left_alone(self, auth_api, stock, gl_accounts):
        old = _create_invoice(auth_api, stock, gl_accounts,
                              dt=datetime.datetime(2026, 6, 10, 10, 0))
        inside = _create_invoice(auth_api, stock, gl_accounts,
                                 dt=datetime.datetime(2026, 7, 5, 10, 0))

        events = _drain(journal_preview.build_preview(
            None, datetime.date(2026, 7, 31), datetime.date(2026, 7, 1),
        ))
        done = _terminal(events)
        assert done["type"] == "done"
        assert done["document_count"] == 1
        assert done["date_from"] == "2026-07-01"

        batch = JournalStagingBatch.objects.get(pk=done["staging_batch_id"])
        staged_ids = set(batch.entries.values_list("source_id", flat=True))
        assert staged_ids == {inside.pk}
        assert old.pk not in staged_ids

        # The excluded document is untouched, so a later run still catches it.
        old.refresh_from_db()
        assert old.posting_status == "unposted"

    def test_the_day_grid_starts_at_date_from_not_at_the_first_document(
        self, auth_api, stock, gl_accounts
    ):
        _create_invoice(auth_api, stock, gl_accounts,
                        dt=datetime.datetime(2026, 7, 20, 10, 0))

        events = _drain(journal_preview.build_preview(
            None, datetime.date(2026, 7, 31), datetime.date(2026, 7, 1),
        ))
        start = events[0]
        assert start["type"] == "start"
        assert start["days"][0]["date"] == "2026-07-01"
        assert start["total"] == 31

    def test_commit_marks_every_day_in_the_window_journalled(
        self, auth_api, stock, gl_accounts
    ):
        _create_invoice(auth_api, stock, gl_accounts,
                        dt=datetime.datetime(2026, 7, 20, 10, 0))
        done = _terminal(_drain(journal_preview.build_preview(
            None, datetime.date(2026, 7, 31), datetime.date(2026, 7, 1),
        )))
        batch = JournalStagingBatch.objects.get(pk=done["staging_batch_id"])

        _commit(None, batch)

        posted = set(JournalDayLog.objects.filter(is_posted=True)
                     .values_list("date", flat=True))
        assert datetime.date(2026, 7, 1) in posted
        assert datetime.date(2026, 7, 31) in posted
        # Nothing outside the window was marked.
        assert datetime.date(2026, 6, 30) not in posted

    def test_omitting_date_from_still_reaches_back(self, auth_api, stock, gl_accounts):
        _create_invoice(auth_api, stock, gl_accounts,
                        dt=datetime.datetime(2026, 6, 10, 10, 0))
        _create_invoice(auth_api, stock, gl_accounts,
                        dt=datetime.datetime(2026, 7, 5, 10, 0))

        done = _terminal(_preview(None, datetime.date(2026, 7, 31)))
        assert done["document_count"] == 2
        assert done["date_from"] is None


@pytest.mark.django_db
class TestPreviewEndpointWindow:
    def test_post_accepts_date_from(self, auth_api, stock, gl_accounts):
        _create_invoice(auth_api, stock, gl_accounts,
                        dt=datetime.datetime(2026, 6, 10, 10, 0))
        _create_invoice(auth_api, stock, gl_accounts,
                        dt=datetime.datetime(2026, 7, 5, 10, 0))

        res = auth_api.post(
            reverse("accounting-journal-preview"),
            {"date_to": "2026-07-31", "date_from": "2026-07-01"}, format="json",
        )
        assert res.status_code == 200
        b"".join(res.streaming_content)

        batch = JournalStagingBatch.objects.get(status="draft")
        assert batch.date_from == datetime.date(2026, 7, 1)
        assert batch.document_count == 1

    def test_date_from_after_date_to_is_rejected(self, auth_api):
        res = auth_api.post(
            reverse("accounting-journal-preview"),
            {"date_to": "2026-07-01", "date_from": "2026-07-31"}, format="json",
        )
        assert res.status_code == 400

    def test_malformed_date_from_is_rejected(self, auth_api):
        res = auth_api.post(
            reverse("accounting-journal-preview"),
            {"date_to": "2026-07-31", "date_from": "31/07/2026"}, format="json",
        )
        assert res.status_code == 400

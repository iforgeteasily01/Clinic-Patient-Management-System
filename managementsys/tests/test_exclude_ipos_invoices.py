"""``exclude_ipos_invoices`` — iPos history out of the journal for good.

The policy (IPOS-* never reaches the GL) used to live only in the checks and
repair commands while the rows sat 'unposted', so the sweep would journal them
and draw CPMS stock — and the admin dashboard counted ~25k of them as pending.
"""
import datetime
from io import StringIO

import pytest
from django.core.management import call_command

from managementsys.models import AuditLog, Invoice, JournalEntry, LedgerEntry
from managementsys.services import journal_preview
from managementsys.services.journal_sweep import _gather_events
from managementsys.views.reports_page import _posting_label

from .test_journal_preview import _create_invoice, _preview
from .test_journal_void_during_commit import _start_commit

JUNE = datetime.datetime(2026, 6, 10, 10, 0)


def _ipos(auth_api, stock, gl_accounts, number, **kw):
    invoice = _create_invoice(auth_api, stock, gl_accounts, dt=JUNE, **kw)
    Invoice.objects.filter(pk=invoice.pk).update(invoice_number=number)
    invoice.refresh_from_db()
    return invoice


def _run(*args):
    out = StringIO()
    call_command('exclude_ipos_invoices', *args, stdout=out)
    return out.getvalue()


def _swept_ids(date_to=datetime.date(2026, 12, 31)):
    return {obj.pk for day in _gather_events(date_to).values()
            for kind, obj in day if kind == 'invoice'}


@pytest.mark.django_db
class TestExcludeIposInvoices:
    def test_dry_run_writes_nothing(self, auth_api, stock, gl_accounts):
        ipos = _ipos(auth_api, stock, gl_accounts, 'IPOS-1/KSR/GD/0626')

        out = _run()

        ipos.refresh_from_db()
        assert ipos.posting_status == 'unposted'
        assert 'DRY RUN' in out and 'To exclude: 1 invoices' in out
        assert not AuditLog.objects.filter(description__contains='exclude_ipos_invoices').exists()

    def test_apply_excludes_ipos_and_leaves_native_invoices_alone(
            self, auth_api, stock, gl_accounts):
        ipos = _ipos(auth_api, stock, gl_accounts, 'IPOS-1/KSR/GD/0626')
        native = _create_invoice(auth_api, stock, gl_accounts, dt=JUNE)
        assert {ipos.pk, native.pk} <= _swept_ids()

        _run('--apply')

        ipos.refresh_from_db()
        native.refresh_from_db()
        assert ipos.posting_status == 'excluded'
        assert native.posting_status == 'unposted'
        # The point of the fix: the sweep — with no date_from, as the
        # unattended run uses it — no longer sees the iPos sale.
        assert _swept_ids() == {native.pk}
        log = AuditLog.objects.get(metadata__command='exclude_ipos_invoices')
        assert log.metadata['updated'] == 1

    def test_posted_and_inconsistent_ipos_invoices_are_reported_not_flipped(
            self, auth_api, stock, gl_accounts):
        posted = _ipos(auth_api, stock, gl_accounts, 'IPOS-2/KSR/GD/0626')
        Invoice.objects.filter(pk=posted.pk).update(posting_status='posted')
        odd = _ipos(auth_api, stock, gl_accounts, 'IPOS-3/KSR/GD/0626')
        LedgerEntry.objects.create(
            account=gl_accounts['revenue'], date=JUNE.date(), description='stray',
            entry_type='credit', amount=1, source_type='invoice', invoice=odd)

        out = _run('--apply')

        posted.refresh_from_db()
        odd.refresh_from_db()
        assert posted.posting_status == 'posted'
        assert odd.posting_status == 'unposted'
        assert 'IPOS-2/KSR/GD/0626' in out and 'IPOS-3/KSR/GD/0626' in out
        assert 'Nothing to do' in out

    def test_second_run_is_a_no_op(self, auth_api, stock, gl_accounts):
        _ipos(auth_api, stock, gl_accounts, 'IPOS-1/KSR/GD/0626')
        _run('--apply')
        assert 'Nothing to do' in _run('--apply')
        assert AuditLog.objects.filter(metadata__command='exclude_ipos_invoices').count() == 1

    def test_sales_report_labels_ipos_exclusion_distinctly(self):
        assert _posting_label({'posting_status': 'excluded',
                               'invoice_number': 'IPOS-1/KSR/GD/0626'}) == 'Impor iPos'
        assert _posting_label({'posting_status': 'excluded',
                               'invoice_number': 'INV-20260610-1'}) == 'Dicatat manual'


@pytest.mark.django_db
def test_invoice_excluded_after_preview_is_skipped_at_commit(auth_api, stock, gl_accounts):
    """A draft staged before the flip must not post the invoice on commit.

    The fingerprint does not read posting_status, so the freshness check
    passes; ``_commit_entry`` is what has to refuse it.
    """
    ipos = _ipos(auth_api, stock, gl_accounts, 'IPOS-4/KSR/GD/0626')
    _preview(None, datetime.date(2026, 6, 30))

    _run('--apply')
    done = list(_start_commit())[-1]

    assert done['type'] == 'done'
    assert [s['source_label'] for s in done['skipped']] == [
        journal_preview.document_label('invoice', ipos)]
    assert done['skipped'][0]['reason'] == journal_preview.ExcludedDocumentError.reason
    ipos.refresh_from_db()
    assert ipos.posting_status == 'excluded'
    assert not JournalEntry.objects.filter(invoice=ipos).exists()
    assert not LedgerEntry.objects.filter(invoice=ipos).exists()

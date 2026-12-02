"""Migration 0127: repair pre-2026-12-02 POS lines from cashier.db stored codes."""
import importlib
from decimal import Decimal

import pytest
from django.apps import apps as global_apps
from django.utils import timezone

from managementsys.models import AuditLog, Invoice, InvoiceItem

from .factories import InventoryItemFactory

m = importlib.import_module('managementsys.migrations.0127_fix_pos_item_ids_from_cashierdb_before_20261202')


def _quiet(*_):
    pass


@pytest.fixture
def items(db):
    return {code: InventoryItemFactory(code=code) for code in ('HR KUMIS', 'HR Removal Ketiak', 'IPL', 'HR TANGAN')}


def _line(items, number, wrong, posting_status='unposted'):
    inv = Invoice.objects.create(invoice_number=number, datetime=timezone.now(),
                                 grand_total=Decimal('200000'), posting_status=posting_status)
    return inv, InvoiceItem.objects.create(invoice=inv, item=items[wrong], quantity=1, price=200000)


def _row(inv, line, items, wrong, right):
    return {'invoice_id': inv.id, 'invoice_number': inv.invoice_number, 'pos_invoice_number': 'INV/17102026/010',
            'line_id': line.id, 'wrong_item_id': items[wrong].id, 'wrong_item_code': wrong,
            'correct_item_id': items[right].id, 'correct_item_code': right}


def test_data_file_is_well_formed():
    rows = m.load_rows()
    assert len(rows) == 1896
    assert len({r['line_id'] for r in rows}) == len(rows)
    assert all(r['wrong_item_id'] != r['correct_item_id'] for r in rows)
    assert {'invoice_id', 'invoice_number', 'pos_invoice_number', 'line_id', 'wrong_item_id',
            'wrong_item_code', 'correct_item_id', 'correct_item_code'} == set(rows[0])


def test_no_overlap_with_0126():
    m126 = importlib.import_module('managementsys.migrations.0126_fix_pos_item_ids_from_cashierdb_20261202')
    assert not {r['line_id'] for r in m126.ROWS} & {r['line_id'] for r in m.load_rows()}
    assert m.REPAIR_TAG != m126.REPAIR_TAG


def test_repairs_line_and_writes_audit(items):
    inv, line = _line(items, 'INV-R-1', 'HR KUMIS')
    stats = m.apply_rows(global_apps, rows=[_row(inv, line, items, 'HR KUMIS', 'HR Removal Ketiak')], log=_quiet)

    line.refresh_from_db()
    assert line.item_id == items['HR Removal Ketiak'].id
    assert stats['repaired'] == 1 and stats['invoices'] == 1
    audit = AuditLog.objects.get(metadata__repair=m.REPAIR_TAG)
    assert audit.entity_id == str(inv.id)
    assert audit.metadata['lines'] == [{'line_id': line.id, 'from_item_id': items['HR KUMIS'].id,
                                        'to_item_id': items['HR Removal Ketiak'].id,
                                        'from_code': 'HR KUMIS', 'to_code': 'HR Removal Ketiak'}]


def test_rerun_is_a_noop(items):
    inv, line = _line(items, 'INV-R-2', 'HR TANGAN')
    rows = [_row(inv, line, items, 'HR TANGAN', 'IPL')]
    m.apply_rows(global_apps, rows=rows, log=_quiet)
    stats = m.apply_rows(global_apps, rows=rows, log=_quiet)
    assert stats.get('repaired', 0) == 0 and stats['not_wrong_any_more'] == 1
    assert AuditLog.objects.filter(metadata__repair=m.REPAIR_TAG).count() == 1


def test_line_edited_since_is_left_alone(items):
    inv, line = _line(items, 'INV-R-3', 'HR KUMIS')
    row = _row(inv, line, items, 'HR KUMIS', 'HR Removal Ketiak')
    line.item = items['IPL']
    line.save(update_fields=['item'])
    m.apply_rows(global_apps, rows=[row], log=_quiet)
    line.refresh_from_db()
    assert line.item_id == items['IPL'].id


def test_posted_invoice_is_never_touched(items):
    inv, line = _line(items, 'INV-R-4', 'HR KUMIS', posting_status='posted')
    stats = m.apply_rows(global_apps, rows=[_row(inv, line, items, 'HR KUMIS', 'HR Removal Ketiak')], log=_quiet)
    line.refresh_from_db()
    assert line.item_id == items['HR KUMIS'].id and stats['posted'] == 1


def test_code_that_moved_is_skipped(items):
    inv, line = _line(items, 'INV-R-5', 'HR KUMIS')
    row = _row(inv, line, items, 'HR KUMIS', 'HR Removal Ketiak')
    items['HR Removal Ketiak'].code = 'HR KETIAK (old)'
    items['HR Removal Ketiak'].save(update_fields=['code'])
    stats = m.apply_rows(global_apps, rows=[row], log=_quiet)
    line.refresh_from_db()
    assert line.item_id == items['HR KUMIS'].id and stats['code_moved'] == 1


def test_rows_for_another_database_do_nothing(items):
    """The real data file against a DB without those lines: every row is 'line_missing'."""
    stats = m.apply_rows(global_apps, log=_quiet)
    assert stats.get('repaired', 0) == 0
    assert not AuditLog.objects.exists()


def test_reverse_restores_and_removes_audit(items):
    inv, line = _line(items, 'INV-R-6', 'HR KUMIS')
    m.apply_rows(global_apps, rows=[_row(inv, line, items, 'HR KUMIS', 'HR Removal Ketiak')], log=_quiet)
    assert m.revert_rows(global_apps, log=_quiet) == 1
    line.refresh_from_db()
    assert line.item_id == items['HR KUMIS'].id
    assert not AuditLog.objects.filter(metadata__repair=m.REPAIR_TAG).exists()

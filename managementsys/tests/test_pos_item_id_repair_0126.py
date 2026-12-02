"""Migration 0126: today's POS lines re-pointed to the item the cashier rang up.

The embedded ROWS name prod ids, so the guards are exercised with synthetic rows
of the same shape through ``apply_rows(apps, rows=...)`` / ``revert_rows``.
"""
import importlib

import pytest
from django.apps import apps as django_apps

from managementsys.models import AuditLog, InvoiceItem

from .factories import InventoryItemFactory
from .test_journal_preview import _create_invoice

pytestmark = pytest.mark.django_db
mig = importlib.import_module('managementsys.migrations.0126_fix_pos_item_ids_from_cashierdb_20261202')


def _setup(auth_api, stock, gl_accounts):
    """An invoice whose line carries the wrong item (stock item), sold as RIGHT."""
    right = InventoryItemFactory(code='RIGHT-1')
    inv = _create_invoice(auth_api, stock, gl_accounts, quantity=1, grand_total=10000)
    line = InvoiceItem.objects.get(invoice=inv)
    row = {'invoice_id': inv.id, 'invoice_number': inv.invoice_number,
           'pos_invoice_number': 'INV/02122026/999', 'line_id': line.id,
           'wrong_item_id': stock['item'].id, 'wrong_item_code': stock['item'].code,
           'correct_item_id': right.id, 'correct_item_code': 'RIGHT-1'}
    return inv, line, right, row


def test_repairs_and_audits_then_rerun_is_a_noop(auth_api, stock, gl_accounts):
    inv, line, right, row = _setup(auth_api, stock, gl_accounts)

    assert mig.apply_rows(django_apps, rows=[row], log=lambda *_: None) == {'repaired': 1}
    line.refresh_from_db()
    assert line.item_id == right.id
    audit = AuditLog.objects.get(metadata__repair=mig.REPAIR_TAG)
    assert audit.entity_id == str(inv.id)
    assert audit.metadata['lines'][0] == {'line_id': line.id, 'from_item_id': row['wrong_item_id'],
                                          'to_item_id': right.id, 'from_code': row['wrong_item_code'],
                                          'to_code': 'RIGHT-1'}

    assert mig.apply_rows(django_apps, rows=[row], log=lambda *_: None) == {'not_wrong_any_more': 1}
    assert AuditLog.objects.filter(metadata__repair=mig.REPAIR_TAG).count() == 1


def test_posted_invoice_is_left_alone(auth_api, stock, gl_accounts):
    inv, line, _right, row = _setup(auth_api, stock, gl_accounts)
    type(inv).objects.filter(pk=inv.pk).update(posting_status='posted')
    assert mig.apply_rows(django_apps, rows=[row], log=lambda *_: None) == {'posted': 1}
    line.refresh_from_db()
    assert line.item_id == row['wrong_item_id']


def test_code_that_now_resolves_elsewhere_is_skipped(auth_api, stock, gl_accounts):
    _inv, line, _right, row = _setup(auth_api, stock, gl_accounts)
    row = {**row, 'correct_item_id': row['correct_item_id'] + 10_000}
    assert mig.apply_rows(django_apps, rows=[row], log=lambda *_: None) == {'code_moved': 1}
    line.refresh_from_db()
    assert line.item_id == row['wrong_item_id']


def test_missing_line_is_a_noop(auth_api, stock, gl_accounts):
    _inv, _line, _right, row = _setup(auth_api, stock, gl_accounts)
    row = {**row, 'line_id': 99_999_999}
    assert mig.apply_rows(django_apps, rows=[row], log=lambda *_: None) == {'line_missing': 1}


def test_revert_restores_exactly_and_removes_its_audit(auth_api, stock, gl_accounts):
    _inv, line, _right, row = _setup(auth_api, stock, gl_accounts)
    mig.apply_rows(django_apps, rows=[row], log=lambda *_: None)
    mig.revert_rows(django_apps, log=lambda *_: None)
    line.refresh_from_db()
    assert line.item_id == row['wrong_item_id']
    assert not AuditLog.objects.filter(metadata__repair=mig.REPAIR_TAG).exists()


def test_embedded_rows_are_todays_and_well_formed():
    assert len(mig.ROWS) == 21
    keys = {'invoice_id', 'invoice_number', 'pos_invoice_number', 'line_id',
            'wrong_item_id', 'wrong_item_code', 'correct_item_id', 'correct_item_code'}
    assert all(set(r) == keys for r in mig.ROWS)
    assert all(r['pos_invoice_number'].startswith('INV/02122026/') for r in mig.ROWS)
    assert all(r['wrong_item_id'] != r['correct_item_id'] for r in mig.ROWS)
    assert len({r['line_id'] for r in mig.ROWS}) == 21

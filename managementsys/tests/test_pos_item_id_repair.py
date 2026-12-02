"""Migration 0124: re-point POS invoice lines at the item the cashier rang up."""
import importlib
from decimal import Decimal

import pytest
from django.apps import apps as global_apps
from django.utils import timezone

from managementsys.models import (
    AuditLog, Invoice, InvoiceItem, PatientPackage, TreatmentPackage,
)

from .factories import InventoryItemFactory

migration = importlib.import_module('managementsys.migrations.0124_fix_pos_invoice_item_ids')


def _invoice(number, *lines, posting_status='unposted'):
    inv = Invoice.objects.create(
        invoice_number=number, datetime=timezone.now(),
        grand_total=sum(Decimal(p) for _, p in lines), posting_status=posting_status,
    )
    made = [InvoiceItem.objects.create(invoice=inv, item=item, quantity=1, price=price)
            for item, price in lines]
    return inv, made


def _row(inv, line, wrong, correct_code):
    return {
        'invoice_id': inv.id, 'invoice_number': inv.invoice_number,
        'pos_invoice_number': 'INV/01122026/001', 'line_id': line.id,
        'wrong_item_id': wrong.id, 'wrong_item_code': wrong.code,
        'correct_item_code': correct_code,
    }


def _quiet(*_):
    pass


@pytest.fixture
def items(db):
    return {
        'peeling': InventoryItemFactory(code='PEELING', is_service=True),
        'peel_whit': InventoryItemFactory(code='PEEL WHIT GK', is_service=True),
        'nc1': InventoryItemFactory(code='NC 1'),
        'ceramost': InventoryItemFactory(code='COSMELS Acne Ceramost'),
    }


def test_wrong_line_is_repointed_and_audited(items):
    inv, (a, b) = _invoice('INV-T-1', (items['peel_whit'], '300000'), (items['ceramost'], '60000'))
    rows = [_row(inv, a, items['peel_whit'], 'PEELING'), _row(inv, b, items['ceramost'], 'nc 1')]

    stats = migration.apply_rows(global_apps, rows, log=_quiet)

    a.refresh_from_db(); b.refresh_from_db()
    assert (a.item_id, b.item_id) == (items['peeling'].id, items['nc1'].id)
    assert a.price == Decimal('300000')  # only the item moves
    assert stats['fixed'] == 2 and stats['invoices'] == 1
    audit = AuditLog.objects.get(entity_type='Invoice', entity_id=str(inv.id))
    assert audit.metadata['repair'] == migration.AUDIT_TAG
    assert [ln['to_code'] for ln in audit.metadata['lines']] == ['PEELING', 'NC 1']


def test_rerun_is_a_no_op(items):
    inv, (a,) = _invoice('INV-T-2', (items['peel_whit'], '300000'))
    rows = [_row(inv, a, items['peel_whit'], 'PEELING')]
    migration.apply_rows(global_apps, rows, log=_quiet)

    stats = migration.apply_rows(global_apps, rows, log=_quiet)

    assert stats['fixed'] == 0 and stats['already_changed'] == 1
    assert AuditLog.objects.filter(entity_id=str(inv.id)).count() == 1


def test_posted_invoice_is_never_touched(items):
    inv, (a,) = _invoice('INV-T-3', (items['peel_whit'], '300000'), posting_status='posted')

    stats = migration.apply_rows(global_apps, [_row(inv, a, items['peel_whit'], 'PEELING')], log=_quiet)

    a.refresh_from_db()
    assert a.item_id == items['peel_whit'].id
    assert stats['invoice_posted'] == 1 and stats['fixed'] == 0


def test_edited_or_unknown_lines_are_skipped(items):
    inv, (a, b) = _invoice('INV-T-4', (items['nc1'], '60000'), (items['peel_whit'], '300000'))
    rows = [
        _row(inv, a, items['ceramost'], 'NC 1'),          # line no longer carries the wrong item
        _row(inv, b, items['peel_whit'], 'NO SUCH CODE'),  # target cannot be resolved
        {**_row(inv, b, items['peel_whit'], 'PEELING'), 'line_id': 999999},  # line gone
    ]

    stats = migration.apply_rows(global_apps, rows, log=_quiet)

    b.refresh_from_db()
    assert b.item_id == items['peel_whit'].id
    assert (stats['already_changed'], stats['code_not_found'], stats['line_gone']) == (1, 1, 1)
    assert not AuditLog.objects.filter(entity_id=str(inv.id)).exists()


def test_package_item_gets_no_patient_package(items):
    # Saving a package creates its own catalog item under the package code.
    pkg = TreatmentPackage.objects.create(code='PKG-FLEK(M)', name='Intensive Flek M 5x', price=1500000)
    pkg_item = TreatmentPackage.objects.get(pk=pkg.pk).catalog_item
    assert pkg_item is not None and pkg_item.code == 'PKG-FLEK(M)'
    inv, (a,) = _invoice('INV-T-5', (items['ceramost'], '75000'))

    stats = migration.apply_rows(global_apps, [_row(inv, a, items['ceramost'], 'PKG-FLEK(M)')], log=_quiet)

    a.refresh_from_db()
    assert a.item_id == pkg_item.id
    assert stats['package_lines'] == 1
    assert not PatientPackage.objects.exists()


def test_revert_restores_exactly_what_was_changed(items):
    inv, (a, b) = _invoice('INV-T-6', (items['peel_whit'], '300000'), (items['ceramost'], '60000'))
    migration.apply_rows(global_apps, [_row(inv, a, items['peel_whit'], 'PEELING')], log=_quiet)

    assert migration.revert_rows(global_apps, log=_quiet) == 1

    a.refresh_from_db(); b.refresh_from_db()
    assert (a.item_id, b.item_id) == (items['peel_whit'].id, items['ceramost'].id)
    assert not AuditLog.objects.filter(metadata__repair=migration.AUDIT_TAG).exists()


def test_data_file_is_well_formed():
    rows = migration.load_rows()
    keys = {'invoice_id', 'invoice_number', 'pos_invoice_number', 'line_id',
            'wrong_item_id', 'wrong_item_code', 'correct_item_code'}
    assert rows and all(set(r) == keys for r in rows)
    assert len({r['line_id'] for r in rows}) == len(rows)  # one fix per line
    assert all(r['wrong_item_code'].lower() != r['correct_item_code'].lower() for r in rows)

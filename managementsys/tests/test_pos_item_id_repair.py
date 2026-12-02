"""Migrations 0124 (withdrawn, now a no-op) and 0125 (undo what 0124 did on prod)."""
import importlib
from decimal import Decimal

import pytest
from django.apps import apps as global_apps
from django.utils import timezone

from managementsys.models import AuditLog, Invoice, InvoiceItem

from .factories import InventoryItemFactory

m0124 = importlib.import_module('managementsys.migrations.0124_fix_pos_invoice_item_ids')
m0125 = importlib.import_module('managementsys.migrations.0125_undo_pos_item_id_repair')


def _quiet(*_):
    pass


def _invoice(number, *items, posting_status='unposted'):
    inv = Invoice.objects.create(invoice_number=number, datetime=timezone.now(),
                                 grand_total=Decimal('100000'), posting_status=posting_status)
    return inv, [InvoiceItem.objects.create(invoice=inv, item=it, quantity=1, price=50000) for it in items]


def _original_0124_audit(inv, *changes):
    """The AuditLog row the original 0124 wrote: one per invoice, every changed line."""
    return AuditLog.objects.create(
        action='UPDATE', entity_type='Invoice', entity_id=str(inv.id), source='app',
        description='POS item-id repair',
        metadata={'repair': m0125.REPAIR_TAG, 'pos_invoice_number': 'INV/01122026/001',
                  'lines': [{'line_id': line.id, 'from_item_id': old.id, 'from_code': old.code,
                             'to_item_id': new.id, 'to_code': new.code}
                            for line, old, new in changes]},
    )


def _apply_original_0124(inv, *changes):
    for line, _old, new in changes:
        line.item = new
        line.save(update_fields=['item'])
    return _original_0124_audit(inv, *changes)


@pytest.fixture
def items(db):
    return {code: InventoryItemFactory(code=code) for code in
            ('CEFIXIME', 'COLLAGEN VOLUME', 'PEEL WHIT GK', 'PEELING', 'OTHER')}


def test_0124_is_now_a_noop():
    op = m0124.Migration.operations[0]
    assert op.code is op.reverse_code  # both noop
    assert m0124.AUDIT_TAG == m0125.REPAIR_TAG


def test_undo_restores_every_changed_line_and_keeps_evidence(items):
    inv, (a, b) = _invoice('INV-U-1', items['CEFIXIME'], items['PEEL WHIT GK'])
    original = _apply_original_0124(inv, (a, items['CEFIXIME'], items['COLLAGEN VOLUME']),
                                    (b, items['PEEL WHIT GK'], items['PEELING']))

    stats = m0125.undo(global_apps, log=_quiet)

    a.refresh_from_db(); b.refresh_from_db()
    assert (a.item_id, b.item_id) == (items['CEFIXIME'].id, items['PEEL WHIT GK'].id)
    assert stats['restored'] == 2 and stats['invoices'] == 1
    assert AuditLog.objects.filter(pk=original.pk).exists()  # evidence kept
    undo_row = AuditLog.objects.get(metadata__repair=m0125.UNDO_TAG)
    assert undo_row.entity_id == str(inv.id)
    assert {ln['to_item_id'] for ln in undo_row.metadata['lines']} == {
        items['CEFIXIME'].id, items['PEEL WHIT GK'].id}


def test_line_edited_since_is_left_alone(items):
    inv, (a,) = _invoice('INV-U-2', items['CEFIXIME'])
    _apply_original_0124(inv, (a, items['CEFIXIME'], items['COLLAGEN VOLUME']))
    a.item = items['OTHER']  # someone corrected it by hand afterwards
    a.save(update_fields=['item'])

    stats = m0125.undo(global_apps, log=_quiet)

    a.refresh_from_db()
    assert a.item_id == items['OTHER'].id
    assert stats['changed_since'] == 1 and stats['restored'] == 0
    assert not AuditLog.objects.filter(metadata__repair=m0125.UNDO_TAG).exists()


def test_posted_invoice_is_never_touched(items):
    inv, (a,) = _invoice('INV-U-3', items['CEFIXIME'], posting_status='posted')
    _apply_original_0124(inv, (a, items['CEFIXIME'], items['COLLAGEN VOLUME']))

    stats = m0125.undo(global_apps, log=_quiet)

    a.refresh_from_db()
    assert a.item_id == items['COLLAGEN VOLUME'].id
    assert stats['posted'] == 1 and stats['restored'] == 0


def test_line_deleted_since_is_counted_not_fatal(items):
    inv, (a,) = _invoice('INV-U-4', items['CEFIXIME'])
    _apply_original_0124(inv, (a, items['CEFIXIME'], items['COLLAGEN VOLUME']))
    a.delete()

    stats = m0125.undo(global_apps, log=_quiet)

    assert stats['line_gone'] == 1 and stats['restored'] == 0


def test_database_that_never_ran_0124_is_a_noop(items):
    inv, (a,) = _invoice('INV-U-5', items['CEFIXIME'])

    stats = m0125.undo(global_apps, log=_quiet)

    a.refresh_from_db()
    assert a.item_id == items['CEFIXIME'].id
    assert stats['restored'] == 0
    assert not AuditLog.objects.exists()

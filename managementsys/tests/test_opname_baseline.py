"""The 11-12-2026 count as the stock baseline (``services/opname_baseline``, 0134).

A small Utama with every kind of item the real list meets, checked end to end:
the count is compared with the book *at the count*, so a sale after it stays;
a sale before it that still waited for the journal is drawn first; unlisted
items go to zero except ``GR-`` and protected ones; Treatment is never touched.
"""
import datetime
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from managementsys.models import (
    AuditLog, InventoryBatch, Invoice, StockOpnameItem, StockOpnameSession, StockReconciliation,
)
from managementsys.services import opname_baseline
from managementsys.services.stock_reconciliation import pending_sale_quantities

from .factories import InventoryBatchFactory, InventoryItemFactory, WarehouseFactory
from .test_invoice_edit import _create_payload

pytestmark = pytest.mark.django_db


def _qty(item, warehouse):
    return sum((b.quantity_remaining for b in
                InventoryBatch.objects.filter(item=item, warehouse=warehouse)), Decimal('0'))


def _sell(auth_api, gl_accounts, warehouse, item, qty, when):
    res = auth_api.post(reverse('invoice-create'), _create_payload(
        {'warehouse': warehouse, 'item': item}, gl_accounts,
        quantity=qty, price=10000, grand_total=10000 * qty), format='json')
    assert res.status_code in (200, 201), res.content
    inv = Invoice.objects.latest('id')
    Invoice.objects.filter(pk=inv.pk).update(datetime=when)
    return inv


@pytest.fixture
def world(auth_api, gl_accounts):
    now = timezone.now()
    counted_at = now - datetime.timedelta(hours=2)
    utama = WarehouseFactory(code='MEDYA', name='Utama')
    treatment = WarehouseFactory(code='03', name='Treatment')

    def item(code, wh, qty, unit_cost=1000):
        it = InventoryItemFactory(code=code, name=code, selling_price=10000)
        b = InventoryBatchFactory(item=it, warehouse=wh, quantity_initial=Decimal(qty),
                                  quantity_remaining=Decimal(qty), value=Decimal(qty * unit_cost))
        # Received before the count; a batch keyed after it is a movement after it.
        before = counted_at - datetime.timedelta(days=3)
        InventoryBatch.objects.filter(pk=b.pk).update(created_at=before, input_date=before.date())
        return it

    a = item('ALPHA', utama, 50)            # on the list, counted 40
    b = item('BETA', utama, 10)             # not on the list → 0
    g = item('GR-Gamma', utama, 5)          # gram item, not on the list → kept
    p = item('PI', utama, 8)                # named by an ambiguous row → kept
    t = item('TAU', treatment, 4)           # Treatment → never touched

    # A sale before the count that still waits for the journal (pre-0130 style).
    legacy = _sell(auth_api, gl_accounts, utama, a, 2, counted_at - datetime.timedelta(days=1))
    InventoryBatch.objects.filter(item=a).update(quantity_remaining=Decimal('50'))
    legacy.items.update(cogs=0, stock_shortfall=0)
    Invoice.objects.filter(pk=legacy.pk).update(stock_moved_at=None)
    # A sale after the count, drawn on save as every sale now is.
    _sell(auth_api, gl_accounts, utama, a, 3, now - datetime.timedelta(hours=1))

    # An open case filed before 0134 on BETA.
    s = StockOpnameSession.objects.create(date=datetime.date.today(), conducted_by='Lama',
                                          status='completed', warehouse=utama)
    row = StockOpnameItem.objects.create(session=s, item=b, warehouse=utama,
                                         shelf1_qty=9, system_qty=10)
    old = StockReconciliation.objects.create(session=s, opname_item=row, item=b,
                                             warehouse=utama, system_qty=10,
                                             physical_qty=9, difference=-1)
    data = {
        'source': 'tes', 'counted_at': counted_at.isoformat(), 'warehouse_code': 'MEDYA',
        'rows': [
            {'row': 11, 'code': 'alpha', 'action': 'map', 'to': 'ALPHA', 'count': 40,
             'why': 'Kode sama', 'conf': 'H'},
            {'row': 12, 'code': 'Pi', 'action': 'protect', 'protect': ['PI'],
             'why': '"2tb (5gr)"', 'conf': 'L', 'raw_count': '2tb (5gr)', 'count': None},
            {'row': 13, 'code': 'Nowhere', 'action': 'none', 'why': 'tidak ada', 'count': 5},
        ],
    }
    return dict(utama=utama, treatment=treatment, a=a, b=b, g=g, p=p, t=t, data=data,
                legacy=legacy, old_case=old)


def test_stock_received_after_the_count_stays(world, auth_api):
    # 6 more ALPHA arrive after 10:30: they were not on the shelf when counted.
    InventoryBatchFactory(item=world['a'], warehouse=world['utama'], quantity_initial=Decimal(6),
                          quantity_remaining=Decimal(6), value=Decimal(6000))
    opname_baseline.apply(data=world['data'], log=lambda *_: None)
    assert _qty(world['a'], world['utama']) == Decimal('43')


def test_the_count_becomes_the_stock(world):
    w = world
    assert sum(pending_sale_quantities().values()) == Decimal('2')
    report = opname_baseline.apply(data=w['data'], log=lambda *_: None)

    # ALPHA: 50 − 2 (old sale, drawn now) − 3 (after the count) = 45 on hand,
    # book at the count 48, counted 40 → 40 − 3 sold since = 37.
    assert _qty(w['a'], w['utama']) == Decimal('37')
    assert _qty(w['b'], w['utama']) == Decimal('0')      # not on the list
    assert _qty(w['g'], w['utama']) == Decimal('5')      # GR- kept
    assert _qty(w['p'], w['utama']) == Decimal('8')      # protected
    assert _qty(w['t'], w['treatment']) == Decimal('4')  # other warehouse

    assert sum(pending_sale_quantities().values()) == Decimal('0')
    w['legacy'].refresh_from_db()
    assert w['legacy'].stock_moved_at is not None

    w['old_case'].refresh_from_db()
    assert w['old_case'].status == StockReconciliation.STATUS_SUPERSEDED

    cases = StockReconciliation.objects.filter(session=report['session'])
    alpha = cases.get(item=w['a'])
    assert alpha.system_qty == Decimal('48') and alpha.difference == Decimal('-8')
    assert alpha.treatment == 'correction' and alpha.posting_status == 'unposted'
    assert alpha.adjustment_date == report['session'].date
    assert set(cases.values_list('item__code', flat=True)) == {'ALPHA', 'BETA'}

    assert report['mismatches'] == []
    assert [r['code'] for r in report['plan']['unmatched']] == ['Nowhere']
    log = AuditLog.objects.get(metadata__repair=opname_baseline.REPAIR_TAG)
    assert log.metadata['superseded_cases'] == [w['old_case'].id]


def test_a_second_run_does_nothing(world):
    opname_baseline.apply(data=world['data'], log=lambda *_: None)
    assert opname_baseline.apply(data=world['data'], log=lambda *_: None) == {
        'skipped': 'already applied'}
    assert _qty(world['a'], world['utama']) == Decimal('37')


def test_a_dry_run_changes_nothing(world):
    report = opname_baseline.apply(data=world['data'], dry_run=True, log=lambda *_: None)
    assert report['dry_run'] is True
    assert _qty(world['a'], world['utama']) == Decimal('47')
    assert _qty(world['b'], world['utama']) == Decimal('10')
    assert not opname_baseline.already_applied()
    assert not StockReconciliation.objects.filter(status='resolved').exists()


def test_the_shipped_mapping_is_complete():
    data = opname_baseline.load()
    assert data['counted_at'] == '2026-12-11T10:30:00+07:00'
    assert len(data['rows']) == 354
    for row in data['rows']:
        assert row['action'] in ('map', 'protect', 'none'), row
        if row['action'] == 'map':
            assert row['to'] and isinstance(row['count'], int) and row['count'] >= 0, row

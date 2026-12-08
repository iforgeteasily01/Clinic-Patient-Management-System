"""Migration 0129: gudang Farmasi folded into Utama.

Runs the migration's own ``forward`` / ``backward`` against the live registry
on synthetic warehouses named like prod's.
"""
import importlib
from decimal import Decimal

import pytest
from django.apps import apps as django_apps

from managementsys.models import (
    AuditLog, Invoice, InventoryBatch, StockOpnameItem, StockOpnameSession,
    StockOpnameTemplate, StockOpnameTemplateItem, StockSnapshot, StockSnapshotLine, Warehouse,
)
from managementsys.services.stock_reconciliation import free_quantity

from .factories import InventoryBatchFactory, InventoryItemFactory, WarehouseFactory
from .test_journal_preview import _as_pre_0130, _create_invoice

pytestmark = pytest.mark.django_db
mig = importlib.import_module('managementsys.migrations.0129_merge_farmasi_into_utama')


@pytest.fixture
def two(db):
    utama = WarehouseFactory(code='MEDYA', name='Utama')
    farmasi = WarehouseFactory(code='02', name='Farmasi')
    shared = InventoryItemFactory(code='A-SHARED')   # on an Utama shelf, stocked in both
    only_f = InventoryItemFactory(code='B-FARM')     # Farmasi only
    only_u = InventoryItemFactory(code='C-UTAMA')    # Utama only
    for item, wh, qty in [(shared, utama, 5), (shared, farmasi, 7), (only_f, farmasi, 3), (only_u, utama, 9)]:
        InventoryBatchFactory(item=item, warehouse=wh, quantity_initial=qty, quantity_remaining=qty)
    tmpl = StockOpnameTemplate.objects.create(warehouse=utama)
    StockOpnameTemplateItem.objects.create(template=tmpl, item=only_u, section='RAK 1', section_order=0, item_order=0)
    StockOpnameTemplateItem.objects.create(template=tmpl, item=shared, section='RAK 1', section_order=0, item_order=1)
    return {'utama': utama, 'farmasi': farmasi, 'shared': shared, 'only_f': only_f, 'only_u': only_u, 'tmpl': tmpl}


def _sections(tmpl):
    return [(t.section, t.item.code) for t in
            StockOpnameTemplateItem.objects.filter(template=tmpl).order_by('section_order', 'item_order')]


def test_stock_and_documents_move_to_utama(auth_api, two, gl_accounts):
    u, f = two['utama'], two['farmasi']
    sale = _create_invoice(auth_api, {'warehouse': f, 'item': two['shared']}, gl_accounts, quantity=1, grand_total=10000)
    session = StockOpnameSession.objects.create(date='2026-12-01', conducted_by='x', warehouse=f)
    StockOpnameItem.objects.create(session=session, item=two['only_f'], warehouse=f, system_qty=3)

    mig.forward(django_apps, None)

    assert not InventoryBatch.objects.filter(warehouse=f).exists()
    assert InventoryBatch.objects.filter(warehouse=u, item=two['shared']).count() == 2
    sale.refresh_from_db()
    session.refresh_from_db()
    assert sale.warehouse_id == u.id and session.warehouse_id == u.id
    assert StockOpnameItem.objects.get(session=session).warehouse_id == u.id
    # Utama now sells both rooms' stock; the sale's unit left when it was made.
    assert free_quantity(two['shared'].id, u.id) == Decimal('11')
    f.refresh_from_db()
    assert f.is_active is False and f.merged_into_id == u.id


def test_farmasi_items_get_their_own_opname_section(two):
    mig.forward(django_apps, None)
    assert _sections(two['tmpl']) == [
        ('RAK 1', 'C-UTAMA'),
        (mig.SECTION, 'A-SHARED'),
        (mig.SECTION, 'B-FARM'),
    ]
    log = AuditLog.objects.get(metadata__repair=mig.TAG)
    assert log.metadata['section_prior'] == {str(two['shared'].id): ['RAK 1', 0, 1]}


def test_unposted_ipos_and_snapshots_stay_on_farmasi(auth_api, two, gl_accounts):
    f = two['farmasi']
    stock = {'warehouse': f, 'item': two['only_f'],
             'batch': InventoryBatch.objects.get(item=two['only_f'], warehouse=f)}
    ipos = _create_invoice(auth_api, stock, gl_accounts, quantity=1, grand_total=10000)
    # iPos history never drew CPMS stock: it waits as a pending (undrawn) sale.
    ipos = _as_pre_0130(ipos, stock)
    Invoice.objects.filter(pk=ipos.pk).update(invoice_number='IPOS-0001')
    snap = StockSnapshot.objects.create(snapshot_date='2026-12-01', taken_at='2026-12-01T00:00Z')
    line = StockSnapshotLine.objects.create(snapshot=snap, warehouse=f, item_code='B-FARM',
                                            item_name='x', warehouse_name='Farmasi')

    mig.forward(django_apps, None)

    ipos.refresh_from_db()
    line.refresh_from_db()
    assert ipos.warehouse_id == f.id and line.warehouse_id == f.id
    assert AuditLog.objects.get(metadata__repair=mig.TAG).metadata['skipped_unposted_ipos'] == 1
    # Its pending quantity does not eat Utama's stock.
    assert free_quantity(two['only_f'].id, two['utama'].id) == Decimal('3')


def test_reverse_restores_everything(two):
    batch_ids = set(InventoryBatch.objects.filter(warehouse=two['farmasi']).values_list('id', flat=True))
    before = _sections(two['tmpl'])

    mig.forward(django_apps, None)
    mig.backward(django_apps, None)

    assert set(InventoryBatch.objects.filter(warehouse=two['farmasi']).values_list('id', flat=True)) == batch_ids
    assert sorted(_sections(two['tmpl'])) == sorted(before)
    f = Warehouse.objects.get(pk=two['farmasi'].pk)
    assert f.is_active is True and f.merged_into_id is None


def test_noop_without_both_warehouses(db):
    WarehouseFactory(code='02', name='Farmasi')
    mig.forward(django_apps, None)
    assert not AuditLog.objects.filter(metadata__repair=mig.TAG).exists()


def test_till_set_to_farmasi_is_served_from_utama(auth_api, two, gl_accounts):
    mig.forward(django_apps, None)
    f, u = two['farmasi'], two['utama']

    res = auth_api.get('/api/pos/items/', {'code': 'B-FARM', 'warehouse_id': f.id})
    assert res.status_code == 200, res.content
    row = next(r for r in res.data['items'] if r['code'] == 'B-FARM')
    assert res.data['warehouse_id'] == u.id
    assert Decimal(str(row['available_quantity'])) == Decimal('3')

    sale = _create_invoice(auth_api, {'warehouse': f, 'item': two['only_f']}, gl_accounts, quantity=1, grand_total=10000)
    assert sale.warehouse_id == u.id


def test_merged_warehouse_cannot_be_reactivated(auth_api, two):
    mig.forward(django_apps, None)
    res = auth_api.put(f'/api/inventory/warehouses/{two["farmasi"].id}/', {'is_active': True}, format='json')
    assert res.status_code == 400

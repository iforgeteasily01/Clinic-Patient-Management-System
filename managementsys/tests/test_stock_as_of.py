"""Backdated stock: GET /api/inventory/stock-as-of/?date=YYYY-MM-DD.

A reconstruction from today's batches and the kartu stok. The properties worth
defending:

* **Anchored on today.** As of tomorrow (nothing left to roll back) it equals
  the batches exactly, even for an item whose history does not add up.
* **Value is the newest units.** FIFO takes the oldest batch first, so the
  value at a past date is the newest ``qty`` units of the batches that existed.
* **Only what moved the batches is rolled back.** A sale counts once the
  journal has posted it; before that it is reported as pending, not deducted.
"""
import datetime
import io
from decimal import Decimal

import openpyxl
import pytest
from django.urls import reverse

from managementsys.models import JAKARTA_TZ, Invoice, LedgerEntry

from .factories import InventoryBatchFactory, InventoryItemFactory, WarehouseFactory


def _today():
    return datetime.datetime.now(JAKARTA_TZ).date()


def _d(days):
    return _today() + datetime.timedelta(days=days)


@pytest.fixture
def manager_api(auth_api, auth_user):
    auth_user.role = 'manager'
    auth_user.save(update_fields=['role'])
    return auth_api


def _as_of(api, day, **params):
    res = api.get(reverse('inventory-stock-as-of'), {'date': day.isoformat(), **params})
    assert res.status_code == 200, res.content
    return res.json()


def _row(body, code):
    return next(r for r in body['results'] if r['code'] == code)


def _stock_out(api, item, warehouse, qty, day):
    res = api.post(reverse('inventory-stock-out'), {
        'item_id': item.id, 'warehouse_id': warehouse.id, 'quantity': qty,
        'reason': 'transfer', 'out_date': day.isoformat(),
    }, format='json')
    assert res.status_code in (200, 201), res.content


@pytest.fixture
def two_batches(db):
    """10 @ Rp 1 000 bought 10 days ago, 10 @ Rp 2 000 bought 5 days ago."""
    wh = WarehouseFactory()
    item = InventoryItemFactory()
    old = InventoryBatchFactory(item=item, warehouse=wh, input_date=_d(-10),
                                quantity_initial=10, quantity_remaining=10, value=Decimal('10000'))
    new = InventoryBatchFactory(item=item, warehouse=wh, input_date=_d(-5),
                                quantity_initial=10, quantity_remaining=10, value=Decimal('20000'))
    return {'item': item, 'warehouse': wh, 'old': old, 'new': new}


def test_requires_manager_or_superuser(cashier_api):
    res = cashier_api.get(reverse('inventory-stock-as-of'), {'date': _today().isoformat()})
    assert res.status_code == 403


@pytest.mark.parametrize('params', [{}, {'date': 'kemarin'}, {'date': '2999-01-01'}])
def test_rejects_a_missing_bad_or_future_date(manager_api, params):
    assert manager_api.get(reverse('inventory-stock-as-of'), params).status_code == 400


def test_values_each_past_day_at_the_newest_units(manager_api, superuser_api, two_batches):
    item, wh = two_batches['item'], two_batches['warehouse']
    # FIFO: 10 from the Rp 1 000 batch, then 5 from the Rp 2 000 batch.
    _stock_out(superuser_api, item, wh, 15, _d(-2))

    before_new = _row(_as_of(manager_api, _d(-7)), item.code)
    assert Decimal(before_new['quantity']) == 10
    assert Decimal(before_new['value']) == Decimal('10000')

    before_out = _row(_as_of(manager_api, _d(-3)), item.code)
    assert Decimal(before_out['quantity']) == 20
    assert Decimal(before_out['value']) == Decimal('30000')

    # The stock-out is dated the day before yesterday, so it has happened by
    # the start of yesterday: 5 units of the newer batch remain.
    after_out = _row(_as_of(manager_api, _d(-1)), item.code)
    assert Decimal(after_out['quantity']) == 5
    assert Decimal(after_out['value']) == Decimal('10000')
    assert Decimal(after_out['unit_cost']) == Decimal('2000')


def test_as_of_tomorrow_equals_the_batches(manager_api, superuser_api, two_batches):
    item, wh = two_batches['item'], two_batches['warehouse']
    _stock_out(superuser_api, item, wh, 12, _d(-1))
    snap = manager_api.post(reverse('inventory-snapshots'), {}, format='json').json()

    body = _as_of(manager_api, _d(1))
    assert Decimal(body['total_value']) == Decimal(snap['total_value'])
    assert Decimal(body['total_quantity']) == Decimal(snap['total_quantity'])


def _received_days_ago(stock, days=3):
    """The fixture's batch is dated today, i.e. it arrives *during* today."""
    stock['batch'].input_date = _d(-days)
    stock['batch'].save()


def test_a_batch_dated_today_had_not_arrived_at_the_start_of_today(manager_api, stock):
    row = _row(_as_of(manager_api, _today()), stock['item'].code)
    assert Decimal(row['quantity']) == 0
    assert Decimal(_row(_as_of(manager_api, _d(1)), stock['item'].code)['quantity']) == 100


def test_a_sale_is_rolled_back_journalled_or_not(manager_api, stock, gl_accounts):
    _received_days_ago(stock)
    res = manager_api.post(reverse('invoice-create'), {
        'warehouse_id': stock['warehouse'].id,
        'payment_method_id': gl_accounts['cash_method'].id,
        'grand_total': '40000',
        'items': [{'item_id': stock['item'].id, 'price': '10000', 'quantity': 4}],
    }, format='json')
    assert res.status_code == 201, res.content

    # Stock moved on save: tomorrow shows 96 before any journal run.
    tomorrow = _row(_as_of(manager_api, _d(1)), stock['item'].code)
    assert Decimal(tomorrow['quantity']) == 96
    assert Decimal(tomorrow['pending_quantity']) == 0
    start_of_today = _row(_as_of(manager_api, _today()), stock['item'].code)
    assert Decimal(start_of_today['quantity']) == 100
    assert Decimal(start_of_today['value']) == Decimal('500000')


def test_a_posted_sale_is_rolled_back_a_pending_one_is_reported(manager_api, stock, gl_accounts):
    from .test_journal_preview import _as_pre_0130
    _received_days_ago(stock)
    res = manager_api.post(reverse('invoice-create'), {
        'warehouse_id': stock['warehouse'].id,
        'payment_method_id': gl_accounts['cash_method'].id,
        'grand_total': '40000',
        'items': [{'item_id': stock['item'].id, 'price': '10000', 'quantity': 4}],
    }, format='json')
    assert res.status_code == 201, res.content
    _as_pre_0130(Invoice.objects.get(), stock)

    # An old sale, not journalled: the batch still holds 100 and it is pending.
    pending = _row(_as_of(manager_api, _d(1)), stock['item'].code)
    assert Decimal(pending['quantity']) == 100
    assert Decimal(pending['pending_quantity']) == 4

    res = manager_api.post(reverse('accounting-journal-run'),
                           {'date_to': _today().isoformat()}, format='json')
    assert res.status_code == 200, res.content
    assert Invoice.objects.get().posting_status == 'posted'

    assert Decimal(_row(_as_of(manager_api, _d(1)), stock['item'].code)['quantity']) == 96
    # At the start of today the sale had not happened yet.
    start_of_today = _row(_as_of(manager_api, _today()), stock['item'].code)
    assert Decimal(start_of_today['quantity']) == 100
    assert Decimal(start_of_today['value']) == Decimal('500000')


def test_an_unexplained_batch_change_is_flagged_but_today_stays_right(manager_api, stock):
    # Nothing records why the batch lost 30 units.
    stock['batch'].quantity_remaining = Decimal('70')
    stock['batch'].save()

    row = _row(_as_of(manager_api, _d(1)), stock['item'].code)
    assert Decimal(row['quantity']) == 70
    assert Decimal(row['history_gap']) == Decimal('-30')


def test_before_the_first_batch_is_called_out(manager_api, two_batches):
    body = _as_of(manager_api, _d(-20))
    assert body['before_first_batch'] is True
    assert Decimal(_row(body, two_batches['item'].code)['quantity']) == 0
    assert _as_of(manager_api, _d(-1))['before_first_batch'] is False


def test_gl_balance_counts_only_rows_dated_before_the_day(manager_api, stock, gl_accounts):
    _received_days_ago(stock)
    for days, amount in ((-3, '500000'), (0, '70000')):
        LedgerEntry.objects.create(account=gl_accounts['inventory_asset'], date=_d(days),
                                   description='test', entry_type='debit', amount=Decimal(amount))
    body = _as_of(manager_api, _today())
    assert Decimal(body['gl_balance']) == Decimal('500000')
    assert Decimal(body['difference']) == 0


def test_warehouse_filter_keeps_only_that_warehouse(manager_api, stock):
    other = WarehouseFactory(name='Gudang Cabang')
    InventoryBatchFactory(item=stock['item'], warehouse=other, input_date=_d(-1),
                          quantity_initial=10, quantity_remaining=10, value=Decimal('80000'))
    body = _as_of(manager_api, _d(1), warehouse_id=other.id)
    row = _row(body, stock['item'].code)
    assert Decimal(row['quantity']) == 10
    assert Decimal(row['value']) == Decimal('80000')
    assert {w['id'] for w in body['warehouses']} == {stock['warehouse'].id, other.id}


def test_a_service_item_holding_stock_is_not_dropped(manager_api, db):
    service = InventoryItemFactory(is_service=True)
    InventoryBatchFactory(item=service, input_date=_d(-1), quantity_initial=1,
                          quantity_remaining=1, value=Decimal('3150813'))

    row = _row(_as_of(manager_api, _d(1)), service.code)
    assert row['is_service'] is True
    assert Decimal(row['value']) == Decimal('3150813')
    snap = manager_api.post(reverse('inventory-snapshots'), {}, format='json').json()
    assert Decimal(snap['total_value']) == Decimal('3150813')


def test_export_flags_rows_in_a_catatan_column(manager_api, stock):
    stock['batch'].quantity_remaining = Decimal('70')
    stock['batch'].save()
    res = manager_api.get(reverse('inventory-stock-as-of-export'), {'date': _d(1).isoformat()})
    assert res.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(res.content))
    assert wb.sheetnames == ['Ringkasan', 'Per Item', 'Per Gudang']
    cells = [c for row in wb['Per Item'].iter_rows(values_only=True) for c in row]
    assert 'Catatan' in cells
    assert any(isinstance(c, str) and c.startswith('Riwayat tidak lengkap') for c in cells)

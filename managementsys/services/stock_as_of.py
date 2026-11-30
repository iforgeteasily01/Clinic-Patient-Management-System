"""Stock at the start of a past day, rebuilt from today's batches and the kartu stok.

This is a **reconstruction**, unlike a stored ``StockSnapshot``. It is exact in
the cases below and says so per item where it cannot be.

Quantity: anchored on today, rolled back
----------------------------------------
``qty(item, warehouse, start of D) = on hand now - every applied movement dated D or later``

The movements are ``stock_card.item_movements`` — the same list the kartu stok
shows, kept honest by ``test_stock_card_simulation``. Anchoring on the batches
rather than summing forward from the first record matters on real data: about
one item in six has a history that does not add up to what its batches hold
(an opening balance keyed straight into a batch, an iPos import, an early edit).
Summed forward, that error would show on *every* date; rolled back from today,
it lands before the item's oldest movement, and recent dates stay right. Such an
item is flagged with its gap (``history_gap``) so the reader knows its older
figures carry it.

Movements use their document dates, the same dates the kartu stok and the
ledger use. A sale counts on its invoice date once the journal has posted it;
a sale still waiting for the run (``pending``) has not touched the batches, so
it is not taken out, and is counted separately so the reader can.

Value: the newest units of the batches that existed
---------------------------------------------------
FIFO issues the oldest batch first, and a restock refills the newest batch first.
Both keep one invariant: **what is left is always the newest units**. So the
value at start of D is the newest ``qty`` units among the batches dated before
D, each at its own unit cost (``value / quantity_initial``, the same basis as
``inventory_page._batch_value_expr``). No per-movement cost is needed. Checked
against the live batches on 2026-11-30: every one of 336 item×warehouse groups
reproduced its actual value to the rupiah.

It cannot value units no batch accounts for (``qty`` larger than the batches
dated before D could hold — ``uncovered_quantity``), and a negative ``qty`` is
valued at zero. Both only arise for items with a ``history_gap``.

A production ingredient drawn "from any warehouse" has no warehouse on record.
It is attributed to the warehouse holding that item's oldest batch, which is
where FIFO-across-warehouses draws first.

Master fields (name, price, category) are today's: only a stored snapshot keeps
the master as it stood.
"""
from __future__ import annotations

import datetime
from collections import defaultdict
from decimal import Decimal

from django.db.models import Count, Q, Sum

from ..models import InventoryBatch, InventoryItem, LedgerEntry
from .journal_engine import INVENTORY_ASSET_NUMBER
from .stock_card import APPLIED, PENDING, item_movements
from .stock_snapshot import stocked_items_q

ZERO = Decimal('0')
CENT = Decimal('0.01')
QTY = Decimal('0.0001')


def _fifo_key(b):
    return (b.input_date, b.created_at, b.id)


def newest_units_value(batches, qty: Decimal) -> tuple[Decimal, Decimal]:
    """Value of the newest ``qty`` units in ``batches``. Returns (value, uncovered qty)."""
    if qty <= 0:
        return ZERO, ZERO
    left = qty
    value = ZERO
    for b in sorted(batches, key=_fifo_key, reverse=True):
        if left <= 0:
            break
        take = min(left, Decimal(b.quantity_initial))
        if take <= 0:
            continue
        if b.quantity_initial:
            value += Decimal(b.value) / Decimal(b.quantity_initial) * take
        left -= take
    return value, max(left, ZERO)


def gl_inventory_balance_before(day: datetime.date):
    agg = (LedgerEntry.objects
           .filter(account__account_number=INVENTORY_ASSET_NUMBER, date__lt=day)
           .aggregate(d=Sum('amount', filter=Q(entry_type='debit')),
                      c=Sum('amount', filter=Q(entry_type='credit')),
                      n=Count('id')))
    if not agg['n']:
        return None
    return (agg['d'] or ZERO) - (agg['c'] or ZERO)


def _item_state(item, batches, day):
    """Per-warehouse quantity and value of one item at start of ``day``."""
    by_wh = defaultdict(list)
    for b in batches:
        by_wh[b.warehouse_id].append(b)
    names = {b.warehouse_id: b.warehouse.name for b in batches}
    on_hand = {wh: sum((Decimal(b.quantity_remaining) for b in bs), ZERO)
               for wh, bs in by_wh.items()}
    oldest_wh = min(batches, key=_fifo_key).warehouse_id if batches else None

    movements = item_movements(item)
    applied_total = ZERO
    after = defaultdict(lambda: ZERO)
    pending_qty = ZERO
    for m in movements:
        wh = m.warehouse.id if m.warehouse is not None else oldest_wh
        if m.warehouse is not None:
            names.setdefault(wh, m.warehouse.name)
        if m.status == APPLIED:
            applied_total += m.quantity
            if m.date >= day:
                after[wh] += m.quantity
        elif m.status == PENDING and m.date < day:
            pending_qty += m.quantity

    rows = []
    for wh in set(on_hand) | set(after):
        qty = on_hand.get(wh, ZERO) - after.get(wh, ZERO)
        existing = [b for b in by_wh.get(wh, []) if b.input_date < day]
        value, uncovered = newest_units_value(existing, qty)
        if qty == 0 and value == 0:
            continue
        rows.append({
            'warehouse_id': wh, 'warehouse_name': names.get(wh, ''),
            'quantity': qty.quantize(QTY), 'value': value.quantize(CENT),
            'uncovered_quantity': uncovered.quantize(QTY),
        })
    rows.sort(key=lambda r: r['warehouse_name'])
    history_gap = sum(on_hand.values(), ZERO) - applied_total
    return rows, history_gap.quantize(QTY), pending_qty.quantize(QTY)


def stock_as_of(day: datetime.date, *, warehouse_id: int | None = None) -> dict:
    """Every physical item's quantity and value at 00:00 WIB on ``day``."""
    batches = defaultdict(list)
    for b in InventoryBatch.objects.select_related('warehouse').order_by('input_date', 'created_at', 'id'):
        batches[b.item_id].append(b)
    items = list(InventoryItem.objects.filter(stocked_items_q(item_ids=set(batches)))
                 .select_related('item_category').order_by('code'))
    first_batch = min((bs[0].input_date for bs in batches.values()), default=None)

    rows = []
    for it in items:
        # An item that has never had a batch has never held stock in CPMS: any
        # sale of it drew nothing. Skipping it is also most of the speed-up.
        if it.id in batches:
            whs, gap, pending = _item_state(it, batches[it.id], day)
        else:
            whs, gap, pending = [], ZERO, ZERO
        if warehouse_id is not None:
            whs = [w for w in whs if w['warehouse_id'] == warehouse_id]
        qty = sum((w['quantity'] for w in whs), ZERO)
        value = sum((w['value'] for w in whs), ZERO)
        rows.append({
            'item_id': it.id, 'code': it.code, 'name': it.name,
            'category': it.item_category.name if it.item_category_id else (it.category or ''),
            'unit': it.unit_small, 'selling_price': it.selling_price,
            'min_stock': it.min_stock, 'is_active': it.is_active, 'is_service': it.is_service,
            'quantity': qty, 'value': value,
            'unit_cost': (value / qty).quantize(CENT) if qty > 0 else None,
            'warehouses': [{'id': w['warehouse_id'], 'name': w['warehouse_name'],
                            'quantity': w['quantity'], 'value': w['value']} for w in whs],
            'history_gap': gap,
            'uncovered_quantity': sum((w['uncovered_quantity'] for w in whs), ZERO),
            'negative': qty < 0,
            'pending_quantity': pending,
        })

    total_value = sum((r['value'] for r in rows), ZERO)
    gl = gl_inventory_balance_before(day)
    return {
        'date': day,
        # Before this, CPMS held no batches: the figures are only the history gaps.
        'first_batch_date': first_batch,
        'rows': rows,
        'total_quantity': sum((r['quantity'] for r in rows), ZERO),
        'total_value': total_value,
        'items_in_stock': sum(1 for r in rows if r['quantity'] > 0),
        'items_with_gap': sum(1 for r in rows if r['history_gap'] != 0),
        'items_flagged': sum(1 for r in rows
                             if r['negative'] or r['uncovered_quantity'] > 0),
        'pending_movements_qty': sum((r['pending_quantity'] for r in rows), ZERO),
        'gl_balance': gl,
        'difference': (total_value - gl) if gl is not None else None,
    }

"""Stock that is free to use, and stock-opname differences awaiting a decision.

Two jobs share this module because they share one number — *how much of an
item a warehouse really has to give*:

* **The sale guard.** A sale takes its stock out of the batches when it is
  saved (``services/sale_stock.py``), so normally the batches *are* what is
  free. The exception is a sale saved before migration 0130 that the journal
  has not drawn yet: its units are still in the batches. A sale may only take

      on hand − those undrawn sales − open opname shortages

  of an item from a warehouse. Open opname *surpluses* are deliberately not
  added: those units have no batch yet, so a sale posted against them would hit
  a FIFO shortfall and post no cost.

* **Opname reconciliation.** Completing an opname writes one
  ``StockReconciliation`` per counted row whose physical quantity differs from
  the book quantity, and **moves the stock at once** (``create_cases``) so the
  batches equal the count. Each case starts booked to the correction account
  5000900; ``set_treatment`` can switch it to COGS 5100000 until the journal run
  posts it (``journal_engine.build_stock_reconciliation_legs``). Only the value
  waits for the journal — never the stock.

  ``open`` cases predate that rule (filed between migrations 0123 and 0134).
  ``resolve`` still applies one; ``supersede_open_cases`` retires them when a
  full count replaces them.

"Book quantity" for the opname is the same free figure, with open differences
from earlier counts folded back in so a discrepancy already on the
reconciliation page is not raised a second time by the next count.
"""
from __future__ import annotations

import datetime
from collections import defaultdict
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from ..models import (
    JAKARTA_TZ,
    InventoryBatch,
    InvoiceItem,
    StockOpnameItem,
    StockReconciliation,
)

ZERO = Decimal('0')
CENT = Decimal('0.01')


class ReconciliationError(Exception):
    """A case cannot be resolved as asked. The message is shown to the operator."""


# ── Quantities ────────────────────────────────────────────────────────────────

def pending_sale_quantities(*, item_ids=None, warehouse_id=None, exclude_invoice_id=None):
    """``{(item_id, warehouse_id): qty}`` sold but not yet taken from the batches.

    Only a sale saved before migration 0130 can be in this state — every later
    one drew its stock on save (``stock_moved_at`` set). So: unposted, not
    voided, not yet moved, with a warehouse. ``excluded`` invoices never move
    stock and invoices without a warehouse cannot, so neither counts. Empty once
    ``manage.py apply_pending_sale_stock --apply`` has run.
    """
    qs = InvoiceItem.objects.filter(
        invoice__posting_status='unposted', invoice__is_voided=False,
        invoice__stock_moved_at__isnull=True,
        invoice__warehouse__isnull=False, item__isnull=False, quantity__gt=0,
    )
    if item_ids is not None:
        qs = qs.filter(item_id__in=item_ids)
    if warehouse_id is not None:
        qs = qs.filter(invoice__warehouse_id=warehouse_id)
    if exclude_invoice_id is not None:
        qs = qs.exclude(invoice_id=exclude_invoice_id)
    rows = qs.values('item_id', 'invoice__warehouse_id').annotate(q=Sum('quantity'))
    return {(r['item_id'], r['invoice__warehouse_id']): r['q'] or ZERO for r in rows}


def open_differences(*, item_ids=None, warehouse_id=None, exclude_case_id=None):
    """``{(item_id, warehouse_id): (shortage, surplus)}`` across open cases, both ≥ 0."""
    qs = StockReconciliation.objects.filter(status=StockReconciliation.STATUS_OPEN)
    if item_ids is not None:
        qs = qs.filter(item_id__in=item_ids)
    if warehouse_id is not None:
        qs = qs.filter(warehouse_id=warehouse_id)
    if exclude_case_id is not None:
        qs = qs.exclude(pk=exclude_case_id)
    out = defaultdict(lambda: [ZERO, ZERO])
    for item_id, wh_id, diff in qs.values_list('item_id', 'warehouse_id', 'difference'):
        if diff < 0:
            out[(item_id, wh_id)][0] += -diff
        else:
            out[(item_id, wh_id)][1] += diff
    return {k: tuple(v) for k, v in out.items()}


def committed_quantities(*, item_ids=None, warehouse_id=None):
    """``{(item_id, warehouse_id): (pending_sales, open_shortage)}`` — what is
    still in the batches but already spoken for. ``on_hand`` minus both is
    ``free_quantity``; this is the bulk form the stock pages read, so the
    quantity they show is the one the sale guard enforces.
    """
    out = defaultdict(lambda: [ZERO, ZERO])
    for key, qty in pending_sale_quantities(item_ids=item_ids,
                                            warehouse_id=warehouse_id).items():
        out[key][0] += qty
    for key, (short, _surplus) in open_differences(item_ids=item_ids,
                                                  warehouse_id=warehouse_id).items():
        out[key][1] += short
    return {k: tuple(v) for k, v in out.items()}


def _on_hand(item_id, warehouse_id, *, lock):
    """Batch quantity on hand. ``lock`` takes the batch rows FOR UPDATE so two
    sales of the last unit serialise here instead of both passing the check."""
    qs = InventoryBatch.objects.filter(item_id=item_id, warehouse_id=warehouse_id,
                                       quantity_remaining__gt=0)
    if lock:
        return sum((b.quantity_remaining for b in qs.select_for_update()), ZERO)
    return qs.aggregate(t=Sum('quantity_remaining'))['t'] or ZERO


def free_quantity(item_id, warehouse_id, *, lock=False, exclude_invoice_id=None,
                  exclude_case_id=None):
    """What a new draw on this item × warehouse may take without starving one
    already promised (an unposted sale, or an open opname shortage)."""
    on_hand = _on_hand(item_id, warehouse_id, lock=lock)
    pending = pending_sale_quantities(item_ids=[item_id], warehouse_id=warehouse_id,
                                      exclude_invoice_id=exclude_invoice_id)
    shortage, _ = open_differences(item_ids=[item_id], warehouse_id=warehouse_id,
                                   exclude_case_id=exclude_case_id).get(
        (item_id, warehouse_id), (ZERO, ZERO))
    return on_hand - pending.get((item_id, warehouse_id), ZERO) - shortage


def book_quantities(warehouse_id):
    """``{item_id: qty}`` an opname count of ``warehouse_id`` should find.

    On hand, minus pre-0130 sales the journal has not drawn yet (they have left
    the shelf but not the batches), plus the net of differences still open on
    the reconciliation page (they are already known and must not be reported
    again).
    """
    from ..views.inventory_page import stock_valuation_by_item  # lazy: views import services
    book = {iid: v['qty_on_hand'] for iid, v in
            stock_valuation_by_item(warehouse_id=warehouse_id).items()}
    for (iid, _wh), qty in pending_sale_quantities(warehouse_id=warehouse_id).items():
        book[iid] = book.get(iid, ZERO) - qty
    for (iid, _wh), (short, surplus) in open_differences(warehouse_id=warehouse_id).items():
        book[iid] = book.get(iid, ZERO) - short + surplus
    return book


# ── The sale guard ────────────────────────────────────────────────────────────

def _fmt(qty):
    q = Decimal(qty).normalize()
    return f'{q:f}'


def sale_stock_errors(lines, items_by_id, warehouse_id, *, credit=None,
                      exclude_invoice_id=None):
    """Why this sale cannot be taken from stock, as a list of messages (empty = OK).

    ``lines`` are the request's line dicts (``item_id``, ``quantity``). Service
    lines and free-text lines are not stock. ``credit`` is ``{item_id: qty}`` the
    caller is giving back first — an edit restocks the old lines' units before
    drawing the new ones. Must run inside the caller's
    transaction: the batch rows stay locked until it commits.
    """
    wanted = defaultdict(lambda: ZERO)
    for line in lines:
        item_id = line.get('item_id')
        if not item_id:
            continue
        item = items_by_id.get(item_id)
        if item is None or item.is_service:
            continue
        qty = Decimal(str(line.get('quantity') or 0))
        if qty > 0:
            wanted[item_id] += qty
    if not wanted:
        return []
    if not warehouse_id:
        names = ', '.join(items_by_id[i].name for i in wanted)
        return [f'Pilih gudang: faktur ini menjual barang fisik ({names}), '
                'dan stoknya harus diambil dari gudang tertentu.']

    credit = credit or {}
    errors = []
    for item_id in sorted(wanted):
        item = items_by_id[item_id]
        free = free_quantity(item_id, warehouse_id, lock=True,
                             exclude_invoice_id=exclude_invoice_id)
        free += credit.get(item_id, ZERO)
        if wanted[item_id] > free:
            errors.append(
                f'Stok tidak cukup: [{item.code}] {item.name} diminta '
                f'{_fmt(wanted[item_id])} {item.unit_small}, tersedia '
                f'{_fmt(max(free, ZERO))} {item.unit_small}.'
            )
    return errors


# ── Opname → cases ────────────────────────────────────────────────────────────

def _as_date(value):
    if isinstance(value, datetime.date):
        return value
    return datetime.date.fromisoformat(str(value)[:10])


def create_cases(session, actor=None, *, book=None):
    """One case per counted row of ``session`` whose count differs — applied.

    The stock moves here, inside the caller's transaction: a shortage is
    FIFO-deducted, a surplus becomes a batch. The case is born ``resolved``
    with ``DEFAULT_TREATMENT`` and dated on the count (``session.date``, never
    later than today), which is also its journal date.

    ``book`` — ``{item_id: Decimal}`` — overrides ``StockOpnameItem.system_qty``,
    which is an unsigned integer and cannot hold 622.5 grams or a negative
    book. The baseline import passes it; the page does not.

    Idempotent: a row that already has a case is skipped. Returns the new cases.
    """
    day = min(_as_date(session.date), timezone.now().astimezone(JAKARTA_TZ).date())
    created = []
    rows = (StockOpnameItem.objects
            .filter(session=session)
            .select_related('warehouse', 'item')
            .exclude(reconciliation__isnull=False)
            .order_by('id'))
    for row in rows:
        physical = Decimal(row.shelf1_qty + row.shelf2_qty)
        if book is not None and row.item_id in book:
            system = Decimal(book[row.item_id])
        else:
            system = Decimal(row.system_qty)
        diff = physical - system
        if diff == 0:
            continue
        case = StockReconciliation.objects.create(
            session=session, opname_item=row, item_id=row.item_id,
            warehouse_id=row.warehouse_id, system_qty=system,
            physical_qty=physical, difference=diff,
            branch=row.warehouse.branch,
        )
        created.append(_apply(case, actor, day))
    return created


def _apply(case, actor, day):
    """Move the stock for a fresh case and book it to the default account."""
    from ..views.inventory_page import _fifo_deduct  # lazy: views import services

    item, qty = case.item, case.quantity
    note = ''
    if case.is_shortage:
        shortfall, cost = _fifo_deduct(item.id, case.warehouse_id, qty)
        moved = qty - shortfall
        case.value = Decimal(cost).quantize(CENT)
        case.unit_cost = (Decimal(cost) / moved).quantize(Decimal('0.0001')) if moved else ZERO
        if shortfall > 0:
            # The book said more than the batches hold (a sale saved before
            # real-time stock still waiting, or a history gap). Take what is there.
            note = (f'{_fmt(shortfall)} {item.unit_small} tidak ada di batch; '
                    f'yang dipotong {_fmt(moved)}.')
    else:
        unit = latest_purchase_unit_cost(item.id)
        value = (unit * qty).quantize(CENT)
        case.batch = InventoryBatch.objects.create(
            item=item, warehouse=case.warehouse, input_date=day,
            quantity_initial=qty, quantity_remaining=qty, value=value,
            created_by=actor,
        )
        case.value, case.unit_cost = value, unit

    case.treatment = StockReconciliation.DEFAULT_TREATMENT
    case.status = StockReconciliation.STATUS_RESOLVED
    case.adjustment_date = day
    case.resolution_notes = note
    case.resolved_by = actor
    case.resolved_at = timezone.now()
    case.posting_status = 'unposted' if case.value > 0 else 'posted'
    case.save()
    return case


def can_change_treatment(case):
    """True while the account can still be switched: applied, not journalled."""
    return (case.status == StockReconciliation.STATUS_RESOLVED
            and (case.posting_status != 'posted' or case.value <= 0))


def set_treatment(case, treatment, actor, *, notes=None):
    """Pick the account for a case. Never moves stock.

    An ``open`` (pre-0134) case is applied by ``resolve`` instead. A case the
    journal has posted is refused — fix that with a correction journal.
    """
    if treatment not in StockReconciliation.TREATMENT_ACCOUNTS:
        raise ReconciliationError(f'Perlakuan tidak dikenal: "{treatment}".')
    if case.status == StockReconciliation.STATUS_OPEN:
        return resolve(case, treatment, actor, notes=notes or '')
    with transaction.atomic():
        case = (StockReconciliation.objects.select_for_update()
                .select_related('item', 'warehouse').get(pk=case.pk))
        if case.status == StockReconciliation.STATUS_SUPERSEDED:
            raise ReconciliationError(
                f'Kasus #{case.pk} digantikan opname yang lebih baru dan tidak dijurnal.')
        if not can_change_treatment(case):
            raise ReconciliationError(
                f'[{case.item.code}] {case.item.name}: sudah dijurnal. '
                'Ubah dengan jurnal koreksi, bukan di sini.')
        case.treatment = treatment
        if notes:
            case.resolution_notes = notes.strip()
        case.save(update_fields=['treatment', 'resolution_notes'])
    return case


def supersede_open_cases(session, *, warehouse_id):
    """Retire open (pre-0134) cases of ``warehouse_id`` that ``session`` replaces.

    They moved no stock; a full count measured against the batches already
    contains whatever they recorded. Returns the ids.
    """
    qs = StockReconciliation.objects.filter(status=StockReconciliation.STATUS_OPEN,
                                            warehouse_id=warehouse_id)
    ids = list(qs.values_list('id', flat=True))
    qs.update(status=StockReconciliation.STATUS_SUPERSEDED, posting_status='posted',
              resolved_at=timezone.now(),
              resolution_notes=f'Digantikan opname #{session.pk} ({session.date}).')
    return ids


# ── Resolution ────────────────────────────────────────────────────────────────

def latest_purchase_unit_cost(item_id):
    """Unit cost of the item's most recent purchase, or 0 when it was never bought.

    Read from the batch a purchase created — ``value`` is the batch total and
    ``quantity_initial`` is in the small unit, so this is the cost per small unit
    whatever unit the purchase was keyed in. Any warehouse: cost is a property
    of the item.
    """
    batch = (InventoryBatch.objects
             .filter(item_id=item_id, purchase_invoice__isnull=False,
                     purchase_invoice__is_voided=False, quantity_initial__gt=0)
             .order_by('-input_date', '-created_at', '-id')
             .first())
    if batch is None:
        return ZERO
    return (batch.value / batch.quantity_initial).quantize(Decimal('0.0001'))


def resolve(case, treatment, actor, *, notes=''):
    """Apply ``treatment`` to one open case: move the stock, capture the value.

    Shortage — FIFO-deducts the missing units; the cost drawn is the value.
    Refused when the units are no longer free (sold, or issued, since the count).
    Surplus — puts the extra units on the shelf as a new batch valued at the
    latest purchase unit cost.

    The journal is not written here: the case becomes an unposted document and
    the next journal run posts it on ``adjustment_date``. A case worth nothing
    is born 'posted' — there is nothing to journal.
    """
    from ..views.inventory_page import _fifo_deduct  # lazy: views import services

    if treatment not in StockReconciliation.TREATMENT_ACCOUNTS:
        raise ReconciliationError(f'Perlakuan tidak dikenal: "{treatment}".')

    with transaction.atomic():
        case = (StockReconciliation.objects.select_for_update()
                .select_related('item', 'warehouse').get(pk=case.pk))
        if case.status != StockReconciliation.STATUS_OPEN:
            raise ReconciliationError(f'Kasus #{case.pk} sudah diputuskan.')

        item, qty = case.item, case.quantity
        today = timezone.now().date()
        if case.is_shortage:
            free = free_quantity(item.id, case.warehouse_id, lock=True,
                                 exclude_case_id=case.pk)
            if free < qty:
                raise ReconciliationError(
                    f'[{item.code}] {item.name}: susut {_fmt(qty)} {item.unit_small}, '
                    f'tetapi stok yang bebas di {case.warehouse.name} tinggal '
                    f'{_fmt(max(free, ZERO))}. Stok sudah terpakai sejak dihitung — '
                    'periksa kartu stok lalu hitung ulang barang ini.'
                )
            shortfall, cost = _fifo_deduct(item.id, case.warehouse_id, qty)
            if shortfall > 0:
                raise ReconciliationError(
                    f'[{item.code}] {item.name}: batch berubah saat diproses, coba lagi.')
            case.value = Decimal(cost).quantize(CENT)
            case.unit_cost = (cost / qty).quantize(Decimal('0.0001')) if qty else ZERO
        else:
            unit = latest_purchase_unit_cost(item.id)
            value = (unit * qty).quantize(CENT)
            case.batch = InventoryBatch.objects.create(
                item=item, warehouse=case.warehouse, input_date=today,
                quantity_initial=qty, quantity_remaining=qty, value=value,
                created_by=actor,
            )
            case.value, case.unit_cost = value, unit

        case.treatment = treatment
        case.status = StockReconciliation.STATUS_RESOLVED
        case.adjustment_date = today
        case.resolution_notes = (notes or '').strip()
        case.resolved_by = actor
        case.resolved_at = timezone.now()
        case.posting_status = 'unposted' if case.value > 0 else 'posted'
        case.save()
    return case

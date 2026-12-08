"""Real-time stock for sales and returns.

A sale takes its physical lines out of the batches **the moment it is saved**; a
return puts its restocked lines back the moment it is saved. Journal posting
plays no part in it. The journal is run monthly while stock is counted daily, so
stock that waited for the run was wrong for weeks at a time — every opname
found units on the shelf that the system still showed in the batches.

The cost does not wait either. FIFO cost is a result of the draw (which batches
it hit), so it is captured at the draw and stored on the line —
``InvoiceItem.cogs`` / ``SalesReturnItem.cogs_reversed`` — and the journal run
books exactly that figure. That also makes invoice COGS deterministic in the
journal preview: it is read, not estimated.

Older documents
---------------
Invoices and returns saved before migration 0130 carry ``stock_moved_at = NULL``.

* Already **posted**: their stock moved when the journal posted them
  (``Invoice.stock_is_out``). Their per-line cost was never stored; voiding or
  editing one restocks and reverses the cost the restock reports, as before.
* Still **unposted**: they have not moved stock. The journal run draws them at
  posting, as it always did, and records the cost on the line while it is at
  it. ``manage.py apply_pending_sale_stock`` draws them now instead.

``excluded`` invoices (iPos history, sales booked by hand) never move stock.
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from django.utils import timezone

from ..models import EXCLUDED

ZERO = Decimal('0')
CENT = Decimal('0.01')


def _q(value) -> Decimal:
    """To the cent, half up — the rounding ``build_invoice_legs`` books with, so
    a stored line cost and the ledger row written from it are the same number."""
    return Decimal(value or 0).quantize(CENT, rounding=ROUND_HALF_UP)


def is_stock_line(line) -> bool:
    """A line that draws on a batch: a physical item, a positive quantity."""
    return line.item_id is not None and not line.item.is_service and line.quantity > 0


# ── Sales ─────────────────────────────────────────────────────────────────────

def apply_invoice_stock(invoice, *, redraw: bool = False) -> bool:
    """Take this invoice's physical lines out of its warehouse now.

    Stores each line's FIFO cost and any shortfall, stamps ``stock_moved_at``,
    and returns True. Returns False, moving nothing, for an invoice that must
    not move stock now: excluded, voided, already moved, or an old invoice the
    journal already drew when it posted it.

    ``redraw`` is for an edit that has just given the old lines' units back
    (``restock_invoice_lines``): the current lines are drawn whatever the
    invoice's history says. Excluded and voided invoices still never draw.

    Run it inside the caller's transaction, after the lines are written. The
    sale guard (``stock_reconciliation.sale_stock_errors``) has already locked
    the batch rows in the same transaction, so the stock it promised is the
    stock taken here.
    """
    from ..views.inventory_page import _fifo_deduct  # lazy: views import services

    if invoice.is_voided or invoice.posting_status == EXCLUDED:
        return False
    if not redraw and (invoice.stock_moved_at is not None
                       or invoice.posting_status == 'posted'):
        return False

    for line in invoice.items.select_related('item'):
        if not is_stock_line(line) or not invoice.warehouse_id:
            # No warehouse: nothing to draw from. The journal still warns about
            # the line (build_invoice_legs) and the kartu stok lists it as
            # not deducted. A redraw onto no warehouse must not keep the cost
            # an earlier draw stored.
            if line.cogs or line.stock_shortfall:
                line.cogs = ZERO
                line.stock_shortfall = ZERO
                line.save(update_fields=['cogs', 'stock_shortfall'])
            continue
        shortfall, cost = _fifo_deduct(line.item_id, invoice.warehouse_id, line.quantity)
        line.cogs = _q(cost)
        line.stock_shortfall = shortfall
        line.save(update_fields=['cogs', 'stock_shortfall'])

    invoice.stock_moved_at = timezone.now()
    invoice.save(update_fields=['stock_moved_at'])
    return True


def restock_invoice_lines(lines, warehouse_id, *, moved: bool) -> dict:
    """Give the units of ``lines`` back to ``warehouse_id``, newest batch first.

    ``moved`` says the lines were drawn on save, so their stored shortfall is
    known: units the warehouse never supplied are not "returned". An old posted
    invoice has no stored shortfall and restocks its full quantity, capped at
    each batch's original size, as the journal's own reversal always did.

    Returns ``{line.pk: cost restored}``. Only an old posted invoice needs that
    figure (it has no stored cost to reverse); a moved line reverses its stored
    ``cogs``, which is exactly what the journal booked.
    """
    from ..views.inventory_page import _fifo_restock  # lazy: views import services

    costs = {}
    if not warehouse_id:
        return costs
    for line in lines:
        if not is_stock_line(line):
            continue
        qty = line.quantity - (line.stock_shortfall if moved else ZERO)
        if qty <= 0:
            continue
        costs[line.pk] = _q(_fifo_restock(line.item_id, warehouse_id, qty))
    return costs


def cogs_to_reverse(lines, restocked: dict, *, moved: bool) -> list:
    """``[(item, cost)]`` the journal reversal of ``lines`` should credit back.

    A line drawn on save reverses its stored cost — the figure the journal
    booked. An old posted line reverses what its restock reported, the only
    figure there is for it.
    """
    out = []
    for line in lines:
        if not is_stock_line(line):
            continue
        cost = _q(line.cogs) if moved else restocked.get(line.pk, ZERO)
        if cost > 0:
            out.append((line.item, cost))
    return out


# ── Returns ───────────────────────────────────────────────────────────────────

def return_warehouse_id(sales_return):
    return sales_return.warehouse_id or sales_return.invoice.warehouse_id


def _restocked_lines(sales_return):
    return [
        it for it in sales_return.items.select_related('item')
        if it.restock and it.item_id is not None and not it.item.is_service
        and it.quantity > 0
    ]


def apply_return_stock(sales_return) -> bool:
    """Put this return's restocked lines back into the batches now.

    Only once the sale's own units have left the batches: restocking against an
    old sale the journal has not drawn yet would count the same units twice, so
    such a return keeps the old behaviour and restocks when the journal posts
    it. Stores each line's restored cost in ``cogs_reversed``.
    """
    from ..views.inventory_page import _fifo_restock  # lazy: views import services

    if (sales_return.stock_moved_at is not None or sales_return.is_voided
            or sales_return.posting_status == 'posted'
            or not sales_return.invoice.stock_is_out):
        return False

    warehouse_id = return_warehouse_id(sales_return)
    if warehouse_id:
        for it in _restocked_lines(sales_return):
            it.cogs_reversed = _q(_fifo_restock(it.item_id, warehouse_id, it.quantity))
            it.save(update_fields=['cogs_reversed'])

    sales_return.stock_moved_at = timezone.now()
    sales_return.save(update_fields=['stock_moved_at'])
    return True


def take_back_return_stock(sales_return) -> None:
    """A voided return: its restocked units never really came back, so draw them
    out again — whether the restock happened on save or at posting."""
    from ..views.inventory_page import _fifo_deduct  # lazy: views import services

    if not sales_return.stock_is_back:
        return
    warehouse_id = return_warehouse_id(sales_return)
    if not warehouse_id:
        return
    for it in _restocked_lines(sales_return):
        _fifo_deduct(it.item_id, warehouse_id, it.quantity)

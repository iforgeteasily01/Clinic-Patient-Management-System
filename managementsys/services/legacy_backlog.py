"""Legacy backlog: documents saved before real-time stock that still wait.

Two jobs that must both be done before a stock count can be trusted as the
new baseline (migration 0134), shared with the commands that run them alone:

* ``exclude_ipos_targets`` — unposted ``IPOS-*`` imports with no ledger rows,
  which ``exclude_ipos_invoices --apply`` flips to ``excluded``.
* ``apply_pending_backlog`` — ``apply_pending_sale_stock``: draw every legacy
  unposted sale (and restock every legacy return) now.
"""
from collections import Counter
from decimal import Decimal

from django.db.models import Exists, OuterRef, Sum

from ..accounting_checks import IMPORTED_INVOICE_PREFIX
from ..models import EXCLUDED, Invoice, InvoiceItem, LedgerEntry, SalesReturn
from .sale_stock import apply_invoice_stock, apply_return_stock

PREFIX = f'{IMPORTED_INVOICE_PREFIX}-'
ZERO = Decimal('0')


def exclude_ipos_targets():
    """Unposted ``IPOS-*`` invoices with no ledger rows — safe to exclude."""
    has_ledger = Exists(LedgerEntry.objects.filter(invoice=OuterRef('pk')))
    return (Invoice.objects.filter(invoice_number__startswith=PREFIX,
                                   posting_status='unposted')
            .annotate(_l=has_ledger).filter(_l=False))


def exclude_ipos(ids=None):
    """Flip the targets to ``excluded``. Returns how many changed.

    Re-states ``posting_status='unposted'`` in the UPDATE so a row a journal
    commit posted in the meantime is not flipped.
    """
    if ids is None:
        ids = list(exclude_ipos_targets().values_list('id', flat=True))
    return (Invoice.objects.filter(id__in=ids, posting_status='unposted')
            .update(posting_status=EXCLUDED))


def apply_pending_backlog():
    """Move legacy (pre-0130) unposted sales and returns now, oldest first.

    The body of ``manage.py apply_pending_sale_stock`` (see its docstring),
    shared with migration 0134. Runs in the caller's transaction. Returns the
    report dict the command prints.
    """
    waiting = (Invoice.objects
               .filter(posting_status='unposted', is_voided=False,
                       stock_moved_at__isnull=True))
    ipos = waiting.filter(invoice_number__startswith=PREFIX)
    ipos_count = ipos.count()

    candidates = list(
        waiting.exclude(invoice_number__startswith=PREFIX)
        .exclude(posting_status=EXCLUDED)
        .select_related('warehouse')
        .order_by('datetime', 'id')
    )

    no_warehouse = []
    invoices = []
    for inv in candidates:
        physical = inv.items.filter(item__is_service=False, quantity__gt=0).exists()
        if physical and inv.warehouse_id is None:
            no_warehouse.append(inv)
        else:
            invoices.append(inv)

    returns = list(
        SalesReturn.objects
        .filter(posting_status='unposted', is_voided=False, stock_moved_at__isnull=True)
        .select_related('invoice')
        .order_by('datetime', 'id')
    )

    # One chronological pass, sales and returns interleaved, so each draw
    # sees the batches as they stood at its own time.
    events = [(inv.datetime, 0, inv.id, 'invoice', inv) for inv in invoices]
    events += [(r.datetime, 1, r.id, 'return', r) for r in returns]
    events.sort(key=lambda e: e[:3])

    moved_invoice_ids = []
    moved_returns = 0
    waiting_returns = 0
    for _dt, _order, _pk, kind, obj in events:
        if kind == 'invoice':
            if apply_invoice_stock(obj):
                moved_invoice_ids.append(obj.id)
        else:
            obj.invoice.refresh_from_db()
            if apply_return_stock(obj):
                moved_returns += 1
            else:
                waiting_returns += 1

    lines = InvoiceItem.objects.filter(invoice_id__in=moved_invoice_ids,
                                       item__is_service=False, quantity__gt=0)
    agg = lines.aggregate(qty=Sum('quantity'), cost=Sum('cogs'))
    shortfalls = list(
        lines.filter(stock_shortfall__gt=0)
        .select_related('invoice__warehouse', 'item')
        .order_by('invoice__datetime', 'id')
    )
    zero_cost = lines.filter(cogs=0, stock_shortfall=0).count()

    return {
        'invoices': len(moved_invoice_ids),
        'lines': lines.count(),
        'qty': agg['qty'] or ZERO,
        'cost': agg['cost'] or ZERO,
        'shortfalls': shortfalls,
        'zero_cost_lines': zero_cost,
        'returns': moved_returns,
        'returns_waiting': waiting_returns,
        'ipos_unposted': ipos_count,
        'no_warehouse': no_warehouse,
        'by_warehouse': Counter(
            (sf.invoice.warehouse.name if sf.invoice.warehouse_id else '-')
            for sf in shortfalls),
    }


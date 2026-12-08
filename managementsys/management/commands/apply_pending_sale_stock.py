"""Draw the stock of sales (and restock returns) saved before real-time stock.

WHY
---
Since migration 0130 a sale takes its units out of the batches when it is saved,
and a return puts its units back when it is saved. Documents saved *before* 0130
and not journalled yet still have their stock waiting for the journal run — and
the journal runs monthly. Until they move, stock pages show those units as
"terjual, stok belum dipotong" and an opname count disagrees with the batches.

This command moves them now, the same way a new sale or return would, oldest
first so FIFO draws from the batches a sale at that time would have hit. Each
line keeps the FIFO cost it drew; the journal run later books exactly that.

WHAT IT TOUCHES
---------------
* **Invoices** — ``unposted``, not voided, ``stock_moved_at`` NULL.
* **Returns** — ``unposted``, not voided, ``stock_moved_at`` NULL, against a
  sale whose stock is out (after this run, almost all of them).

Never touched:

* ``excluded`` invoices — never move stock.
* ``IPOS-*`` invoices still ``unposted``: iPos history must not draw CPMS
  stock. They are counted and reported; run ``exclude_ipos_invoices --apply``
  first, which is the real fix for them.
* An invoice with physical lines but **no warehouse**: there is nothing to draw
  from, and stamping it would stop it ever drawing if a warehouse is filled in
  later. Reported and left as it is.

Everything happens in one transaction. Without ``--apply`` it is rolled back at
the end, so the dry run reports what actually happened, shortfalls included,
not what was planned. ``--apply`` commits it and writes one ``AuditLog`` row.

    python manage.py apply_pending_sale_stock           # dry run
    python manage.py apply_pending_sale_stock --apply
"""
from collections import Counter
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Sum

from managementsys.accounting_checks import IMPORTED_INVOICE_PREFIX
from managementsys.models import EXCLUDED, AuditLog, Invoice, InvoiceItem, SalesReturn
from managementsys.services.sale_stock import apply_invoice_stock, apply_return_stock

PREFIX = f'{IMPORTED_INVOICE_PREFIX}-'
ZERO = Decimal('0')


class _DryRun(Exception):
    """Raised to roll the dry run back after it has done its work."""


class Command(BaseCommand):
    help = 'Move the stock of unposted sales/returns saved before real-time stock (0130).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true',
                            help='Commit. Without it everything is rolled back.')
        parser.add_argument('--show', type=int, default=30,
                            help='How many shortfall lines to list (default 30).')

    def handle(self, *args, apply=False, show=30, **opts):
        report = {}
        try:
            with transaction.atomic():
                report = self._run()
                if not apply:
                    raise _DryRun
                AuditLog.objects.create(
                    action='UPDATE', entity_type='InventoryBatch', entity_id='',
                    description=(
                        f'Stok real-time: {report["invoices"]} faktur lama dipotong '
                        f'({report["lines"]} baris, HPP Rp{report["cost"]:,.2f}), '
                        f'{report["returns"]} retur dikembalikan ke stok'
                    ),
                    metadata={'repair': 'apply_pending_sale_stock',
                              'invoices': report['invoices'], 'lines': report['lines'],
                              'cost': str(report['cost']), 'returns': report['returns'],
                              'shortfall_lines': len(report['shortfalls'])},
                )
        except _DryRun:
            pass

        self._print(report, apply, show)

    # ── the work ─────────────────────────────────────────────────────────────

    def _run(self):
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

    # ── the report ───────────────────────────────────────────────────────────

    def _print(self, r, apply, show):
        w = self.stdout.write
        w(self.style.MIGRATE_HEADING(
            'APPLIED' if apply else 'DRY RUN — nothing was saved (add --apply to commit)'))
        w(f'  Invoices drawn now:          {r["invoices"]}')
        w(f'  Physical lines drawn:        {r["lines"]}  (qty {r["qty"]:f})')
        w(f'  FIFO cost captured:          Rp {r["cost"]:,.2f}')
        w(f'  Lines drawn at zero cost:    {r["zero_cost_lines"]}  (zero-value batches)')
        w(f'  Returns restocked now:       {r["returns"]}')
        if r['returns_waiting']:
            w(f'  Returns left for the journal: {r["returns_waiting"]}  (their sale has not moved stock)')

        if r['shortfalls']:
            w(self.style.WARNING(
                f'\n  {len(r["shortfalls"])} line(s) wanted more than the warehouse held. '
                'The missing units were not drawn and carry no cost; the journal will '
                'warn about each. Usually a sign of stock-in that was never recorded.'))
            for sf in r['shortfalls'][:show]:
                w(f'    {sf.invoice.invoice_number:<22} {sf.invoice.datetime:%Y-%m-%d}  '
                  f'[{sf.item.code}] {sf.item.name[:40]:<40} sold {sf.quantity:f}, '
                  f'short {sf.stock_shortfall:f}')
            if len(r['shortfalls']) > show:
                w(f'    … {len(r["shortfalls"]) - show} more (--show N)')

        if r['no_warehouse']:
            w(self.style.WARNING(
                f'\n  {len(r["no_warehouse"])} invoice(s) sell physical items with no '
                'warehouse — skipped, nothing to draw from:'))
            for inv in r['no_warehouse'][:show]:
                w(f'    {inv.invoice_number:<22} {inv.datetime:%Y-%m-%d}')

        if r['ipos_unposted']:
            w(self.style.ERROR(
                f'\n  {r["ipos_unposted"]} IPOS-* invoice(s) are still unposted. They were '
                'NOT touched (iPos history must not draw CPMS stock), but the journal run '
                'would still post them and draw stock. Run '
                '`manage.py exclude_ipos_invoices --apply` first.'))

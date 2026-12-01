"""Mark imported iPos invoices ``posting_status='excluded'``.

WHY
---
iPos history (``IPOS-*``, 2024-03 → 2026-06-18) is kept out of the GL by policy:
it predates CPMS accounting, and in the 2026-06-05…18 parallel run it overlaps
CPMS-native sales. Until now that policy lived only in ``accounting_checks`` and
the repair commands. The rows themselves were ``'unposted'``, which meant:

* **the journal sweep would post them.** ``journal_sweep._gather_events``
  selects every ``'unposted'`` invoice up to ``date_to``; it never looked at the
  prefix. A run without ``date_from`` (the unattended ``/journal/run/`` default)
  or with ``date_from`` on or before 2026-06-18 journals iPos sales and draws
  real CPMS stock for them. The 2026-08-06 run did exactly that to 253 of them.
* the admin dashboard counted all ~25k as *Faktur Tertunda* — a backlog nobody
  was ever going to clear.

``'excluded'`` (migration 0119) is the state built for this: still a sale in
every report, the CRM and the patient's record, never journaled, no void/edit
memo, returns refused.

WHAT IT TOUCHES
---------------
Only ``IPOS-*`` invoices that are ``'unposted'`` **and have no ledger rows**.

* ``'posted'`` ones are left alone and listed — they already hit the GL and
  need a reversal decided by a human, not a status flip that would hide it.
* An ``'unposted'`` one that nevertheless carries ``LedgerEntry`` rows is an
  inconsistency; excluding it would bury it, so it is listed and skipped.
* Voided ones are included: excluded is accurate for them too, and it keeps the
  rule simple ("every iPos invoice not in the GL is excluded").

Concurrency: the update is one ``UPDATE … WHERE posting_status='unposted'``,
which PostgreSQL re-evaluates per row under its row lock, so a row a journal
commit posts mid-run is not flipped. A draft preview that already staged an
iPos invoice is caught at commit by ``journal_preview.ExcludedDocumentError``.

Independent of ``void_ipos_duplicate_invoices`` — that one selects on
``is_voided`` and works the same before or after this.

Reversible: ``Invoice.objects.filter(invoice_number__startswith='IPOS-',
posting_status='excluded').update(posting_status='unposted')``.

    python manage.py exclude_ipos_invoices           # dry run
    python manage.py exclude_ipos_invoices --apply
"""
from collections import Counter

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Exists, Min, Max, OuterRef, Sum

from managementsys.accounting_checks import IMPORTED_INVOICE_PREFIX
from managementsys.models import EXCLUDED, AuditLog, Invoice, LedgerEntry

PREFIX = f'{IMPORTED_INVOICE_PREFIX}-'


class Command(BaseCommand):
    help = "Set posting_status='excluded' on unposted IPOS-* invoices."

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true',
                            help='Commit. Without it nothing is written.')
        parser.add_argument('--limit', type=int, default=20,
                            help='List at most N problem invoices per section (0 = all).')

    def handle(self, *args, **opts):
        w = self.stdout.write
        w(self.style.MIGRATE_HEADING(
            'Exclude iPos invoices from the journal'
            + ('' if opts['apply'] else '  -  DRY RUN')))

        imported = Invoice.objects.filter(invoice_number__startswith=PREFIX)
        has_ledger = Exists(LedgerEntry.objects.filter(invoice=OuterRef('pk')))

        w('')
        w('  Before:')
        for status, n in sorted(Counter(imported.values_list('posting_status', flat=True)).items()):
            w(f'    {status:<10} {n:>7,}')

        posted = imported.filter(posting_status='posted').order_by('datetime')
        inconsistent = (imported.filter(posting_status='unposted')
                        .annotate(_l=has_ledger).filter(_l=True).order_by('datetime'))
        self._list(w, 'Left alone - already posted to the GL (needs a reversal, not this)',
                   posted, opts['limit'])
        self._list(w, 'Skipped - unposted but carrying ledger rows (inconsistent, check by hand)',
                   inconsistent, opts['limit'])

        targets = (imported.filter(posting_status='unposted')
                   .annotate(_l=has_ledger).filter(_l=False))
        agg = targets.aggregate(n_first=Min('datetime'), n_last=Max('datetime'),
                                total=Sum('grand_total'))
        count = targets.count()
        w('')
        w(f'  To exclude: {count:,} invoices'
          + (f', {agg["n_first"]:%Y-%m-%d} -> {agg["n_last"]:%Y-%m-%d}, '
             f'Rp {agg["total"]:,.0f}' if count else ''))

        if not count:
            w(self.style.SUCCESS('\nNothing to do.'))
            return
        if not opts['apply']:
            w(self.style.WARNING('\nDRY RUN - nothing was written. Re-run with --apply.'))
            return

        with transaction.atomic():
            ids = list(targets.values_list('id', flat=True))
            # Re-states the status in the WHERE so a row posted since the
            # SELECT above is not flipped (see module docstring).
            updated = (Invoice.objects
                       .filter(id__in=ids, posting_status='unposted')
                       .update(posting_status=EXCLUDED))
            AuditLog.objects.create(
                action='UPDATE',
                entity_type='Invoice',
                entity_id='',
                description=(
                    f'{updated:,} faktur impor iPos ({PREFIX}*) ditandai dikecualikan '
                    f'dari jurnal (posting_status=excluded) - exclude_ipos_invoices'),
                metadata={
                    'command': 'exclude_ipos_invoices',
                    'updated': updated,
                    'first': agg['n_first'].isoformat(),
                    'last': agg['n_last'].isoformat(),
                    'total': str(agg['total']),
                },
            )
        w(self.style.SUCCESS(f'\nCommitted: {updated:,} invoices now excluded.'))

    def _list(self, w, title, qs, limit):
        n = qs.count()
        if not n:
            return
        w('')
        w(self.style.WARNING(f'  {title}: {n:,}'))
        for inv in (qs[:limit] if limit else qs):
            w(f'    {inv.invoice_number:<28} {inv.datetime:%Y-%m-%d} '
              f'Rp {inv.grand_total:>14,.0f}  {inv.posting_status}')
        if limit and n > limit:
            w(f'    ... {n - limit:,} more (--limit 0 lists all)')

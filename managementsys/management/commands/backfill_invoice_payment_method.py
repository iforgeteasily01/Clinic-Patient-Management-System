"""Fill in ``Invoice.payment_method`` where the payment account names exactly one.

WHY
---
Sales keyed between June and August 2026 carry ``payment_account`` but no
``payment_method``, so the sales report could not say how they were paid.
The account settles the question only when exactly one ``PaymentMethod`` is
linked to it. On 2026-12-15 that was *Cash* (5 invoices). *Bank BCA* backs
Transfer / Debit / Kredit BCA and *Bank Mandiri* backs QRIS / Debit / Kredit
Mandiri, so those invoices are **listed and left alone**. Picking one would
put a guess into the figures the drawer is reconciled against. The report
labels them *<account> (metode tidak tercatat)* instead
(``sales_report.payment_label``).

WHAT IT TOUCHES
---------------
Only invoices with no payment method, a payment account, no split tenders
(``InvoicePayment`` rows describe a split themselves) and not ``IPOS-*``.
Voided ones are included, because the fill is accurate for them too.

No accounting effect. The journal reads ``payment_account``, which is unchanged,
so posting status does not matter. The write is one queryset ``UPDATE``, so no
signal fires and nothing is re-pushed to the dashboard.

Reversible: the ``AuditLog`` row (``metadata.command`` =
``backfill_invoice_payment_method``) lists every invoice id per method.
``Invoice.objects.filter(id__in=<ids>).update(payment_method=None)``.

    python manage.py backfill_invoice_payment_method           # dry run
    python manage.py backfill_invoice_payment_method --apply
"""
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Sum

from managementsys.models import AuditLog, Invoice, InvoicePayment, PaymentMethod
from managementsys.services.sales_report import IPOS_PREFIX


def candidates():
    """Invoices whose method is missing but whose account is recorded."""
    return (
        Invoice.objects
        .filter(payment_method__isnull=True, payment_account__isnull=False)
        .exclude(invoice_number__startswith=IPOS_PREFIX)
        .annotate(_split=Exists(InvoicePayment.objects.filter(invoice=OuterRef('pk'))))
        .filter(_split=False)
    )


def methods_by_account(account_ids):
    """account id -> [(method id, name)], every method linked to it, active or not.

    Inactive methods count too: one that was retired may be exactly what the
    sale used, so its existence still makes the account ambiguous.
    """
    out = {}
    for m in PaymentMethod.objects.filter(linked_account_id__in=account_ids).order_by('id'):
        out.setdefault(m.linked_account_id, []).append((m.id, m.name))
    return out


class Command(BaseCommand):
    help = 'Set payment_method on invoices whose payment account maps to exactly one method.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true',
                            help='Commit. Without it nothing is written.')

    def handle(self, *args, **opts):
        w = self.stdout.write
        w(self.style.MIGRATE_HEADING(
            'Backfill invoice payment methods from their account'
            + ('' if opts['apply'] else '  -  DRY RUN')))

        groups = list(
            candidates()
            .values('payment_account_id', 'payment_account__name')
            .annotate(n=Count('id'), total=Sum('grand_total'))
            .order_by('payment_account__name')
        )
        if not groups:
            w(self.style.SUCCESS('\nNothing to do.'))
            return

        methods = methods_by_account([g['payment_account_id'] for g in groups])
        plan = {}  # method id -> (method name, account id)
        w('')
        for g in groups:
            linked = methods.get(g['payment_account_id'], [])
            head = (f'  {g["payment_account__name"]:<20} {g["n"]:>4} invoices  '
                    f'Rp {g["total"]:>14,.0f}  ')
            if len(linked) == 1:
                method_id, name = linked[0]
                plan[method_id] = (name, g['payment_account_id'])
                w(head + self.style.SUCCESS(f'-> {name}'))
            else:
                names = ', '.join(n for _, n in linked) or 'no method linked'
                w(head + self.style.WARNING(f'left alone ({names})'))

        if not plan:
            w(self.style.WARNING('\nNo account maps to exactly one method - nothing to fill.'))
            return
        if not opts['apply']:
            w(self.style.WARNING('\nDRY RUN - nothing was written. Re-run with --apply.'))
            return

        filled = {}
        with transaction.atomic():
            for method_id, (name, account_id) in plan.items():
                ids = list(candidates()
                           .filter(payment_account_id=account_id)
                           .values_list('id', flat=True))
                # The WHERE re-states the gap, so a method set since the
                # SELECT above is not overwritten.
                n = (Invoice.objects
                     .filter(id__in=ids, payment_method__isnull=True)
                     .update(payment_method_id=method_id))
                filled[name] = {'payment_method_id': method_id, 'count': n, 'invoice_ids': ids}
            total = sum(v['count'] for v in filled.values())
            per_method = ', '.join(f'{k}: {v["count"]}' for k, v in filled.items())
            AuditLog.objects.create(
                action='UPDATE',
                entity_type='Invoice',
                entity_id='',
                description=(
                    f'{total} faktur tanpa metode pembayaran diisi dari akunnya '
                    f'({per_method}) - backfill_invoice_payment_method'),
                metadata={'command': 'backfill_invoice_payment_method', 'filled': filled},
            )
        w(self.style.SUCCESS(f'\nCommitted: {total} invoices now carry a payment method.'))

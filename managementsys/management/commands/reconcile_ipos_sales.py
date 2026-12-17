"""Make CPMS sales agree with an iPos backup (iPos is the reference).

See ``services/ipos_reconciliation.py`` for why and for the matching rules.

The iPos backup is a PostgreSQL dump (``*.i4bu``); restore it into its own
database first, e.g.::

    createdb -U postgres ipos_20261130
    pg_restore -U postgres -d ipos_20261130 --no-owner --no-privileges 30112026.i4bu

Then::

    python manage.py reconcile_ipos_sales --ipos-db ipos_20261130                  # dry run
    python manage.py reconcile_ipos_sales --ipos-db ipos_20261130 --export plan.xlsx
    python manage.py reconcile_ipos_sales --ipos-db ipos_20261130 --apply --user Admin

The plan is rebuilt from both databases on every run, so the dry run shows
exactly what ``--apply`` would do now, and a rerun after ``--apply`` finds
nothing left. Every action is logged (``AuditLog.metadata.repair =
'reconcile_ipos_sales'``); an edit stores the invoice as it was.
"""
import datetime as dt
from collections import defaultdict
from decimal import Decimal

import psycopg2
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from managementsys.models import AppUser
from managementsys.services import ipos_reconciliation as rec
from managementsys.services import opname_baseline

F = lambda v: f'{v / 1_000_000:>10,.1f}'


class Command(BaseCommand):
    help = 'Void, correct and add CPMS sales so they match an iPos backup.'

    def add_arguments(self, parser):
        parser.add_argument('--ipos-db', help='Database holding the restored iPos backup '
                            '(default: the "external" connection\'s NAME).')
        parser.add_argument('--since', default='2026-01-01',
                            help='First date reconciled (YYYY-MM-DD). Default 2026-01-01.')
        parser.add_argument('--warehouse', default='MEDYA',
                            help='Warehouse code new sales draw from. Default MEDYA (Utama).')
        parser.add_argument('--user', default='Admin',
                            help='AppUser display_name recorded as the actor. Default Admin.')
        parser.add_argument('--list', action='store_true', help='Print every action.')
        parser.add_argument('--export', help='Write the plan to this .xlsx file.')
        parser.add_argument('--apply', action='store_true', help='Commit. Without it nothing is written.')

    def handle(self, *args, **o):
        w = self.stdout.write
        since = dt.date.fromisoformat(o['since'])
        actor = None
        if o['apply'] and opname_baseline.already_applied():
            # Its creates draw stock now and its voids give stock back, for sales
            # made before 11-12-2026 — sales the physical count already reflects.
            # After the baseline that would move Utama away from the count.
            raise CommandError(
                'The 11-12-2026 stock count is already the baseline (migration 0134). '
                'Applying this now would move stock for sales the count already '
                'contains. Run it only on a database restored from before 0134, '
                'or decide with the user how to handle the stock first.')
        if o['apply']:
            actor = AppUser.objects.filter(display_name__iexact=o['user']).first()
            if actor is None:
                raise CommandError(f'No AppUser named {o["user"]!r}.')
        cfg = settings.DATABASES['external']
        try:
            conn = psycopg2.connect(dbname=o['ipos_db'] or cfg['NAME'], user=cfg['USER'],
                                    password=cfg['PASSWORD'], host=cfg['HOST'], port=cfg['PORT'])
        except psycopg2.Error as exc:
            raise CommandError(f'Cannot open the iPos database: {exc}')

        w(self.style.MIGRATE_HEADING(
            f'Reconcile CPMS sales to iPos ({conn.info.dbname})' + ('' if o['apply'] else '  -  DRY RUN')))
        ipos = rec.load_ipos_sales(conn, since)
        if not ipos:
            raise CommandError(f'No iPos sales on or after {since}.')
        cpms = rec.load_cpms_invoices(since)
        plan = rec.build_plan(ipos, cpms, since=since)
        need_lines = list(plan.creates) + [s for _, _, sales in plan.edits for s in sales]
        rec.load_ipos_lines(conn, need_lines)
        try:
            resolver = rec.Resolver(o['warehouse'])
            # Build every payload now so a mapping problem stops the dry run,
            # not the apply halfway through.
            for sales in [[s] for s in plan.creates] + [e[2] for e in plan.edits]:
                resolver.lines(sales), resolver.payment_fields(sales)
        except rec.ReconciliationError as exc:
            raise CommandError(str(exc))

        w(f'  iPos sales {since} .. {plan.cutoff:%Y-%m-%d %H:%M}: {len(ipos):,}')
        self._summary(w, plan)
        self._projection(w, plan, ipos, cpms, since)
        if resolver.unmapped_items:
            w(self.style.WARNING('\n  iPos items with no CPMS item (added as named lines, no stock):'))
            for (code, name), n in sorted(resolver.unmapped_items.items()):
                w(f'    {code:<26} {name:<40} {n:>3}')
        if o['list']:
            self._list(w, plan)
        if o['export']:
            self._export(o['export'], plan, resolver)
            w(f'\n  Plan written to {o["export"]}')

        if not (plan.voids or plan.edits or plan.creates):
            w(self.style.SUCCESS('\nNothing to do: CPMS agrees with iPos.'))
            return
        if not o['apply']:
            w(self.style.WARNING('\nDRY RUN - nothing was written. Re-run with --apply.'))
            return

        done, failed = rec.apply_plan(
            plan, actor, resolver,
            on_error=lambda kind, label, exc: w(self.style.ERROR(f'  FAILED {kind} {label}: {exc}')))
        rec.AuditLog.objects.create(
            performed_by=actor, action='UPDATE', entity_type='Invoice', entity_id='',
            description=(f'Rekonsiliasi penjualan dengan iPos s.d. {plan.cutoff:%Y-%m-%d}: '
                         f'{done.get("void", 0)} batal, {done.get("edit", 0)} koreksi, '
                         f'{done.get("create", 0)} tambah, {len(failed)} gagal'),
            metadata={'repair': rec.REPAIR_TAG, 'kind': 'summary', 'ipos_db': conn.info.dbname,
                      'cutoff': plan.cutoff.isoformat(), 'done': done,
                      'failed': [list(f) for f in failed]},
        )
        style = self.style.SUCCESS if not failed else self.style.WARNING
        w(style(f'\nCommitted: {done}. Failed: {len(failed)}.'
                + (' Rerun to retry; finished actions are not repeated.' if failed else '')))

    # ── output ────────────────────────────────────────────────────────────

    def _summary(self, w, plan):
        by = defaultdict(lambda: [0, Decimal(0)])
        for c, reason in plan.voids:
            by[f'void: {reason}'][0] += 1
            by[f'void: {reason}'][1] += c.amt
        for keeper, others, sales in plan.edits:
            # The group's other invoices are counted under their void reason.
            by['edit: invoice rewritten to the iPos sale'][0] += 1
            by['edit: invoice rewritten to the iPos sale'][1] += sum(s.amt for s in sales) - keeper.amt
        for s in plan.creates:
            by['create: iPos sale missing from CPMS'][0] += 1
            by['create: iPos sale missing from CPMS'][1] += s.amt
        kinds = defaultdict(int)
        for g in plan.groups:
            kinds[g.kind] += 1
        w(f'  matched groups: {dict(kinds)}')
        w(f'\n  {"action":<52}{"count":>7}  {"Rp jt":>10}')
        for k in sorted(by):
            w(f'  {k:<52}{by[k][0]:>7}  {F(by[k][1])}')

    def _projection(self, w, plan, ipos, cpms, since):
        month = lambda t: t.strftime('%Y-%m')
        lo = dt.datetime.combine(since, dt.time(), rec.JAKARTA)
        ip, now = defaultdict(Decimal), defaultdict(Decimal)
        for s in ipos:
            ip[month(s.t)] += s.amt
        for c in cpms:
            if c.t >= lo:
                now[month(c.t)] += c.amt
        after = defaultdict(Decimal, now)
        seen = set()
        for c, _ in plan.voids:
            if c.id not in seen and c.t >= lo:
                seen.add(c.id)
                after[month(c.t)] -= c.amt
        for keeper, _, sales in plan.edits:
            after[month(keeper.t)] += sum(s.amt for s in sales) - keeper.amt
        for s in plan.creates:
            after[month(s.t)] += s.amt
        w(f'\n  {"month":<9}{"iPos":>11}{"CPMS now":>11}{"after":>11}{"after-iPos":>12}   [Rp jt; CPMS by keying date]')
        tot = [Decimal(0)] * 3
        for m in sorted(set(ip) | set(now)):
            if m > plan.cutoff.strftime('%Y-%m'):
                continue
            row = [ip[m], now[m], after[m]]
            tot = [a + b for a, b in zip(tot, row)]
            w(f'  {m:<9}{F(row[0])}{F(row[1])}{F(row[2])}{F(row[2] - row[0]):>12}')
        w(f'  {"total":<9}{F(tot[0])}{F(tot[1])}{F(tot[2])}{F(tot[2] - tot[0]):>12}')

    def _list(self, w, plan):
        w('\n  VOID')
        for c, reason in plan.voids:
            w(f'    {c.t:%Y-%m-%d} {c.no:<26} {c.pat or "-":<10} {c.amt:>13,.0f}  {reason}')
        w('\n  EDIT')
        for keeper, others, sales in plan.edits:
            w(f'    {keeper.t:%Y-%m-%d} {keeper.no:<26} {keeper.pat or "-":<10} {keeper.amt:>13,.0f} -> '
              f'{sum(s.amt for s in sales):>13,.0f}  iPos {", ".join(s.no for s in sales)}'
              + (f'  (+ void {", ".join(o.no for o in others)})' if others else ''))
        w('\n  CREATE')
        for s in plan.creates:
            w(f'    {s.t:%Y-%m-%d} {s.no:<26} {s.pat or "-":<10} {s.amt:>13,.0f}  {s.name}')

    def _export(self, path, plan, resolver):
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Batal (void)'
        ws.append(['Tanggal', 'Faktur', 'Pasien', 'Total', 'Alasan'])
        for c, reason in plan.voids:
            ws.append([c.t.replace(tzinfo=None), c.no, c.pat, float(c.amt), reason])
        ws = wb.create_sheet('Koreksi (edit)')
        ws.append(['Tanggal', 'Faktur', 'Pasien', 'Total CPMS', 'Total iPos', 'Selisih',
                   'Transaksi iPos', 'Faktur lain dibatalkan'])
        for keeper, others, sales in plan.edits:
            new = sum(s.amt for s in sales)
            old = keeper.amt + sum(o.amt for o in others)
            ws.append([keeper.t.replace(tzinfo=None), keeper.no, keeper.pat, float(old), float(new),
                       float(new - old), ', '.join(s.no for s in sales), ', '.join(o.no for o in others)])
        ws = wb.create_sheet('Tambah (create)')
        ws.append(['Tanggal', 'Transaksi iPos', 'Kode iPos', 'Nama', 'Pasien CPMS', 'Total'])
        for s in plan.creates:
            ws.append([s.t.replace(tzinfo=None), s.no, s.pat, s.name, resolver.patient_no(s) or '',
                       float(s.amt)])
        for sheet in wb.worksheets:
            for col in sheet.columns:
                sheet.column_dimensions[col[0].column_letter].width = max(
                    12, min(40, max(len(str(c.value or '')) for c in col) + 2))
        wb.save(path)

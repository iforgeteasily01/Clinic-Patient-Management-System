"""Apply (or rehearse) the 11-12-2026 Utama count as the stock baseline.

Migration 0134 runs the same thing once; this command is for a rehearsal on a
copy and for a retry if the migration logged a failure. See
``services/opname_baseline.py`` for what it does and why.

    python manage.py opname_baseline                       # dry run, rolled back
    python manage.py opname_baseline --export review.xlsx  # dry run + review workbook
    python manage.py opname_baseline --apply
"""
from decimal import Decimal

import openpyxl
from django.core.management.base import BaseCommand
from openpyxl.styles import Font, PatternFill

from managementsys.services import opname_baseline

HEAD = Font(bold=True)
FILL = {
    'counted': None,
    'zeroed': PatternFill('solid', fgColor='FDE2E1'),
    'protect': PatternFill('solid', fgColor='FFF4CE'),
    'gram': PatternFill('solid', fgColor='E8F1FB'),
    'none': PatternFill('solid', fgColor='EEEEEE'),
}


def _n(v):
    return float(v) if isinstance(v, Decimal) else v


class Command(BaseCommand):
    help = 'Apply the EVA 11-12-2026 count of gudang Utama as the stock baseline.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Commit. Default is a dry run.')
        parser.add_argument('--export', help='Write a review workbook (.xlsx) to this path.')

    def handle(self, *args, apply=False, export=None, **opts):
        w = self.stdout.write
        w(self.style.MIGRATE_HEADING('Opname baseline 11-12-2026' + ('' if apply else ' — DRY RUN')))
        report = opname_baseline.apply(dry_run=not apply, log=w)
        if 'skipped' in report:
            w(self.style.WARNING(f'Nothing done: {report["skipped"]}'))
            return
        p = report['plan']
        w(f'  Protected (ambiguous count, kept): {len(p["protected"])}')
        w(f'  GR- items kept (not on the list):  {len(p["gram_kept"])}')
        w(f'  Rows with no CPMS item:            {len(p["unmatched"])}')
        w(f'  Conflicting rows:                  {len(p["conflicts"])}')
        if export:
            self._export(export, report)
            w(f'  Review workbook: {export}')
        w(self.style.SUCCESS('Committed.') if apply else
          self.style.WARNING('DRY RUN — rolled back. Re-run with --apply.'))

    def _export(self, path, r):
        p = r['plan']
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Per Item'
        ws.append(['Status', 'Kode CPMS', 'Nama CPMS', 'Satuan', 'Baris EVA', 'Kode EVA',
                   'Keyakinan', 'Alasan pemetaan', 'Stok sekarang', 'Mutasi sesudah 11/12 10:30',
                   'Sistem saat dihitung', 'Fisik (EVA)', 'Selisih', 'Stok setelah',
                   'Nilai selisih (Rp)', 'Catatan'])
        for ln in p['lines']:
            it, case, rows = ln['item'], ln.get('case'), ln['rows']
            moved = (case.value if case is not None else Decimal('0'))
            ws.append([
                'Dihitung' if ln['how'] == 'counted' else 'Dinolkan (tidak di daftar)',
                it.code, it.name, it.unit_small,
                ', '.join(str(x['row']) for x in rows), ', '.join(x['code'] for x in rows),
                ', '.join(x.get('conf', '') for x in rows),
                '; '.join(x.get('why', '') for x in rows),
                _n(ln['on_hand_now']), _n(ln['after_count']), _n(ln['book_at_count']),
                _n(ln['physical']), _n(ln['difference']), _n(ln['expected_now']),
                _n(-moved if ln['difference'] < 0 else moved),
                case.resolution_notes if case is not None else '',
            ])
            if ln['how'] == 'zeroed':
                for c in ws[ws.max_row]:
                    c.fill = FILL['zeroed']
        for it, row, q in p['protected']:
            ws.append(['Tidak diubah (hitungan belum pasti)', it.code, it.name, it.unit_small,
                       row['row'], row['code'], row.get('conf', 'L'), row.get('why', ''),
                       _n(q), None, None, row.get('raw_count') or row.get('count'), None, _n(q)])
            for c in ws[ws.max_row]:
                c.fill = FILL['protect']
        for it, q in p['gram_kept']:
            ws.append(['Tidak diubah (item GR- / gram)', it.code, it.name, it.unit_small,
                       None, None, None, 'Item gram/kemasan terbuka; daftar EVA tidak menghitungnya',
                       _n(q), None, None, None, None, _n(q)])
            for c in ws[ws.max_row]:
                c.fill = FILL['gram']
        for c in ws[1]:
            c.font = HEAD
        ws.freeze_panes = 'C2'

        un = wb.create_sheet('Baris Tanpa Item')
        un.append(['Baris EVA', 'Kode EVA', 'Nama EVA', 'Satuan', 'Stok (EVA)', 'Alasan'])
        for row in p['unmatched']:
            un.append([row['row'], row['code'], row['name'], row['unit'],
                       row.get('raw_count') or row.get('count'), row.get('why', '')])
        for c in un[1]:
            c.font = HEAD

        s = wb.create_sheet('Ringkasan', 0)
        lines = p['lines']
        b = r['backlog']
        for k, v in [
            ('Waktu hitung', '11-12-2026 10:30 WIB'),
            ('Faktur iPos dikecualikan dari jurnal', r['ipos_excluded']),
            ('Faktur lama dipotong stoknya sekarang', b['invoices']),
            ('HPP faktur lama (Rp)', _n(b['cost'])),
            ('Retur lama dikembalikan ke stok', b['returns']),
            ('Baris faktur lama yang stoknya kurang', len(b['shortfalls'])),
            ('Kasus opname lama digantikan', len(r['superseded'])),
            ('Item dihitung', sum(1 for l in lines if l['how'] == 'counted')),
            ('Item dinolkan (tidak di daftar)', sum(1 for l in lines if l['how'] == 'zeroed')),
            ('Item tidak diubah — hitungan belum pasti', len(p['protected'])),
            ('Item GR- tidak diubah', len(p['gram_kept'])),
            ('Baris EVA tanpa item CPMS', len(p['unmatched'])),
            ('Jumlah selisih', len(r['cases'])),
            ('Nilai susut (Rp)', _n(r['shortage_value'])),
            ('Nilai lebih (Rp)', _n(r['surplus_value'])),
            ('Akun jurnal awal', '5000900 Koreksi/Obat Rusak/ED (bisa diubah ke HPP sebelum dijurnal)'),
        ]:
            s.append([k, v])
        s.column_dimensions['A'].width = 44
        s.column_dimensions['B'].width = 30
        wb.save(path)

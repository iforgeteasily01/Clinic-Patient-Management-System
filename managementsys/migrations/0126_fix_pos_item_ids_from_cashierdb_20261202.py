"""Repair today's (2026-12-02) POS invoice lines that carry the wrong item.

Built from the cashier's own database, not from an Excel export (see 0124/0125
for why the export could not be trusted). Inputs:

* ``cashier-db_LAPTOP-KJC23VS1_20261202_192617.zip`` (Medya-Cashier 1.0.32.0
  Export Database). ``invoice_items.item_code`` is the code the POS row showed
  when the sale was rung up — the truth about what was sold.
* The prod dump ``cpms_2026-12-02_19-14-26.sql`` (0125 already applied).

Method: each cashier invoice of 2026-12-02 that was sent carries the server's
``Invoice.id`` (``invoices.server_id``). Lines were paired by position and checked
on quantity and price (30 invoices, 77 item lines, 0 mismatches). The stored
code was resolved against PROD ``InventoryItem.code`` (exact, then unique
case-insensitive) — never the cashier's ``items.api_id``, whose last sync was
2026-10-16. 56 lines were already right; the 21 below were not, and in every
one the server item id equals the cashier's local SQLite rowid (the pre-1.0.29
send bug). 19 of the 21 line prices equal the correct item's price.

A row applies only when all of these hold — so a rerun, an invoice edited since,
or any database other than prod is a no-op:

* the line exists on that invoice and still carries ``wrong_item_id``;
* the invoice is not ``posted`` (all 30 were unposted, with no warehouse, so no
  stock or ledger moved for these lines yet — a field change is the whole fix);
* ``correct_item_code`` still resolves to exactly ``correct_item_id``.

Server lines keep ``item_name`` blank for catalogue items, so only ``item`` moves.
One ``AuditLog`` per repaired invoice (``metadata.repair`` = REPAIR_TAG, same
``lines`` shape as 0124/0125). Reversing restores exactly those lines.
Older dates are left to a later migration built the same way.
"""
from collections import defaultdict

from django.db import migrations

REPAIR_TAG = 'pos_item_id_repair_cashierdb_20261202'

ROWS = [{'invoice_id': 30427,
  'invoice_number': 'INV-20261202-3',
  'pos_invoice_number': 'INV/02122026/003',
  'line_id': 83166,
  'wrong_item_id': 440,
  'wrong_item_code': 'GR-Prology Acne Sulfur',
  'correct_item_id': 728,
  'correct_item_code': 'UVL 50'},
 {'invoice_id': 30428,
  'invoice_number': 'INV-20261202-4',
  'pos_invoice_number': 'INV/02122026/004',
  'line_id': 83167,
  'wrong_item_id': 359,
  'wrong_item_code': 'GAS u/luka',
  'correct_item_id': 645,
  'correct_item_code': 'POLY HA'},
 {'invoice_id': 30428,
  'invoice_number': 'INV-20261202-4',
  'pos_invoice_number': 'INV/02122026/004',
  'line_id': 83171,
  'wrong_item_id': 556,
  'wrong_item_code': 'COSMELS Acne Ceramost',
  'correct_item_id': 365,
  'correct_item_code': 'NC 1'},
 {'invoice_id': 30429,
  'invoice_number': 'INV-20261202-5',
  'pos_invoice_number': 'INV/02122026/005',
  'line_id': 83172,
  'wrong_item_id': 519,
  'wrong_item_code': 'Soothing Cream',
  'correct_item_id': 328,
  'correct_item_code': 'ANC 5'},
 {'invoice_id': 30431,
  'invoice_number': 'INV-20261202-7',
  'pos_invoice_number': 'INV/02122026/007',
  'line_id': 83175,
  'wrong_item_id': 359,
  'wrong_item_code': 'GAS u/luka',
  'correct_item_id': 645,
  'correct_item_code': 'POLY HA'},
 {'invoice_id': 30431,
  'invoice_number': 'INV-20261202-7',
  'pos_invoice_number': 'INV/02122026/007',
  'line_id': 83179,
  'wrong_item_id': 556,
  'wrong_item_code': 'COSMELS Acne Ceramost',
  'correct_item_id': 365,
  'correct_item_code': 'NC 1'},
 {'invoice_id': 30432,
  'invoice_number': 'INV-20261202-8',
  'pos_invoice_number': 'INV/02122026/008',
  'line_id': 83180,
  'wrong_item_id': 914,
  'wrong_item_code': 'TR-Strawberry Mask',
  'correct_item_id': 950,
  'correct_item_code': 'Lhala+IPL'},
 {'invoice_id': 30434,
  'invoice_number': 'INV-20261202-10',
  'pos_invoice_number': 'INV/02122026/010',
  'line_id': 83184,
  'wrong_item_id': 225,
  'wrong_item_code': 'Pico Underarm',
  'correct_item_id': 227,
  'correct_item_code': 'HIFU M'},
 {'invoice_id': 30437,
  'invoice_number': 'INV-20261202-13',
  'pos_invoice_number': 'INV/02122026/013',
  'line_id': 83190,
  'wrong_item_id': 18,
  'wrong_item_code': 'PEEL WHIT GK',
  'correct_item_id': 19,
  'correct_item_code': 'PEELING'},
 {'invoice_id': 30438,
  'invoice_number': 'INV-20261202-14',
  'pos_invoice_number': 'INV/02122026/014',
  'line_id': 83192,
  'wrong_item_id': 516,
  'wrong_item_code': 'Serum Open Pore',
  'correct_item_id': 325,
  'correct_item_code': 'AMG5'},
 {'invoice_id': 30438,
  'invoice_number': 'INV-20261202-14',
  'pos_invoice_number': 'INV/02122026/014',
  'line_id': 83193,
  'wrong_item_id': 521,
  'wrong_item_code': 'Spuit One health 3cc',
  'correct_item_id': 330,
  'correct_item_code': 'ANC 9'},
 {'invoice_id': 30440,
  'invoice_number': 'INV-20261202-16',
  'pos_invoice_number': 'INV/02122026/016',
  'line_id': 83196,
  'wrong_item_id': 167,
  'wrong_item_code': 'HR TANGAN',
  'correct_item_id': 168,
  'correct_item_code': 'IPL'},
 {'invoice_id': 30440,
  'invoice_number': 'INV-20261202-16',
  'pos_invoice_number': 'INV/02122026/016',
  'line_id': 83197,
  'wrong_item_id': 177,
  'wrong_item_code': 'PLASMA KETIAK',
  'correct_item_id': 178,
  'correct_item_code': 'PLASMA TAMBAHAN'},
 {'invoice_id': 30441,
  'invoice_number': 'INV-20261202-17',
  'pos_invoice_number': 'INV/02122026/018',
  'line_id': 83199,
  'wrong_item_id': 229,
  'wrong_item_code': 'Bidan Skin Booster',
  'correct_item_id': 231,
  'correct_item_code': 'INJECTOR'},
 {'invoice_id': 30441,
  'invoice_number': 'INV-20261202-17',
  'pos_invoice_number': 'INV/02122026/018',
  'line_id': 83200,
  'wrong_item_id': 69,
  'wrong_item_code': 'Injeksi Vitamin C',
  'correct_item_id': 70,
  'correct_item_code': 'Injeksi Vitaran 1'},
 {'invoice_id': 30441,
  'invoice_number': 'INV-20261202-17',
  'pos_invoice_number': 'INV/02122026/018',
  'line_id': 83201,
  'wrong_item_id': 177,
  'wrong_item_code': 'PLASMA KETIAK',
  'correct_item_id': 178,
  'correct_item_code': 'PLASMA TAMBAHAN'},
 {'invoice_id': 30441,
  'invoice_number': 'INV-20261202-17',
  'pos_invoice_number': 'INV/02122026/018',
  'line_id': 83202,
  'wrong_item_id': 73,
  'wrong_item_code': 'Kil L+',
  'correct_item_id': 74,
  'correct_item_code': 'KIL M'},
 {'invoice_id': 30442,
  'invoice_number': 'INV-20261202-18',
  'pos_invoice_number': 'INV/02122026/019',
  'line_id': 83204,
  'wrong_item_id': 18,
  'wrong_item_code': 'PEEL WHIT GK',
  'correct_item_id': 19,
  'correct_item_code': 'PEELING'},
 {'invoice_id': 30442,
  'invoice_number': 'INV-20261202-18',
  'pos_invoice_number': 'INV/02122026/019',
  'line_id': 83205,
  'wrong_item_id': 74,
  'wrong_item_code': 'KIL M',
  'correct_item_id': 75,
  'correct_item_code': 'KIL S'},
 {'invoice_id': 30442,
  'invoice_number': 'INV-20261202-18',
  'pos_invoice_number': 'INV/02122026/019',
  'line_id': 83209,
  'wrong_item_id': 520,
  'wrong_item_code': 'Spuit BD 1cc',
  'correct_item_id': 329,
  'correct_item_code': 'ANC 7'},
 {'invoice_id': 30442,
  'invoice_number': 'INV-20261202-18',
  'pos_invoice_number': 'INV/02122026/019',
  'line_id': 83211,
  'wrong_item_id': 521,
  'wrong_item_code': 'Spuit One health 3cc',
  'correct_item_id': 330,
  'correct_item_code': 'ANC 9'}]


def _resolver(InventoryItem):
    exact, folded = {}, defaultdict(list)
    for pk, code in InventoryItem.objects.values_list('id', 'code'):
        exact[code] = pk
        folded[code.strip().lower()].append(pk)

    def resolve(code):
        code = (code or '').strip()
        if code in exact:
            return exact[code]
        hits = folded.get(code.lower(), [])
        return hits[0] if len(hits) == 1 else None
    return resolve


def apply_rows(apps, rows=ROWS, log=print):
    Invoice = apps.get_model('managementsys', 'Invoice')
    InvoiceItem = apps.get_model('managementsys', 'InvoiceItem')
    InventoryItem = apps.get_model('managementsys', 'InventoryItem')
    AuditLog = apps.get_model('managementsys', 'AuditLog')

    resolve = _resolver(InventoryItem)
    lines = {li.id: li for li in InvoiceItem.objects.filter(id__in=[r['line_id'] for r in rows])}
    status = dict(Invoice.objects.filter(id__in={r['invoice_id'] for r in rows})
                  .values_list('id', 'posting_status'))

    stats = defaultdict(int)
    changed = defaultdict(list)
    for r in rows:
        line = lines.get(r['line_id'])
        if line is None or line.invoice_id != r['invoice_id']:
            stats['line_missing'] += 1
            continue
        if line.item_id != r['wrong_item_id']:
            stats['not_wrong_any_more'] += 1
            continue
        if status.get(r['invoice_id']) == 'posted':
            stats['posted'] += 1
            log(f"  SKIP posted {r['invoice_number']} line {r['line_id']}")
            continue
        target = resolve(r['correct_item_code'])
        if target != r['correct_item_id']:
            stats['code_moved'] += 1
            log(f"  SKIP {r['invoice_number']} line {r['line_id']}: "
                f"{r['correct_item_code']!r} now resolves to {target}, expected {r['correct_item_id']}")
            continue
        line.item_id = target
        line.save(update_fields=['item'])
        stats['repaired'] += 1
        changed[r['invoice_id']].append(r)

    AuditLog.objects.bulk_create([
        AuditLog(
            action='UPDATE',
            entity_type='Invoice',
            entity_id=str(inv_id),
            source='app',
            description=(
                f"POS item repair from cashier.db ({rs[0]['pos_invoice_number']}): "
                f"{len(rs)} line(s) — "
                + '; '.join(f"{r['wrong_item_code']} -> {r['correct_item_code']}" for r in rs)
            )[:5000],
            metadata={
                'repair': REPAIR_TAG,
                'pos_invoice_number': rs[0]['pos_invoice_number'],
                'lines': [{'line_id': r['line_id'],
                           'from_item_id': r['wrong_item_id'], 'to_item_id': r['correct_item_id'],
                           'from_code': r['wrong_item_code'], 'to_code': r['correct_item_code']}
                          for r in rs],
            },
        )
        for inv_id, rs in changed.items()
    ])
    log(f"  POS item repair (cashier.db, 2026-12-02): {dict(stats)} on {len(changed)} invoice(s)")
    return dict(stats)


def revert_rows(apps, log=print):
    InvoiceItem = apps.get_model('managementsys', 'InvoiceItem')
    AuditLog = apps.get_model('managementsys', 'AuditLog')
    audits = list(AuditLog.objects.filter(metadata__repair=REPAIR_TAG))
    restored = 0
    for a in audits:
        for ln in (a.metadata or {}).get('lines', []):
            n = (InvoiceItem.objects
                 .filter(id=ln['line_id'], invoice_id=int(a.entity_id), item_id=ln['to_item_id'])
                 .update(item_id=ln['from_item_id']))
            restored += n
    AuditLog.objects.filter(metadata__repair=REPAIR_TAG).delete()
    log(f"  POS item repair (cashier.db, 2026-12-02) reverted: {restored} line(s)")


def forwards(apps, schema_editor):
    apply_rows(apps)


def backwards(apps, schema_editor):
    revert_rows(apps)


class Migration(migrations.Migration):

    dependencies = [
        ('managementsys', '0125_undo_pos_item_id_repair'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]

"""Repair POS invoice lines before 2026-12-02 that carry the wrong item.

0126 repairs 2026-12-02 itself. This migration covers every earlier day and uses
the same source and method.

Source: ``cashier-db_LAPTOP-KJC23VS1_20261202_192617.zip``, produced by
Medya-Cashier 1.0.32.0 *Export Database*. ``invoice_items.item_code`` is the
code the POS row showed when the sale was rung up. It is checked against the
prod dump ``cpms_2026-12-02_19-14-26.sql``, which already has 0125 applied.

The bug: before cashier 1.0.29.0, a line picked from the POS's *local* item list
was sent with the local SQLite rowid as ``item_id``. The server booked it
against whichever item owned that id. Price, quantity and total all stayed
right; only the item was wrong. The first such line is on 2026-10-17. Lines
picked from the online search carried the server id and were correct.

Every row below meets all of these conditions:

* the cashier line is a local pick (``item_id`` is a rowid, ``item_code`` is
  stored);
* the server line carries exactly that rowid as its ``item_id``. This is the
  bug's signature, and it also confirms the pairing. Lines were paired by the
  cashier's ``invoices.server_id`` and then by position. One invoice
  (INV-20261130-22) holds its lines in a different order, and that line was
  paired by the rowid instead;
* the stored code resolves to exactly one prod ``InventoryItem.code``. The
  cashier's ``items.api_id`` was never used: its last item sync was 2026-10-16.

Result: 1,896 lines on 1,075 invoices (2026-10-17 → 2026-12-01). For 1,735 of
them the line price equals the correct item's selling price. Most of the rest
are discounted or open-price lines; ``KSK`` (the café) is priced at the till.
19 lines go from HR KUMIS (Rp 200k) to HR Removal Ketiak (Rp 250k) although the
line price is 200k. This is not a doubt: the cashier charged Ketiak at 200k
throughout June–November, online picks included.

Deliberately left out:

* 49 treatment lines whose server item differs from the POS code (e.g.
  Botox/BOTOX). This is a different mechanism, not the rowid bug.
* INV/05102026/016, the one posted invoice; it would need a reversal.
* 4 ``Isotret`` lines, whose code no longer exists on the server.
* 22 invoices (INV-20261202-20…41, rung up 17 Oct–1 Dec) that were first sent
  today by the fixed build. They are already right.

A row applies only when all of these still hold, so a rerun, an invoice edited
since, or any database other than prod is a no-op:

* the line exists on that invoice and still carries ``wrong_item_id``;
* the invoice is not ``posted``. All of them were unposted; stock and ledger
  move at posting, so changing the field is the whole fix;
* ``correct_item_code`` still resolves to exactly ``correct_item_id``.

Each repaired invoice gets one ``AuditLog`` row tagged REPAIR_TAG, with the same
``lines`` shape as 0124/0125/0126. Reversing restores exactly those lines and
deletes the audit rows.

The rows live in ``managementsys/data_fixes/pos_item_ids_cashierdb_before_20261202.json``.
"""
import json
from collections import defaultdict
from pathlib import Path

from django.db import migrations

REPAIR_TAG = 'pos_item_id_repair_cashierdb_before_20261202'
DATA_FILE = (Path(__file__).resolve().parent.parent
             / 'data_fixes' / 'pos_item_ids_cashierdb_before_20261202.json')


def load_rows():
    return json.loads(DATA_FILE.read_text(encoding='utf-8'))


def _resolver(InventoryItem):
    exact, folded = {}, defaultdict(list)
    for pk, code in InventoryItem.objects.values_list('id', 'code'):
        exact[code] = pk
        folded[(code or '').strip().lower()].append(pk)

    def resolve(code):
        code = (code or '').strip()
        if code in exact:
            return exact[code]
        hits = folded.get(code.lower(), [])
        return hits[0] if len(hits) == 1 else None
    return resolve


def apply_rows(apps, rows=None, log=print):
    Invoice = apps.get_model('managementsys', 'Invoice')
    InvoiceItem = apps.get_model('managementsys', 'InvoiceItem')
    InventoryItem = apps.get_model('managementsys', 'InventoryItem')
    AuditLog = apps.get_model('managementsys', 'AuditLog')

    rows = load_rows() if rows is None else rows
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
    ], batch_size=500)
    log(f"  POS item repair (cashier.db, before 2026-12-02): {dict(stats)} on {len(changed)} invoice(s)")
    return dict(stats, invoices=len(changed))


def revert_rows(apps, log=print):
    InvoiceItem = apps.get_model('managementsys', 'InvoiceItem')
    AuditLog = apps.get_model('managementsys', 'AuditLog')
    restored = 0
    for a in AuditLog.objects.filter(metadata__repair=REPAIR_TAG):
        for ln in (a.metadata or {}).get('lines', []):
            restored += (InvoiceItem.objects
                         .filter(id=ln['line_id'], invoice_id=int(a.entity_id), item_id=ln['to_item_id'])
                         .update(item_id=ln['from_item_id']))
    AuditLog.objects.filter(metadata__repair=REPAIR_TAG).delete()
    log(f"  POS item repair (cashier.db, before 2026-12-02) reverted: {restored} line(s)")
    return restored


def forwards(apps, schema_editor):
    apply_rows(apps)


def backwards(apps, schema_editor):
    revert_rows(apps)


class Migration(migrations.Migration):

    dependencies = [
        ('managementsys', '0126_fix_pos_item_ids_from_cashierdb_20261202'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]

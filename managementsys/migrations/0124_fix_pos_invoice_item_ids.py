"""Repair invoice lines the Medya-Cashier POS booked against the wrong item.

Until build 1.0.29.0 the POS sent each line's ``ItemId`` unchanged, and for an
item picked from its local list that is the SQLite rowid, not the server's
``InventoryItem.id``. The server booked the line against whichever item owned
that number: same price and quantity, wrong item (PEELING, id 19, arrived as 18
= PEEL WHIT GK). Totals were never affected.

``data_fixes/pos_item_ids_20261202.json`` was built by pairing every invoice in
the cashier export ``Invoices_20261202_171324.xlsx`` (20 Nov 14:59 – 2 Dec
17:10) with its server copy, line by line on quantity and price. Each row names
the line, the item it wrongly carries, and the code the cashier rang up.

A row is applied only when all of these hold, so the migration is idempotent and
never touches journaled data:

* the line still exists on that invoice and still carries ``wrong_item_id`` — an
  invoice edited since (an edit replaces its lines) is left alone;
* the invoice is not ``posted`` — every affected invoice was unposted when the
  file was built; a posted one would need a reversal, not a field change;
* ``correct_item_code`` resolves to exactly one item (exact code first, then a
  unique case-insensitive match).

Lines whose correct item is a treatment-package catalog item get the item only.
No ``PatientPackage`` is created: those lines were rung up at a fraction of the
package price, so they were not package sales (see the report printed below).

One ``AuditLog`` row per repaired invoice records every change.
"""
import json
from collections import defaultdict
from pathlib import Path

from django.db import migrations

DATA_FILE = Path(__file__).resolve().parent.parent / 'data_fixes' / 'pos_item_ids_20261202.json'
AUDIT_TAG = 'pos_item_id_repair_20261202'


def load_rows():
    with open(DATA_FILE, encoding='utf-8') as fh:
        return json.load(fh)


def _resolver(InventoryItem):
    exact, folded = {}, defaultdict(list)
    for pk, code in InventoryItem.objects.values_list('id', 'code'):
        exact[code] = pk
        folded[code.lower()].append(pk)

    def resolve(code):
        code = (code or '').strip()
        if code in exact:
            return exact[code]
        hits = folded.get(code.lower(), [])
        return hits[0] if len(hits) == 1 else None
    return resolve


def apply_rows(apps, rows, log=print):
    Invoice = apps.get_model('managementsys', 'Invoice')
    InvoiceItem = apps.get_model('managementsys', 'InvoiceItem')
    InventoryItem = apps.get_model('managementsys', 'InventoryItem')
    TreatmentPackage = apps.get_model('managementsys', 'TreatmentPackage')
    AuditLog = apps.get_model('managementsys', 'AuditLog')

    resolve = _resolver(InventoryItem)
    package_items = set(TreatmentPackage.objects.exclude(catalog_item=None)
                        .values_list('catalog_item_id', flat=True))
    status = dict(Invoice.objects.filter(id__in={r['invoice_id'] for r in rows})
                  .values_list('id', 'posting_status'))
    lines = {li.id: li for li in InvoiceItem.objects.filter(id__in=[r['line_id'] for r in rows])}
    codes = dict(InventoryItem.objects.values_list('id', 'code'))

    stats = defaultdict(int)
    changed = defaultdict(list)
    package_lines = []
    for r in rows:
        line = lines.get(r['line_id'])
        if line is None or line.invoice_id != r['invoice_id']:
            stats['line_gone'] += 1
            continue
        if line.item_id != r['wrong_item_id']:
            stats['already_changed'] += 1
            continue
        if status.get(r['invoice_id']) == 'posted':
            stats['invoice_posted'] += 1
            log(f"  SKIP posted {r['invoice_number']} line {r['line_id']}: "
                f"{r['wrong_item_code']} -> {r['correct_item_code']}")
            continue
        target = resolve(r['correct_item_code'])
        if target is None:
            stats['code_not_found'] += 1
            log(f"  SKIP unknown code {r['correct_item_code']!r} on {r['invoice_number']}")
            continue
        line.item_id = target
        line.item_name = ''
        line.save(update_fields=['item', 'item_name'])
        stats['fixed'] += 1
        changed[r['invoice_id']].append(
            (r['line_id'], r['wrong_item_id'], codes.get(r['wrong_item_id'], r['wrong_item_code']),
             target, codes.get(target, r['correct_item_code'])))
        if target in package_items:
            package_lines.append(r['invoice_number'])

    numbers = {r['invoice_id']: (r['invoice_number'], r['pos_invoice_number']) for r in rows}
    AuditLog.objects.bulk_create([
        AuditLog(
            action='UPDATE',
            entity_type='Invoice',
            entity_id=str(inv_id),
            source='app',
            description=(
                f"Invoice {numbers[inv_id][0]} (POS {numbers[inv_id][1]}): {len(items)} line(s) "
                f"re-pointed to the item the cashier rang up (POS sent local item ids) — "
                + '; '.join(f'{old_code} -> {new_code}' for _, _, old_code, _, new_code in items)
            )[:5000],
            metadata={
                'repair': AUDIT_TAG,
                'pos_invoice_number': numbers[inv_id][1],
                'lines': [
                    {'line_id': lid, 'from_item_id': old, 'from_code': old_code,
                     'to_item_id': new, 'to_code': new_code}
                    for lid, old, old_code, new, new_code in items
                ],
            },
        )
        for inv_id, items in changed.items()
    ])

    log(f"  POS item-id repair: {stats['fixed']} line(s) fixed on {len(changed)} invoice(s); "
        f"already changed {stats['already_changed']}, line gone {stats['line_gone']}, "
        f"posted (skipped) {stats['invoice_posted']}, unknown code {stats['code_not_found']}")
    if package_lines:
        log(f"  {len(package_lines)} line(s) now carry a treatment-package item; no PatientPackage "
            f"was created for them: {', '.join(sorted(set(package_lines)))}")
    return dict(stats, invoices=len(changed), package_lines=len(package_lines))


def revert_rows(apps, log=print):
    """Put back exactly the lines this migration changed (read from its audit rows)."""
    InvoiceItem = apps.get_model('managementsys', 'InvoiceItem')
    AuditLog = apps.get_model('managementsys', 'AuditLog')
    reverted = 0
    audits = AuditLog.objects.filter(metadata__repair=AUDIT_TAG)
    for audit in audits:
        for ln in audit.metadata.get('lines', []):
            reverted += InvoiceItem.objects.filter(
                id=ln['line_id'], item_id=ln['to_item_id'],
            ).update(item_id=ln['from_item_id'])
    audits.delete()
    log(f'  POS item-id repair reverted: {reverted} line(s)')
    return reverted


def forwards(apps, schema_editor):
    apply_rows(apps, load_rows())


def backwards(apps, schema_editor):
    revert_rows(apps)


class Migration(migrations.Migration):

    dependencies = [
        ('managementsys', '0123_stock_reconciliation'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]

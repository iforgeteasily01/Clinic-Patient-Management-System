"""Undo the original 0124: put every POS invoice line it re-pointed back as it was.

0124 trusted a cashier export that names the wrong item for lines picked from the
POS's online search (see 0124's docstring), so about 340 of its 1,249 changes
broke lines that had been correct. Without the cashier's raw ``cashier.db`` the
good changes cannot be told from the bad ones, so this restores all of them, back
to the state the server itself recorded. The real repair is a later migration
built from ``cashier.db``.

The list of what to restore is 0124's own record: one ``AuditLog`` per invoice,
tagged ``metadata.repair = 'pos_item_id_repair_20261202'``, with
``lines = [{line_id, from_item_id, to_item_id, ...}]``. A line is restored only
when

* it still carries 0124's ``to_item_id`` (an invoice edited since is left alone),
* its invoice is not ``posted`` (all were unposted on 2026-12-02; a posted one
  would need a reversal, not a field change).

The original audit rows are kept as evidence. Each restored invoice gets its own
row tagged ``pos_item_id_repair_20261202_undo``.

A database that never ran the original 0124 has no tagged rows; this is a no-op
there.
"""
from collections import defaultdict

from django.db import migrations

REPAIR_TAG = 'pos_item_id_repair_20261202'
UNDO_TAG = 'pos_item_id_repair_20261202_undo'


def undo(apps, log=print):
    Invoice = apps.get_model('managementsys', 'Invoice')
    InvoiceItem = apps.get_model('managementsys', 'InvoiceItem')
    AuditLog = apps.get_model('managementsys', 'AuditLog')

    audits = list(AuditLog.objects.filter(metadata__repair=REPAIR_TAG))
    wanted = [(a, ln) for a in audits for ln in (a.metadata or {}).get('lines', [])]
    if not wanted:
        log('  POS item-id repair undo: nothing to undo')
        return {'restored': 0, 'invoices': 0, 'changed_since': 0, 'posted': 0, 'line_gone': 0}

    lines = {li.id: li for li in InvoiceItem.objects.filter(id__in=[ln['line_id'] for _, ln in wanted])}
    status = dict(Invoice.objects.filter(id__in={li.invoice_id for li in lines.values()})
                  .values_list('id', 'posting_status'))

    stats = defaultdict(int)
    restored = defaultdict(list)
    for audit, ln in wanted:
        line = lines.get(ln['line_id'])
        if line is None or str(line.invoice_id) != audit.entity_id:
            stats['line_gone'] += 1
            continue
        if line.item_id != ln['to_item_id']:
            stats['changed_since'] += 1
            continue
        if status.get(line.invoice_id) == 'posted':
            stats['posted'] += 1
            log(f"  SKIP posted invoice {line.invoice_id} line {line.id}")
            continue
        line.item_id = ln['from_item_id']
        line.save(update_fields=['item'])
        stats['restored'] += 1
        restored[line.invoice_id].append(ln)

    AuditLog.objects.bulk_create([
        AuditLog(
            action='UPDATE',
            entity_type='Invoice',
            entity_id=str(inv_id),
            source='app',
            description=(
                f'Undo of the POS item-id repair (migration 0124 used a faulty cashier export): '
                f'{len(lns)} line(s) restored — '
                + '; '.join(f"{ln.get('to_code')} -> {ln.get('from_code')}" for ln in lns)
            )[:5000],
            metadata={
                'repair': UNDO_TAG,
                'lines': [{'line_id': ln['line_id'], 'from_item_id': ln['to_item_id'],
                           'to_item_id': ln['from_item_id']} for ln in lns],
            },
        )
        for inv_id, lns in restored.items()
    ])

    log(f"  POS item-id repair undo: {stats['restored']} line(s) restored on {len(restored)} "
        f"invoice(s); changed since {stats['changed_since']}, posted (skipped) "
        f"{stats['posted']}, line gone {stats['line_gone']}")
    return dict(stats, invoices=len(restored))


def forwards(apps, schema_editor):
    undo(apps)


class Migration(migrations.Migration):

    dependencies = [
        ('managementsys', '0124_fix_pos_invoice_item_ids'),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]

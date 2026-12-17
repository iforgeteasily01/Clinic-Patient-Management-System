"""Opname differences move stock at once; the 11-12-2026 count becomes the baseline.

Schema: ``StockReconciliation.status`` gains ``superseded`` (choices only, no SQL).

Data (user request 2026-12-17): ``services/opname_baseline.apply`` — exclude the
iPos imports, draw every sale still waiting for the journal, then apply the
count of gudang Utama at 10:30 WIB on 2026-12-11 from
``data_fixes/eva_opname_20261211.json``. Read that module before changing this.

It calls the service with **live** models, which is only safe while this is the
newest migration that touches those tables. So it skips itself on a database
with nothing to count (a fresh or test database), when it has already run, when
``CPMS_SKIP_OPNAME_BASELINE`` is set, and when gudang ``MEDYA`` is missing.

A failure must not stop the server: Server Manager migrates before it starts
Django, and a clinic without its server is worse than a baseline applied a day
late. The data step therefore runs in a savepoint. On an error it is rolled
back whole, the schema change still applies, an ``AuditLog`` row
(``metadata.repair = eva_opname_baseline_20261211_failed``) records the error,
and ``manage.py opname_baseline --apply`` retries it.

Not reversible in place — it moves stock and writes journal documents. Restore
the backup taken before the pull, or post a new opname.
"""
import os
import traceback

from django.db import migrations, models, transaction

TAG = 'eva_opname_baseline_20261211'


def forwards(apps, schema_editor):
    if os.environ.get('CPMS_SKIP_OPNAME_BASELINE'):
        print('\n  0134: CPMS_SKIP_OPNAME_BASELINE set — baseline not applied.')
        return
    InventoryItem = apps.get_model('managementsys', 'InventoryItem')
    Warehouse = apps.get_model('managementsys', 'Warehouse')
    AuditLog = apps.get_model('managementsys', 'AuditLog')
    if not InventoryItem.objects.exists() or not Warehouse.objects.filter(code='MEDYA').exists():
        return
    if AuditLog.objects.filter(metadata__repair=TAG).exists():
        return

    from managementsys.services import opname_baseline  # live models, see docstring

    print('\n  0134: applying the 11-12-2026 Utama count as the stock baseline…')
    try:
        with transaction.atomic():
            report = opname_baseline.apply(log=lambda s: print(s))
    except Exception as exc:  # noqa: BLE001 — must not block the server start
        print(f'\n  0134: BASELINE FAILED, nothing applied: {exc!r}\n'
              '  Run `manage.py opname_baseline --apply` after fixing it.')
        AuditLog.objects.create(
            action='CREATE', entity_type='StockOpnameSession', entity_id='',
            description=f'Baseline stok opname 11-12-2026 GAGAL, tidak ada yang diubah: {exc!r}'[:1000],
            metadata={'repair': f'{TAG}_failed', 'error': repr(exc),
                      'traceback': traceback.format_exc()[-4000:]},
        )
        return
    if 'skipped' in report:
        print(f'  0134: skipped — {report["skipped"]}')


class Migration(migrations.Migration):

    dependencies = [
        ('managementsys', '0133_problem_transactions'),
    ]

    operations = [
        migrations.AlterField(
            model_name='stockreconciliation',
            name='status',
            field=models.CharField(choices=[('open', 'Belum diputuskan'), ('resolved', 'Selesai'), ('superseded', 'Digantikan opname baru')], db_index=True, default='open', max_length=10),
        ),
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]

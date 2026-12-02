"""WITHDRAWN — this migration now does nothing. Kept only because production ran it.

As first written (commit 39d09a4), it re-pointed 1,249 POS invoice lines to the
item codes shown in the cashier export ``Invoices_20261202_171324.xlsx``. That
export turned out to be wrong for every line picked from the POS's online
search: the POS read a line's code by joining ``items.id = invoice_items.item_id``,
but for an online pick ``item_id`` is the *server* id, so the export named
whichever local item happened to own that rowid. About 340 of the lines it
"fixed" had been correct on the server (e.g. Cefixime Rp 5,600 became Collagen
Volume Rp 3,500,000). Item names in the export come from the same join, which is
why a name comparison appeared to confirm it.

Production applied the original on 2026-12-02. Every line it changed is listed in
an ``AuditLog`` row tagged ``metadata.repair = 'pos_item_id_repair_20261202'``,
and ``0125_undo_pos_item_id_repair`` puts those lines back. A database that has
not run 0124 gets nothing here and nothing to undo there.

The real repair needs the cashier's raw ``cashier.db`` (``invoice_items.item_code``
is stored straight from the POS line), not the export.
"""
from django.db import migrations

AUDIT_TAG = 'pos_item_id_repair_20261202'


class Migration(migrations.Migration):

    dependencies = [
        ('managementsys', '0123_stock_reconciliation'),
    ]

    operations = [
        migrations.RunPython(migrations.RunPython.noop, migrations.RunPython.noop),
    ]

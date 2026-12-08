"""Sales and returns move stock when they are saved, not when they are journalled.

Schema only. Existing rows keep ``stock_moved_at = NULL``:

* a **posted** invoice/return already moved its stock when the journal posted
  it (``Invoice.stock_is_out`` / ``SalesReturn.stock_is_back`` read that), but
  its per-line cost was never stored, so it is not invented here;
* an **unposted** one has not moved stock yet. The journal run still draws it at
  posting, exactly as before, until ``manage.py apply_pending_sale_stock
  --apply`` draws the backlog now. Moving that stock is deliberately a command
  and not part of this migration: it changes batch quantities on a live
  database, and the operator should see the dry run first.
"""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('managementsys', '0129_merge_farmasi_into_utama'),
    ]

    operations = [
        migrations.AddField(
            model_name='invoice',
            name='stock_moved_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='invoiceitem',
            name='cogs',
            field=models.DecimalField(decimal_places=2, default=0, max_digits=14),
        ),
        migrations.AddField(
            model_name='invoiceitem',
            name='stock_shortfall',
            field=models.DecimalField(decimal_places=3, default=0, max_digits=14),
        ),
        migrations.AddField(
            model_name='salesreturn',
            name='stock_moved_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]

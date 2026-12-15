"""Stop the seeded branch from shadowing Receipt Settings.

0113 created the default branch with a *copy* of SiteConfig's address lines and
phone. receipt_identity() prefers a non-blank branch value over SiteConfig, so
from then on editing those fields at /settings/receipt-settings saved but never
reached a receipt — and the page, which read the merged identity, reloaded
showing the branch's copy, so the edit looked lost.

A branch field still equal to SiteConfig's is that untouched copy, not a
deliberate per-branch override, so it is blanked and falls back again. Receipts
print exactly the same text the moment this runs; only later Receipt Settings
edits now take effect. A field someone set to something different at
/settings/branches is a real override and is left alone.
"""
from django.db import migrations

FIELDS = ('address_line1', 'address_line2', 'phone_fax')


def unshadow(apps, schema_editor):
    SiteConfig = apps.get_model('managementsys', 'SiteConfig')
    Branch = apps.get_model('managementsys', 'Branch')
    cfg = SiteConfig.objects.filter(pk=1).first()
    if cfg is None:
        return
    for field in FIELDS:
        value = getattr(cfg, field) or ''
        if value:
            Branch.objects.filter(**{field: value}).update(**{field: ''})


class Migration(migrations.Migration):
    dependencies = [
        ('managementsys', '0130_realtime_sale_stock'),
    ]

    # Not reversible in content (a blank field cannot say whether it was a
    # copy), but harmless to step back over: blank falls back to the same text.
    operations = [
        migrations.RunPython(unshadow, migrations.RunPython.noop),
    ]

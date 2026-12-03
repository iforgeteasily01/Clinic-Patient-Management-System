"""Fold gudang Farmasi into gudang Utama (2026-12-03).

The clinic runs one stock location now. Everything that points at Farmasi —
its batches, the documents that drew or will draw on them, its counts and
cases — is re-pointed at Utama, so Utama's stock, kartu stok and backdated
view read as one warehouse that always held both. Nothing is transferred and
nothing is journalled: no value moves, only the label on where it sits.

What is deliberately **not** moved:

* ``StockSnapshotLine`` — a snapshot is the stock *as it stood* when taken and
  copies the warehouse name beside the FK; re-pointing it would rewrite
  evidence.
* **Unposted ``IPOS-*`` invoices.** Prod still had ~25k of them on Farmasi on
  2026-12-02 (``exclude_ipos_invoices`` not yet run there). Unposted sales count
  as pending against their warehouse, so moving them would drive Utama's free
  stock deeply negative and the till would refuse items. Left on the inactive
  Farmasi they affect nothing; ``exclude_ipos_invoices --apply`` still finds
  them by prefix.

Stock opname: Farmasi's goods are physically in another room, so counting Utama
now means walking there too. Every item that had stock in Farmasi (plus any item
on a Farmasi template) is placed in its own section, ``EKS GUDANG FARMASI``, at
the end of Utama's template — including the few that sat in an Utama section.
The section can be renamed or rearranged afterwards on the template page.

Farmasi itself is kept (inactive, ``merged_into`` = Utama): snapshot lines still
name it, and a till still configured with its id is redirected rather than
refused (``Warehouse.resolve``).

Every moved row id and every template change is written into one ``AuditLog``
row (``metadata.repair`` = TAG), which is what the reverse reads. On a database
without exactly one Farmasi and one Utama — a fresh install, the test DB — this
does nothing.
"""
from django.db import migrations
from django.db.models import Max, Q

TAG = 'merge_farmasi_into_utama_20261203'
SECTION = 'EKS GUDANG FARMASI'

# (app_label, model_name) whose warehouse FK is a record of the past, not state.
FROZEN = {('managementsys', 'stocksnapshotline')}
# Handled by hand below: one template per warehouse, merged as a section.
TEMPLATE = ('managementsys', 'stockopnametemplate')


def _one(Warehouse, name, code):
    qs = Warehouse.objects.filter(Q(name__iexact=name) | Q(code=code))
    return qs.first() if qs.count() == 1 else None


def _warehouse_fks(apps):
    """Every concrete FK / one-to-one to Warehouse, as (model, field_name)."""
    for model in apps.get_models():
        meta = model._meta
        if meta.proxy or not meta.managed:
            continue
        for f in meta.concrete_fields:
            if f.is_relation and f.related_model is not None \
                    and f.related_model._meta.label_lower == 'managementsys.warehouse':
                yield model, f.name


def forward(apps, schema_editor):
    Warehouse = apps.get_model('managementsys', 'Warehouse')
    source = _one(Warehouse, 'Farmasi', '02')
    target = _one(Warehouse, 'Utama', 'MEDYA')
    if source is None or target is None or source.pk == target.pk or source.merged_into_id:
        return

    Batch = apps.get_model('managementsys', 'InventoryBatch')
    Item = apps.get_model('managementsys', 'InventoryItem')
    Template = apps.get_model('managementsys', 'StockOpnameTemplate')
    TItem = apps.get_model('managementsys', 'StockOpnameTemplateItem')
    OpnameItem = apps.get_model('managementsys', 'StockOpnameItem')
    AuditLog = apps.get_model('managementsys', 'AuditLog')

    # ── Which items go to the separate opname section. Read before the batches
    #    move, while "in Farmasi" still means something.
    src_tmpl = Template.objects.filter(warehouse=source).first()
    src_tmpl_rows = []
    order = []
    if src_tmpl is not None:
        for ti in TItem.objects.filter(template=src_tmpl).order_by('section_order', 'item_order'):
            src_tmpl_rows.append([ti.item_id, ti.section, ti.section_order, ti.item_order])
            order.append(ti.item_id)
    stocked = set(Batch.objects.filter(warehouse=source, quantity_remaining__gt=0)
                  .values_list('item_id', flat=True))
    order += [pk for pk in Item.objects.filter(pk__in=stocked).order_by('code')
              .values_list('pk', flat=True) if pk not in order]

    # ── A count can hold an item once per warehouse; two would collide.
    src_pairs = set(OpnameItem.objects.filter(warehouse=source).values_list('session_id', 'item_id'))
    clash = [
        p for p in OpnameItem.objects
        .filter(warehouse=target, session_id__in={s for s, _ in src_pairs})
        .values_list('session_id', 'item_id')
        if p in src_pairs
    ][:10]
    if clash:
        raise RuntimeError(
            f'{TAG}: stok opname menghitung item yang sama di Farmasi dan Utama '
            f'dalam satu sesi (sesi, item): {clash}. Selesaikan dulu, lalu migrate lagi.'
        )

    # ── Re-point every reference.
    moved = {}
    skipped_ipos = 0
    for model, field in _warehouse_fks(apps):
        key = (model._meta.app_label, model._meta.model_name)
        if key in FROZEN or key == TEMPLATE:
            continue
        qs = model._default_manager.filter(**{field: source})
        if key == ('managementsys', 'invoice'):
            ipos = Q(invoice_number__startswith='IPOS') & Q(posting_status='unposted')
            skipped_ipos = qs.filter(ipos).count()
            qs = qs.exclude(ipos)
        ids = list(qs.values_list('pk', flat=True))
        if not ids:
            continue
        model._default_manager.filter(pk__in=ids).update(**{field: target})
        moved[f'{model._meta.label}.{field}'] = ids

    # ── Utama's opname template gets the separate section.
    prior = {}
    tmpl_created = False
    if order:
        tgt_tmpl = Template.objects.filter(warehouse=target).first()
        if tgt_tmpl is None:
            tgt_tmpl = Template.objects.create(warehouse=target)
            tmpl_created = True
        for ti in TItem.objects.filter(template=tgt_tmpl, item_id__in=order):
            prior[str(ti.item_id)] = [ti.section, ti.section_order, ti.item_order]
        TItem.objects.filter(template=tgt_tmpl, item_id__in=order).delete()
        last = TItem.objects.filter(template=tgt_tmpl).aggregate(m=Max('section_order'))['m']
        section_order = 0 if last is None else last + 1
        TItem.objects.bulk_create([
            TItem(template=tgt_tmpl, item_id=item_id, section=SECTION,
                  section_order=section_order, item_order=i)
            for i, item_id in enumerate(order)
        ])
    if src_tmpl is not None:
        src_tmpl.delete()

    was_active = source.is_active
    source.is_active = False
    source.merged_into = target
    source.save(update_fields=['is_active', 'merged_into'])

    total = sum(len(v) for v in moved.values())
    breakdown = ', '.join(f'{k.split(".")[1]} {len(v)}' for k, v in moved.items())
    AuditLog.objects.create(
        action='MERGE',
        entity_type='Warehouse',
        entity_id=str(source.pk),
        source='app',
        description=(
            f'Gudang {source.name} digabung ke {target.name}: {total} baris dipindahkan '
            f'({breakdown}). '
            f'{len(order)} item ditempatkan di seksi stok opname "{SECTION}"'
            + (f', {len(prior)} di antaranya dipindah dari seksi lain' if prior else '')
            + '.'
            + (f' {skipped_ipos} faktur IPOS belum diposting tetap di {source.name}.'
               if skipped_ipos else '')
        ),
        metadata={
            'repair': TAG,
            'source_id': source.pk,
            'target_id': target.pk,
            'source_was_active': was_active,
            'moved': moved,
            'skipped_unposted_ipos': skipped_ipos,
            'section': SECTION,
            'section_items': order,
            'section_prior': prior,
            'target_template_created': tmpl_created,
            'source_template_rows': src_tmpl_rows,
        },
    )


def backward(apps, schema_editor):
    Warehouse = apps.get_model('managementsys', 'Warehouse')
    Template = apps.get_model('managementsys', 'StockOpnameTemplate')
    TItem = apps.get_model('managementsys', 'StockOpnameTemplateItem')
    AuditLog = apps.get_model('managementsys', 'AuditLog')

    log = (AuditLog.objects.filter(entity_type='Warehouse', metadata__repair=TAG)
           .order_by('-id').first())
    if log is None:
        return
    m = log.metadata
    source = Warehouse.objects.get(pk=m['source_id'])
    target = Warehouse.objects.get(pk=m['target_id'])

    for key, ids in m['moved'].items():
        label, field = key.rsplit('.', 1)
        model = apps.get_model(label)
        model._default_manager.filter(pk__in=ids, **{field: target}).update(**{field: source})

    tgt_tmpl = Template.objects.filter(warehouse=target).first()
    if tgt_tmpl is not None:
        TItem.objects.filter(template=tgt_tmpl, section=m['section'],
                             item_id__in=m['section_items']).delete()
        present = set(TItem.objects.filter(template=tgt_tmpl).values_list('item_id', flat=True))
        TItem.objects.bulk_create([
            TItem(template=tgt_tmpl, item_id=int(item_id), section=sec,
                  section_order=so, item_order=io)
            for item_id, (sec, so, io) in m['section_prior'].items()
            if int(item_id) not in present
        ])
        if m['target_template_created'] and not TItem.objects.filter(template=tgt_tmpl).exists():
            tgt_tmpl.delete()
    if m['source_template_rows']:
        src_tmpl, _ = Template.objects.get_or_create(warehouse=source)
        TItem.objects.bulk_create([
            TItem(template=src_tmpl, item_id=item_id, section=sec, section_order=so, item_order=io)
            for item_id, sec, so, io in m['source_template_rows']
        ], ignore_conflicts=True)

    source.is_active = m['source_was_active']
    source.merged_into = None
    source.save(update_fields=['is_active', 'merged_into'])

    AuditLog.objects.create(
        action='MERGE_UNDO',
        entity_type='Warehouse',
        entity_id=str(source.pk),
        source='app',
        description=f'Penggabungan gudang {source.name} ke {target.name} dibatalkan (migrasi 0129 dibalik).',
        metadata={'repair': f'{TAG}_undo', 'log_id': log.pk},
    )


class Migration(migrations.Migration):

    dependencies = [
        ('managementsys', '0128_warehouse_merged_into'),
    ]

    operations = [
        migrations.RunPython(forward, backward),
    ]

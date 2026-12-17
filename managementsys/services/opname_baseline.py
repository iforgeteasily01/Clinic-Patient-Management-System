"""The 11 December 2026 count of gudang Utama as the new stock baseline.

WHY
---
On 2026-12-17 the user asked that, from then on, stock in production follows
every sale as it is saved and nothing shows "stok belum dipotong" any more, with
opname differences reaching the books through the journal run. The physical
count is ``EVA_Daftar item.xlsx`` — the shelf at **10:30 WIB on 2026-12-11** —
converted to ``data_fixes/eva_opname_20261211.json`` with every non-exact item
decision written beside its row.

WHAT IT DOES (one transaction, migration 0134 or ``manage.py opname_baseline``)
------------------------------------------------------------------------------
1. ``exclude_ipos`` — unposted ``IPOS-*`` imports become ``excluded``; they must
   never draw CPMS stock.
2. ``apply_pending_backlog`` — every sale/return saved before real-time stock
   (0130) that still waits for the journal moves now, at its FIFO cost. After
   this nothing is "pending", which is what removes the notes.
3. Open opname cases of Utama (filed 0123 → 0134, never applied) are
   superseded: the count replaces them.
4. One completed ``StockOpnameSession`` dated 2026-12-11 for Utama whose rows
   are the count, applied at once (``stock_reconciliation.create_cases``).

The book each row is compared with is the book **at the count**, not now:

    book at 10:30 on the 11th = on hand now − every applied kartu-stok movement after it

so sales and purchases keyed after the count stay where they are. A sale keyed
late for something sold before 10:30 shows as a shortage — accepted by the user.

Which items (user decisions 2026-12-17)
---------------------------------------
* A row's count is applied to the item the JSON maps it to (``map``); a code
  missing from this database falls back to the row's own code, then gives up.
* Physical items of Utama with stock that no row names are **set to zero**.
* Except: ``GR-*`` items (opened packs / compounding stock in gram, ml or
  tablet), which the iPos-style list never counts; and ``protect`` items, named
  by rows whose count is ambiguous ("10tb (80gr)"). Both keep their stock.
* Only Utama. The Treatment warehouse is never touched.

Every difference is booked to 5000900 Koreksi (``DEFAULT_TREATMENT``) on
2026-12-11 and can be switched to HPP on ``/inventory/reconciliation`` until the
journal run posts it.

Idempotent: a second run finds its ``AuditLog`` row (``metadata.repair``) and
stops. ``dry_run`` does everything and rolls back, so its report is the real one.
"""
from __future__ import annotations

import datetime
import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from ..models import (
    JAKARTA_TZ, AppUser, AuditLog, InventoryBatch, InventoryItem, StockOpnameItem,
    StockOpnameSession, Warehouse,
)
from .legacy_backlog import apply_pending_backlog, exclude_ipos
from .stock_card import APPLIED, item_movements
from .stock_reconciliation import create_cases, pending_sale_quantities, supersede_open_cases

DATA_FILE = Path(__file__).resolve().parent.parent / 'data_fixes' / 'eva_opname_20261211.json'
REPAIR_TAG = 'eva_opname_baseline_20261211'
ZERO = Decimal('0')
QTY = Decimal('0.0001')


class _Rollback(Exception):
    pass


def load(path=DATA_FILE):
    with open(path, encoding='utf-8') as fh:
        return json.load(fh)


def already_applied():
    return AuditLog.objects.filter(metadata__repair=REPAIR_TAG).exists()


def is_gram_item(item):
    return item.code.strip().upper().startswith('GR-')


class _Items:
    """Code → item, exact first, then a unique case-insensitive match."""

    def __init__(self):
        self.by_code = {}
        self.by_ci = defaultdict(list)
        for it in InventoryItem.objects.all():
            self.by_code[it.code] = it
            self.by_ci[it.code.strip().lower()].append(it)

    def get(self, code):
        if code is None:
            return None
        if code in self.by_code:
            return self.by_code[code]
        hits = self.by_ci.get(str(code).strip().lower(), [])
        return hits[0] if len(hits) == 1 else None


def _on_hand(warehouse_id):
    rows = (InventoryBatch.objects.filter(warehouse_id=warehouse_id)
            .values('item_id').annotate(q=Sum('quantity_remaining')))
    return {r['item_id']: r['q'] or ZERO for r in rows}


def _after(item, warehouse_id, counted_at):
    """Net applied movement of ``item`` in the warehouse after ``counted_at``."""
    net = ZERO
    for m in item_movements(item, warehouse_id=warehouse_id):
        if m.status != APPLIED or m.warehouse is None or m.warehouse.id != warehouse_id:
            continue
        if m.at > counted_at:
            net += m.quantity
    return net


def plan(data, warehouse):
    """Which item each row lands on, and the full set of rows to count.

    Returns a dict with ``lines`` (one per item counted or zeroed), ``protected``,
    ``gram_kept``, ``unmatched`` and ``conflicts``.
    """
    counted_at = datetime.datetime.fromisoformat(data['counted_at'])
    items = _Items()
    counts, sources = {}, defaultdict(list)
    protected, unmatched, conflicts = {}, [], []

    for row in data['rows']:
        action = row['action']
        if action == 'protect':
            for code in row['protect']:
                it = items.get(code)
                if it is not None:
                    protected.setdefault(it.id, (it, row))
            continue
        target = None
        if action == 'map':
            target = items.get(row['to']) or items.get(row['code'])
        elif action == 'none':
            # An item created since the mapping was built carries the row's code.
            target = items.get(row['code'])
        if target is None or row.get('count') is None:
            unmatched.append(row)
            continue
        if target.is_service:
            unmatched.append({**row, 'why': f'{row.get("why", "")}; item {target.code} adalah jasa'})
            continue
        if target.id in counts:
            conflicts.append((target, sources[target.id][0], row))
        counts[target.id] = counts.get(target.id, 0) + int(row['count'])
        sources[target.id].append(row)

    # Two rows on one item: the sum is not a count anybody made. Keep its stock.
    for target, first, _second in conflicts:
        counts.pop(target.id, None)
        protected.setdefault(target.id, (target, first))

    on_hand = _on_hand(warehouse.id)
    by_id = {it.id: it for it in InventoryItem.objects.filter(
        id__in=set(counts) | {i for i, q in on_hand.items() if q != 0})}

    lines, gram_kept = [], []
    for item_id, item in sorted(by_id.items(), key=lambda kv: kv[1].code.lower()):
        if item_id in protected:
            continue
        if item_id in counts:
            physical, how = Decimal(counts[item_id]), 'counted'
        elif item.is_service and on_hand.get(item_id, ZERO) == 0:
            continue
        elif is_gram_item(item):
            gram_kept.append((item, on_hand.get(item_id, ZERO)))
            continue
        else:
            physical, how = ZERO, 'zeroed'
        now = on_hand.get(item_id, ZERO)
        after = _after(item, warehouse.id, counted_at)
        book = now - after
        lines.append({
            'item': item, 'how': how, 'rows': sources.get(item_id, []),
            'on_hand_now': now, 'after_count': after, 'book_at_count': book,
            'physical': physical, 'difference': physical - book,
            'expected_now': max(physical + after, ZERO),
        })
    return {
        'counted_at': counted_at, 'lines': lines,
        'protected': [(it, row, on_hand.get(it.id, ZERO)) for it, row in protected.values()],
        'gram_kept': gram_kept, 'unmatched': unmatched, 'conflicts': conflicts,
    }


def _actor():
    return (AppUser.objects.filter(display_name__iexact='admin', role='superuser').first()
            or AppUser.objects.filter(role='superuser').order_by('id').first())


def apply(*, data=None, dry_run=False, actor=None, log=print):
    """Run the whole baseline. Returns the report (``skipped`` when nothing to do).

    ``dry_run`` raises out of the atomic block after the work, so the database
    rolls back; the exception must cross the ``with`` for that to happen.
    """
    data = data or load()
    holder = {}
    try:
        with transaction.atomic():
            if already_applied():
                return {'skipped': 'already applied'}
            warehouse = Warehouse.objects.filter(code=data['warehouse_code']).first()
            if warehouse is None:
                return {'skipped': f'no warehouse {data["warehouse_code"]}'}
            warehouse = warehouse.resolve()
            holder['report'] = _run(data, warehouse, actor or _actor(), log)
            if dry_run:
                raise _Rollback
    except _Rollback:
        holder['report']['dry_run'] = True
    return holder['report']


def _run(data, warehouse, actor, log):
    excluded = exclude_ipos()
    log(f'  iPos imports excluded: {excluded}')
    backlog = apply_pending_backlog()
    log(f'  Legacy sales drawn now: {backlog["invoices"]} invoices, '
        f'Rp {backlog["cost"]:,.0f}; returns restocked: {backlog["returns"]}; '
        f'shortfall lines: {len(backlog["shortfalls"])}')

    p = plan(data, warehouse)
    counted_at = p['counted_at']
    session = StockOpnameSession.objects.create(
        date=counted_at.astimezone(JAKARTA_TZ).date(),
        conducted_by='EVA (daftar item, impor)',
        notes=(f'Stok opname gudang {warehouse.name} pukul '
               f'{counted_at.astimezone(JAKARTA_TZ):%H:%M} tgl '
               f'{counted_at.astimezone(JAKARTA_TZ):%d-%m-%Y}, dari "{data["source"]}". '
               'Dibandingkan dengan stok sistem pada saat itu; penjualan & pembelian '
               'sesudahnya tetap. Barang yang tidak ada di daftar dinolkan, kecuali '
               'item GR- dan item yang hitungannya belum pasti.'),
        status='draft', warehouse=warehouse, started_at=counted_at, created_by=actor,
    )
    superseded = supersede_open_cases(session, warehouse_id=warehouse.id)

    book = {}
    for ln in p['lines']:
        it = ln['item']
        src = '; '.join(f'baris {r["row"]} "{r["code"]}"' for r in ln['rows'])
        note = (f'{src} ({ln["rows"][0]["why"]})' if ln['rows'] else
                'Tidak ada di daftar EVA — dinolkan')
        StockOpnameItem.objects.create(
            session=session, item=it, warehouse=warehouse,
            shelf1_qty=int(ln['physical']), shelf2_qty=0,
            system_qty=max(0, int(ln['book_at_count'])), notes=note[:2000],
        )
        book[it.id] = ln['book_at_count']
    session.status = 'completed'
    session.completed_at = timezone.now()
    session.save()
    cases = {c.item_id: c for c in create_cases(session, actor, book=book)}

    # Self-check: every row now holds what the count says it should, and no
    # sale is left waiting for the journal anywhere.
    after_hand = _on_hand(warehouse.id)
    mismatches = [
        {'code': ln['item'].code, 'expected': str(ln['expected_now']),
         'actual': str(after_hand.get(ln['item'].id, ZERO))}
        for ln in p['lines']
        if after_hand.get(ln['item'].id, ZERO) != ln['expected_now']
    ]
    pending_left = sum(pending_sale_quantities().values(), ZERO)
    log(f'  Check: {len(mismatches)} item(s) off their expected stock; '
        f'{pending_left} unit(s) still waiting for the journal')

    value_short = sum((c.value for c in cases.values() if c.difference < 0), ZERO)
    value_surplus = sum((c.value for c in cases.values() if c.difference > 0), ZERO)
    for ln in p['lines']:
        ln['case'] = cases.get(ln['item'].id)

    AuditLog.objects.create(
        performed_by=actor, action='CREATE', entity_type='StockOpnameSession',
        entity_id=str(session.id),
        description=(
            f'Baseline stok opname {warehouse.name} 11-12-2026 10:30 ({data["source"]}): '
            f'{sum(1 for l in p["lines"] if l["how"] == "counted")} item dihitung, '
            f'{sum(1 for l in p["lines"] if l["how"] == "zeroed")} dinolkan, '
            f'{len(cases)} selisih (susut Rp {value_short:,.0f}, lebih Rp {value_surplus:,.0f}) '
            'dijurnal ke Koreksi 5000900 kecuali diubah ke HPP.'),
        metadata={
            'repair': REPAIR_TAG, 'session_id': session.id,
            'ipos_excluded': excluded,
            'backlog_invoices': backlog['invoices'], 'backlog_cost': str(backlog['cost']),
            'backlog_returns': backlog['returns'],
            'backlog_shortfall_lines': len(backlog['shortfalls']),
            'superseded_cases': superseded,
            'cases': len(cases), 'shortage_value': str(value_short),
            'check_mismatches': mismatches, 'pending_units_left': str(pending_left),
            'surplus_value': str(value_surplus),
            'protected': [{'item_id': it.id, 'code': it.code, 'row': row['row'],
                           'on_hand': str(q)} for it, row, q in p['protected']],
            'gram_kept': [{'item_id': it.id, 'code': it.code, 'on_hand': str(q)}
                          for it, q in p['gram_kept']],
            'unmatched_rows': [{'row': r['row'], 'code': r['code'], 'count': r.get('count'),
                                'raw': r.get('raw_count')} for r in p['unmatched']],
        },
    )
    log(f'  Opname #{session.id}: {len(p["lines"])} rows, {len(cases)} differences, '
        f'shortage Rp {value_short:,.0f}, surplus Rp {value_surplus:,.0f}; '
        f'{len(superseded)} open cases superseded')
    return {'session': session, 'plan': p, 'cases': cases, 'backlog': backlog,
            'ipos_excluded': excluded, 'superseded': superseded,
            'shortage_value': value_short, 'surplus_value': value_surplus,
            'mismatches': mismatches, 'pending_left': pending_left}

"""Bring CPMS sales in line with an iPos backup, iPos being the reference.

WHY
---
iPos stayed in daily use beside CPMS through November 2026 and the clinic
treats it as the correct record of what was sold. Compared against the
2026-11-30 backup, CPMS (Jan–Nov 2026) was Rp 318.0 M higher, and the bridge
closed to the rupiah:

* 160 iPos ``IK`` rows imported as sales — IK is an internal stock issue
  (to Kirana, the facial room, the Serpong warehouse), not a sale;
* 265 June sales held twice — once as the ``IPOS-*`` import, once keyed into
  CPMS as ``INV-*`` during the parallel run;
* sales only in CPMS, sales only in iPos, and visits billed a different amount.

The user decided (2026-12-15) that iPos is correct up to November: void what
iPos does not have, add what CPMS is missing, and correct amounts.

MATCHING
--------
CPMS invoice dates are *keying* dates (sales were back-entered in bursts), so a
CPMS invoice may sit up to 45 days after its iPos sale, or a week before it.
Passes, each only over what earlier passes left:

1. ``IPOS-<no>`` is the import of iPos sale ``<no>`` — matched by number.
2. *exact* — same patient, same amount, nearest in time.
3. *split* — 2–4 CPMS invoices of one patient, keyed within a day, summing to
   one iPos sale; *merge* is the reverse (one invoice = 2–3 iPos sales).
4. *amount_diff* — same patient within 10 days, amounts differ.
5. *code_differs* — same amount, different patient code (new CPMS patients get
   six-digit numbers, so H000638 here is H00638 in iPos).
6. *shared bill* — iPos bills a family in one transaction while CPMS splits it
   per patient; an amount_diff gap filled exactly by another patient's leftover
   invoice is the same money.

ACTIONS
-------
* **void** — every ``IPOS-*/IK/`` import; an ``IPOS-*`` import whose iPos sale
  is also matched by an ``INV-*`` (the INV is kept: it carries the items, the
  payment method and usually the ledger posting); a CPMS invoice no pass
  matched (dated up to the backup's last sale, Rp 0 invoices excepted — those
  are package redemptions, not money).
* **edit** — a group whose amounts still differ. Its earliest invoice takes
  the iPos lines, header and payment; any other invoice in the group is voided.
* **create** — an iPos sale with no CPMS counterpart, dated at the iPos time,
  through the ordinary create path as a normal sale (stock drawn now).

Every action runs through the same code as the app (void = ``DELETE``,
edit = ``PUT``, create = ``create_invoice``) with the stock guard off — a
sale from months ago is recorded even when its units are no longer free, and
the shortfall is stored on the line. Each action is its own transaction and
writes an ``AuditLog`` row tagged ``metadata.repair = REPAIR_TAG``.

The plan is recomputed on every run, so a rerun after ``--apply`` finds
nothing left to do.
"""
from __future__ import annotations

import datetime as dt
import itertools
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from django.db import transaction

from ..models import (
    AuditLog, Branch, Invoice, InventoryItem, Patient, PaymentMethod, Warehouse,
)

JAKARTA = ZoneInfo('Asia/Jakarta')
REPAIR_TAG = 'reconcile_ipos_sales'
IPOS_PREFIX = 'IPOS-'

LAG_MIN, LAG_MAX = -7, 45      # CPMS keyed up to 45 days after iPos, a week before
AMOUNT_DIFF_DAYS = 10
CODE_DIFF_LAG = (-2, 30)
ZERO = Decimal('0')
CENT = Decimal('0.01')

# iPos tender column (+ bank) -> CPMS payment method name. Learned from the
# exact matches: e.g. 837 of 853 'kredit' sales are Transfer BCA in CPMS.
TENDER_METHODS = {
    'tunai': 'Cash',
    'kredit': 'Transfer BCA',
    ('debit', 'QRMANDIRI'): 'QRIS Mandiri',
    ('debit', 'BCA'): 'Debit BCA',
    ('debit', 'MANDIRI'): 'Debit Mandiri',
    ('kk', 'BCA'): 'Kredit BCA',
    ('kk', 'MANDIRI'): 'Kredit Mandiri',
}


class ReconciliationError(Exception):
    """The plan cannot be built safely (an unmapped tender, a missing method)."""


# ── Data ──────────────────────────────────────────────────────────────────

@dataclass
class IposSale:
    no: str
    t: dt.datetime                 # Jakarta-aware
    pat: str                       # upper-cased kodesupel
    amt: Decimal
    name: str = ''
    note: str = ''
    subtotal: Decimal = ZERO
    discount: Decimal = ZERO
    tax: Decimal = ZERO
    charges: Decimal = ZERO
    tenders: dict = field(default_factory=dict)   # see _tenders
    lines: list = field(default_factory=list)     # [{code, name, qty, price, pct, total}]


@dataclass
class CpmsInvoice:
    id: int
    no: str
    t: dt.datetime                 # Jakarta-aware
    pat: str
    amt: Decimal

    @property
    def imported(self):
        return self.no.startswith(IPOS_PREFIX)

    @property
    def internal_issue(self):
        return self.imported and '/IK/' in self.no


@dataclass
class Group:
    kind: str
    cpms: list
    ipos: list


@dataclass
class Plan:
    cutoff: dt.datetime
    voids: list = field(default_factory=list)     # [(CpmsInvoice, reason)]
    edits: list = field(default_factory=list)     # [(keeper, [others], [IposSale])]
    creates: list = field(default_factory=list)   # [IposSale]
    groups: list = field(default_factory=list)


# ── Loading ───────────────────────────────────────────────────────────────

def _aware(naive):
    return naive.replace(tzinfo=JAKARTA)


def _money(v):
    """iPos keeps three decimals; CPMS money fields take two."""
    return Decimal(v or 0).quantize(CENT, ROUND_HALF_UP)


def load_ipos_sales(conn, since):
    """Every iPos KSR sale from ``since`` (a date) on, header and tenders."""
    cur = conn.cursor()
    cur.execute("""
        SELECT h.notransaksi, h.tanggal, upper(trim(coalesce(h.kodesupel, ''))),
               h.totalakhir, coalesce(s.nama, ''), coalesce(h.keterangan, ''),
               h.subtotal, h.potnomfaktur, h.pajak, h.biayalain,
               h.jmltunai, h.jmldebit, upper(coalesce(h.byr_debit_bank, '')),
               h.jmlkk, upper(coalesce(h.byr_kk_bank, '')), h.jmlkredit,
               h.jmlemoney, h.jmldeposit
        FROM tbl_ikhd h LEFT JOIN tbl_supel s ON s.kode = h.kodesupel
        WHERE h.tipe = 'KSR' AND h.tanggal >= %s
        ORDER BY h.tanggal, h.notransaksi
    """, [since])
    out = []
    for r in cur.fetchall():
        d = [_money(v) for v in r[6:12]] + [r[12]] + [_money(r[13]), r[14]] \
            + [_money(v) for v in r[15:18]]
        out.append(IposSale(
            no=r[0], t=_aware(r[1]), pat=r[2], amt=_money(r[3]), name=r[4].strip(),
            note=r[5].strip(), subtotal=d[0], discount=d[1], tax=d[2], charges=d[3],
            tenders={'tunai': d[4], 'debit': (d[5], d[6]), 'kk': (d[7], d[8]),
                     'kredit': d[9], 'emoney': d[10], 'deposit': d[11]},
        ))
    return out


def load_ipos_lines(conn, sales):
    """Fill ``lines`` on the given sales (only the ones an action needs)."""
    by_no = {s.no: s for s in sales}
    if not by_no:
        return
    cur = conn.cursor()
    cur.execute("""
        SELECT d.notransaksi, upper(trim(d.kodeitem)), coalesce(i.namaitem, d.kodeitem),
               d.jumlah, d.harga, d.potongan, d.total
        FROM tbl_ikdt d LEFT JOIN tbl_item i ON i.kodeitem = d.kodeitem
        WHERE d.notransaksi = ANY(%s)
        ORDER BY d.notransaksi, d.nobaris, d.iddetail
    """, [list(by_no)])
    for s in sales:
        s.lines = []
    for no, code, name, qty, price, pct, total in cur.fetchall():
        by_no[no].lines.append({
            'code': code, 'name': name.strip(), 'qty': Decimal(qty), 'price': _money(price),
            'pct': Decimal(pct or 0), 'total': _money(total),
        })


def load_cpms_invoices(since):
    """Non-voided CPMS invoices dated from a week before ``since`` on."""
    lo = dt.datetime.combine(since, dt.time(), JAKARTA) + dt.timedelta(days=LAG_MIN)
    rows = (Invoice.objects.filter(datetime__gte=lo, is_voided=False)
            .values_list('id', 'invoice_number', 'datetime', 'patient_no_id', 'grand_total'))
    return [CpmsInvoice(id=i, no=n, t=t.astimezone(JAKARTA), pat=(p or '').strip().upper(), amt=a)
            for i, n, t, p, a in rows]


# ── Matching ──────────────────────────────────────────────────────────────

def _days(x, y):
    """Calendar days from iPos sale ``y`` to CPMS invoice ``x`` (Jakarta)."""
    return (x.t.date() - y.t.date()).days


def _gap_seconds(x, y):
    return abs((x.t - y.t).total_seconds())


def _within_a_day(items):
    ts = [i.t for i in items]
    return (max(ts) - min(ts)).days <= 1


def match(ipos_sales, cpms_invoices):
    """Pair CPMS invoices with iPos sales. Returns (groups, cpms_left, ipos_left).

    ``ipos_left`` excludes sales whose ``IPOS-`` import exists — the import is
    their counterpart. ``groups`` holds every INV-to-iPos pairing; an import
    is linked separately (see ``build_plan``).
    """
    ipos = sorted(ipos_sales, key=lambda s: (s.t, s.no))
    native = sorted((c for c in cpms_invoices if not c.imported), key=lambda c: (c.t, c.id))
    used_i, used_c, groups = set(), set(), []

    # A sale already imported as IPOS-* is a twin of a CPMS invoice only when
    # both were keyed live during the parallel run, i.e. within a day. With the
    # 45-day keying window, a patient's extra CPMS invoice for a repeat
    # treatment at the same price would otherwise pair with an older, genuine
    # iPos sale and void its import instead of the extra invoice.
    imported = {c.no[len(IPOS_PREFIX):] for c in cpms_invoices if c.imported}

    def win(x, y, lo=LAG_MIN, hi=LAG_MAX):
        d = _days(x, y)
        return lo <= d <= hi and (y.no not in imported or abs(d) <= 1)

    def take(kind, xs, ys):
        used_c.update(x.id for x in xs)
        used_i.update(y.no for y in ys)
        groups.append(Group(kind, list(xs), list(ys)))

    def free_c():
        return [x for x in native if x.id not in used_c]

    def free_i():
        return [y for y in ipos if y.no not in used_i]

    # exact
    pool = defaultdict(list)
    for y in ipos:
        if y.pat:
            pool[(y.pat, y.amt)].append(y)
    for x in native:
        if not x.pat:
            continue
        cs = [y for y in pool.get((x.pat, x.amt), ()) if y.no not in used_i and win(x, y)]
        if cs:
            take('exact', [x], [min(cs, key=lambda y: (_gap_seconds(x, y), y.no))])

    # split: several invoices = one sale
    by_pat_c = defaultdict(list)
    for x in free_c():
        if x.pat:
            by_pat_c[x.pat].append(x)
    for y in free_i():
        if not y.pat:
            continue
        cs = [x for x in by_pat_c.get(y.pat, ()) if x.id not in used_c and win(x, y)]
        for n in (2, 3, 4):
            hit = next((c for c in itertools.combinations(cs, n)
                        if sum(x.amt for x in c) == y.amt and _within_a_day(c)), None)
            if hit:
                take('split', hit, [y])
                break

    # merge: one invoice = several sales
    by_pat_i = defaultdict(list)
    for y in free_i():
        if y.pat:
            by_pat_i[y.pat].append(y)
    for x in free_c():
        if not x.pat:
            continue
        ys = [y for y in by_pat_i.get(x.pat, ()) if y.no not in used_i and win(x, y)]
        for n in (2, 3):
            hit = next((c for c in itertools.combinations(ys, n)
                        if sum(y.amt for y in c) == x.amt and _within_a_day(c)), None)
            if hit:
                take('merge', [x], hit)
                break

    # amount_diff: same patient, nearby, amounts differ
    by_pat_c = defaultdict(list)
    for x in free_c():
        if x.pat:
            by_pat_c[x.pat].append(x)
    for y in free_i():
        if not y.pat:
            continue
        cs = [x for x in by_pat_c.get(y.pat, ())
              if x.id not in used_c and win(x, y, -AMOUNT_DIFF_DAYS, AMOUNT_DIFF_DAYS)]
        if cs:
            first = min(cs, key=lambda x: (_gap_seconds(x, y), x.id))
            take('amount_diff', [x for x in cs if abs((x.t.date() - first.t.date()).days) <= 1], [y])

    # code_differs: same amount, nearby, different patient code
    pool = defaultdict(list)
    for y in free_i():
        pool[y.amt].append(y)
    for x in free_c():
        cs = [y for y in pool.get(x.amt, ()) if y.no not in used_i and win(x, y, *CODE_DIFF_LAG)]
        if cs:
            take('code_differs', [x], [min(cs, key=lambda y: (_gap_seconds(x, y), y.no))])

    # shared bill: an amount_diff gap filled exactly by leftovers of another patient
    for g in groups:
        if g.kind != 'amount_diff':
            continue
        gap = sum(y.amt for y in g.ipos) - sum(x.amt for x in g.cpms)
        if gap > 0:
            cs = sorted((x for x in free_c() if win(x, g.ipos[0])),
                        key=lambda x: (_gap_seconds(x, g.ipos[0]), x.id))[:30]
            for n in (1, 2, 3):
                hit = next((c for c in itertools.combinations(cs, n)
                            if sum(x.amt for x in c) == gap), None)
                if hit:
                    g.cpms.extend(hit)
                    used_c.update(x.id for x in hit)
                    g.kind = 'shared_bill'
                    break
        elif gap < 0:
            ys = sorted((y for y in free_i() if win(g.cpms[0], y)),
                        key=lambda y: (_gap_seconds(g.cpms[0], y), y.no))[:30]
            for n in (1, 2):
                hit = next((c for c in itertools.combinations(ys, n)
                            if sum(y.amt for y in c) == -gap), None)
                if hit:
                    g.ipos.extend(hit)
                    used_i.update(y.no for y in hit)
                    g.kind = 'shared_bill'
                    break

    return groups, free_c(), free_i()


def build_plan(ipos_sales, cpms_invoices, *, since):
    """Decide every void, edit and create. Pure: reads nothing else."""
    cutoff = max(s.t for s in ipos_sales)
    lo = dt.datetime.combine(since, dt.time(), JAKARTA)
    in_period = lambda c: lo <= c.t <= cutoff
    plan = Plan(cutoff=cutoff)

    imports = {c.no[len(IPOS_PREFIX):]: c for c in cpms_invoices if c.imported}
    ipos_nos = {s.no for s in ipos_sales}

    for c in cpms_invoices:
        if c.internal_issue and in_period(c):
            plan.voids.append((c, 'ipos_internal_issue'))
        elif c.imported and in_period(c) and c.no[len(IPOS_PREFIX):] not in ipos_nos:
            plan.voids.append((c, 'not_in_ipos'))

    groups, cpms_left, ipos_left = match(ipos_sales, cpms_invoices)
    plan.groups = groups
    for g in groups:
        for y in g.ipos:
            twin = imports.get(y.no)
            if twin is not None:
                plan.voids.append((twin, 'duplicate_of_cpms_sale'))
        if sum(x.amt for x in g.cpms) != sum(y.amt for y in g.ipos):
            keeper, *others = sorted(g.cpms, key=lambda x: (x.t, x.id))
            plan.edits.append((keeper, others, g.ipos))
            plan.voids.extend((o, 'merged_into_corrected_visit') for o in others)

    for x in cpms_left:
        if in_period(x) and x.amt != ZERO:
            plan.voids.append((x, 'not_in_ipos'))
    for y in ipos_left:
        if y.no not in imports and lo <= y.t <= cutoff:
            plan.creates.append(y)

    plan.voids.sort(key=lambda v: (v[0].t, v[0].id))
    plan.edits.sort(key=lambda e: (e[0].t, e[0].id))
    plan.creates.sort(key=lambda s: (s.t, s.no))
    return plan


# ── Translating an iPos sale into a CPMS payload ──────────────────────────

class Resolver:
    """CPMS lookups for items, patients, payment methods, branch and warehouse."""

    def __init__(self, warehouse_code='MEDYA'):
        self.items_by_code = {}
        by_name = defaultdict(list)
        for i in InventoryItem.objects.values('id', 'code', 'name'):
            self.items_by_code.setdefault(i['code'].strip().upper(), i['id'])
            by_name[i['name'].strip().upper()].append(i['id'])
        self.items_by_name = {k: v[0] for k, v in by_name.items() if len(v) == 1}

        self.patients_upper, by_pname = {}, defaultdict(list)
        for no, name in Patient.objects.values_list('patient_no', 'name'):
            self.patients_upper[no.strip().upper()] = no
            if name and name.strip():
                by_pname[name.strip().upper()].append(no)
        # A name decides only when exactly one patient carries it.
        self.patient_by_name = {k: v[0] for k, v in by_pname.items() if len(v) == 1}

        self.methods = {m.name: m for m in PaymentMethod.objects.filter(is_active=True)}
        missing = sorted(set(TENDER_METHODS.values()) - set(self.methods))
        if missing:
            raise ReconciliationError(f'Payment methods missing in CPMS: {", ".join(missing)}')
        self.branch = (Branch.objects.filter(is_default=True).first()
                       or Branch.objects.order_by('sort_order', 'id').first())
        self.warehouse = Warehouse.objects.filter(code=warehouse_code).first()
        if self.warehouse is None:
            raise ReconciliationError(f'Warehouse {warehouse_code!r} not found')
        self.warehouse = self.warehouse.resolve()
        self.unmapped_items = defaultdict(int)

    def item_id(self, line):
        iid = self.items_by_code.get(line['code'])
        if iid is None:
            iid = self.items_by_name.get(line['name'].upper())
        if iid is None:
            self.unmapped_items[(line['code'], line['name'])] += 1
        return iid

    def patient_no(self, sale):
        if sale.pat in self.patients_upper:
            return self.patients_upper[sale.pat]
        return self.patient_by_name.get(sale.name.upper())

    def lines(self, sales):
        out = []
        for s in sales:
            for ln in s.lines:
                iid = self.item_id(ln)
                price, pct = ln['price'], ln['pct'].quantize(CENT, ROUND_HALF_UP)
                if (ln['qty'] * price * (1 - pct / 100)).quantize(Decimal('1'), ROUND_HALF_UP) \
                        != ln['total'].quantize(Decimal('1'), ROUND_HALF_UP) and ln['qty']:
                    # A percentage the field cannot hold: carry the net unit price.
                    price, pct = (ln['total'] / ln['qty']).quantize(CENT, ROUND_HALF_UP), ZERO
                out.append({
                    'item_id': iid, 'item_name': '' if iid else ln['name'][:200],
                    'quantity': str(ln['qty']), 'price': str(price), 'discount_pct': str(pct),
                })
        return out

    def payments(self, sales):
        """[(method, amount)] summed over the sales; cash is what the others leave."""
        total = sum(s.amt for s in sales)
        amounts = defaultdict(Decimal)
        for s in sales:
            t = s.tenders
            for kind in ('debit', 'kk'):
                amount, bank = t[kind]
                if amount:
                    name = TENDER_METHODS.get((kind, bank))
                    if name is None:
                        raise ReconciliationError(f'{s.no}: no CPMS method for {kind} {bank!r}')
                    amounts[name] += amount
            if t['kredit']:
                amounts[TENDER_METHODS['kredit']] += t['kredit']
            if t['emoney'] or t['deposit']:
                raise ReconciliationError(f'{s.no}: e-money/deposit tender has no CPMS method')
        rest = total - sum(amounts.values())
        if rest < 0:
            raise ReconciliationError(f'{sales[0].no}: tenders exceed the total')
        # Cash is whatever the other tenders leave: iPos stores the cash
        # handed over, change included, so its own figure is not the amount.
        amounts[TENDER_METHODS['tunai']] += rest
        tenders = [(self.methods[n], a) for n, a in amounts.items() if a > 0]
        return tenders or [(self.methods[TENDER_METHODS['tunai']], total)]

    def payment_fields(self, sales):
        tenders = self.payments(sales)
        if len(tenders) == 1:
            return {'payment_method_id': tenders[0][0].id, 'payments': []}
        return {'payment_method_id': tenders[0][0].id,
                'payments': [{'payment_method_id': m.id, 'amount': str(a)} for m, a in tenders]}

    def header(self, sales):
        return {
            'discount': str(sum(s.discount for s in sales)),
            'tax': str(sum(s.tax for s in sales)),
            'additional_charges': str(sum(s.charges for s in sales)),
            'grand_total': str(sum(s.amt for s in sales)),
        }


def ipos_note(sales):
    return 'iPos ' + ', '.join(s.no for s in sales)


# ── Applying ──────────────────────────────────────────────────────────────

class ActionFailed(Exception):
    pass


def _request(actor, data=None):
    return SimpleNamespace(user=actor, data=data or {}, query_params={}, META={}, headers={})


def _ok(response, what):
    if response.status_code >= 400:
        raise ActionFailed(f'{what}: {getattr(response, "data", response.status_code)}')
    return response


def _log(actor, action, invoice_id, description, **metadata):
    AuditLog.objects.create(
        performed_by=actor, action=action, entity_type='Invoice', entity_id=str(invoice_id or ''),
        description=description, metadata={'repair': REPAIR_TAG, **metadata},
    )


def _snapshot(invoice_id):
    inv = Invoice.objects.get(pk=invoice_id)
    return {
        'grand_total': str(inv.grand_total), 'discount': str(inv.discount), 'tax': str(inv.tax),
        'additional_charges': str(inv.additional_charges),
        'payment_method_id': inv.payment_method_id, 'notes': inv.notes or '',
        'lines': [{'item_id': i.item_id, 'item_name': i.item_name, 'quantity': str(i.quantity),
                   'price': str(i.price), 'discount_pct': str(i.discount_pct)}
                  for i in inv.items.all()],
        'payments': [{'payment_method_id': p.payment_method_id, 'amount': str(p.amount)}
                     for p in inv.payments.all()],
    }


def void_invoice(actor, cpms, reason):
    from ..views.invoice_page import InvoiceDetailView
    with transaction.atomic():
        _ok(InvoiceDetailView().delete(_request(actor), cpms.id), f'void {cpms.no}')
        _log(actor, 'VOID', cpms.id, f'{cpms.no} dibatalkan: tidak sesuai iPos ({reason})',
             kind='void', reason=reason, invoice_number=cpms.no, amount=str(cpms.amt))


def edit_invoice(actor, resolver, keeper, ipos_sales, others=()):
    """Rewrite ``keeper`` to the iPos sale(s) and void the visit's other invoices.

    One transaction: if the edit is refused, the extra invoices stay, so the
    visit never loses its sale halfway.
    """
    from ..views.invoice_page import InvoiceDetailView
    with transaction.atomic():
        before = _snapshot(keeper.id)
        note = ' | '.join(p for p in (before['notes'], ipos_note(ipos_sales)) if p)[:500]
        payload = {'items': resolver.lines(ipos_sales), **resolver.header(ipos_sales),
                   **resolver.payment_fields(ipos_sales), 'notes': note}
        _ok(InvoiceDetailView().put(_request(actor, payload), keeper.id, stock_guard=False),
            f'edit {keeper.no}')
        _log(actor, 'UPDATE', keeper.id,
             f'{keeper.no} disesuaikan dengan iPos {", ".join(s.no for s in ipos_sales)}: '
             f'{before["grand_total"]} -> {payload["grand_total"]}',
             kind='edit', ipos=[s.no for s in ipos_sales], before=before,
             voided_with_it=[o.no for o in others])
        for other in others:
            void_invoice(actor, other, 'merged_into_corrected_visit')


def create_invoice_from_ipos(actor, resolver, sale):
    from ..views.invoice_page import create_invoice
    with transaction.atomic():
        patient_no = resolver.patient_no(sale)
        note = ipos_note([sale])
        if not patient_no and sale.pat and sale.pat != 'UMUM':
            note += f' ({sale.pat} {sale.name})'
        if sale.note:
            note += f' - {sale.note}'
        payload = {
            'datetime': sale.t.isoformat(), 'patient_no': patient_no,
            'warehouse_id': resolver.warehouse.id, 'items': resolver.lines([sale]),
            **resolver.header([sale]), **resolver.payment_fields([sale]), 'notes': note[:500],
        }
        response = _ok(create_invoice(_request(actor, payload), payload,
                                      branch=resolver.branch, stock_guard=False),
                       f'create {sale.no}')
        new_id = response.data['id']
        _log(actor, 'CREATE', new_id, f'Penjualan iPos {sale.no} ditambahkan ke CPMS',
             kind='create', ipos=[sale.no], invoice_number=response.data.get('invoice_number'))
        return new_id


def apply_plan(plan, actor, resolver, *, on_error=None):
    """Run every action, each in its own transaction. Returns (done, failed)."""
    done, failed = defaultdict(int), []

    def attempt(kind, label, fn, *args):
        try:
            fn(*args)
            done[kind] += 1
        except Exception as exc:    # one bad row must not stop the rest
            failed.append((kind, label, str(exc)))
            if on_error:
                on_error(kind, label, exc)

    # An edit voids its visit's extra invoices itself, in the same transaction.
    voided = {o.id for _, others, _ in plan.edits for o in others}
    for keeper, others, sales in plan.edits:
        attempt('edit', keeper.no, edit_invoice, actor, resolver, keeper, sales, others)
    for cpms, reason in plan.voids:
        if cpms.id in voided:
            continue
        voided.add(cpms.id)
        attempt('void', cpms.no, void_invoice, actor, cpms, reason)
    for sale in plan.creates:
        attempt('create', sale.no, create_invoice_from_ipos, actor, resolver, sale)
    return dict(done), failed

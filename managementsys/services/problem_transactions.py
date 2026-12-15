"""Transaksi Bermasalah: till sales handed to the server to be fixed (migration 0133).

Medya-Cashier keeps every sale in its own SQLite database and sends it to
``/api/invoices/create/``. Some sales cannot be sent as they are: an offline
sale whose patient number was mistyped, an item code the server does not know,
stock that ran out, a payment method that never synced. The till used to fix
those itself, with stale data and advisory checks. Now it can *hand them over*:

1. **Upload** (the till, ``POST /api/problem-transactions/``). Stored verbatim,
   whatever is wrong with it. A second upload of the same till number from the
   same till updates the open entry; an entry already settled is returned as
   it is, so the till can mark it handed over either way.
2. **Fix** (the webapp, ``/pos/problems/:id``). The detail endpoint diagnoses
   the sale against live server data and offers a draft with every item code
   resolved; the operator corrects it.
3. **Settle**, one of three ways:
   - *resolve* — create the invoice through ``invoice_page.create_invoice``
     (every rule an ordinary sale meets), dated at the moment of sale;
   - *link* — the sale is already on the server (a send that timed out after
     the server had saved it);
   - *reject* — it should not exist (a test, a cancelled sale), with a reason.

**Duplicates.** A sale already on the server must not be booked twice. An
invoice is a candidate duplicate when either

- it carries the same till number (``Invoice.till_invoice_number``), or
- it is dated within ``DUPLICATE_WINDOW`` (5 minutes) of the sale **and** has
  the same patient or the same grand total.

Time alone is not enough: on 2026-12-15, 648 of 757 sales since November sat
within 5 minutes of another one, because sales are keyed in bursts. Time with
the same patient or total matched 44.

A candidate with the same till number *and* within the window is the same sale:
resolve is refused and the entry must be linked to it. Any other candidate
blocks resolve until the operator confirms it is a different sale.
"""
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from ..models import (
    AppUser, AuditLog, InventoryItem, Invoice, PaymentMethod, Patient,
    ProblemTransaction, Warehouse,
)

DUPLICATE_WINDOW = timedelta(minutes=5)
UPLOAD_ROLES = ('superuser', 'manager', 'cashier')
CENT = Decimal('0.01')


class ProblemTransactionError(Exception):
    """A refusal with the HTTP status and body to return."""

    def __init__(self, body, status=400):
        super().__init__(str(body))
        self.body = body
        self.status = status


def _actor(request):
    return request.user if isinstance(request.user, AppUser) else None


def _dec(value, default=Decimal('0')):
    try:
        return Decimal(str(value)).quantize(CENT)
    except (InvalidOperation, TypeError, ValueError):
        return default


def _text(value, limit):
    return str(value or '').strip()[:limit]


# ── Upload ────────────────────────────────────────────────────────────────


def upload(request, data, *, branch):
    """Store or refresh one till sale. Returns ``(entry, created)``.

    ``data``: ``till_invoice_number``, ``till_machine``, ``app_version``,
    ``sale_datetime`` (ISO), ``patient_no``, ``grand_total``, ``cashier_id``,
    ``invoice`` (the sale: header fields, ``items``, ``payments``) and
    ``problems`` (strings). Only the number and the moment of sale are required:
    anything else may be what is wrong with it.
    """
    number = _text(data.get('till_invoice_number'), 30)
    if not number:
        raise ProblemTransactionError({'till_invoice_number': 'Wajib diisi.'})
    raw_dt = data.get('sale_datetime')
    sale_dt = parse_datetime(str(raw_dt)) if raw_dt else None
    if sale_dt is None:
        raise ProblemTransactionError({'sale_datetime': 'Tanggal transaksi tidak valid.'})
    if timezone.is_naive(sale_dt):
        sale_dt = timezone.make_aware(sale_dt)

    invoice = data.get('invoice') if isinstance(data.get('invoice'), dict) else {}
    problems = [_text(p, 1000) for p in (data.get('problems') or []) if _text(p, 1000)][:50]
    machine = _text(data.get('till_machine'), 100)

    cashier = None
    if data.get('cashier_id'):
        cashier = AppUser.objects.filter(pk=data.get('cashier_id')).first()

    fields = dict(
        app_version=_text(data.get('app_version'), 40),
        sale_datetime=sale_dt,
        patient_no=_text(data.get('patient_no'), 50),
        grand_total=_dec(data.get('grand_total', invoice.get('grand_total'))),
        payload=invoice,
        till_problems=problems,
        cashier=cashier,
    )

    with transaction.atomic():
        entry = (ProblemTransaction.objects.select_for_update()
                 .filter(till_machine=machine, till_invoice_number=number).first())
        if entry is None:
            entry = ProblemTransaction.objects.create(
                till_machine=machine, till_invoice_number=number,
                uploaded_by=_actor(request), branch=branch, **fields)
            created = True
        elif entry.status == ProblemTransaction.OPEN:
            for k, v in fields.items():
                setattr(entry, k, v)
            entry.uploaded_by = _actor(request)
            entry.upload_count += 1
            entry.save()
            created = False
        else:
            # Already settled: nothing to change, and the till may still mark
            # its copy as handed over — the sale is in the server's hands.
            return entry, False

        AuditLog.objects.create(
            performed_by=_actor(request),
            action='CREATE' if created else 'UPDATE',
            entity_type='ProblemTransaction',
            entity_id=str(entry.pk),
            description=(f'Transaksi bermasalah {number} dari kasir {machine or "?"} '
                         f'{"diterima" if created else "dikirim ulang"}, total {entry.grand_total}'),
        )
    return entry, created


# ── Duplicates ────────────────────────────────────────────────────────────


def duplicate_candidates(entry, *, patient_nos=(), grand_totals=()):
    """Invoices that may be this same sale, most certain first.

    Each: ``{id, invoice_number, datetime, patient_no, patient_name, grand_total,
    till_invoice_number, reasons, same_sale}``. ``same_sale`` = same till number
    and within the window: it *is* this sale.
    """
    patients = {p.strip().upper() for p in (entry.patient_no, *patient_nos) if p and p.strip()}
    totals = {_dec(t) for t in (entry.grand_total, *grand_totals) if t is not None}
    lo, hi = entry.sale_datetime - DUPLICATE_WINDOW, entry.sale_datetime + DUPLICATE_WINDOW

    near = Q(datetime__gte=lo, datetime__lte=hi) & (
        Q(grand_total__in=totals) | Q(patient_no__patient_no__in=_case_variants(patients)))
    qs = (Invoice.objects.filter(is_voided=False)
          .filter(Q(till_invoice_number=entry.till_invoice_number) | near)
          .select_related('patient_no'))
    if entry.invoice_id and entry.resolution == ProblemTransaction.CREATED:
        qs = qs.exclude(pk=entry.invoice_id)

    out = []
    for inv in qs.order_by('datetime')[:20]:
        in_window = lo <= inv.datetime <= hi
        reasons = []
        same_number = bool(entry.till_invoice_number) and inv.till_invoice_number == entry.till_invoice_number
        if same_number:
            reasons.append('Nomor kasir sama')
        if in_window:
            mins = abs((inv.datetime - entry.sale_datetime).total_seconds()) / 60
            when = 'pada menit yang sama' if mins < 1 else f'selisih {mins:.0f} menit'
            if inv.patient_no_id and inv.patient_no_id.upper() in patients:
                reasons.append(f'Pasien sama, {when}')
            if _dec(inv.grand_total) in totals:
                reasons.append(f'Total sama, {when}')
        if not reasons:
            continue
        out.append({
            'id': inv.id,
            'invoice_number': inv.invoice_number,
            'datetime': inv.datetime.isoformat(),
            'patient_no': inv.patient_no_id,
            'patient_name': inv.patient_no.name if inv.patient_no_id else None,
            'grand_total': str(inv.grand_total),
            'till_invoice_number': inv.till_invoice_number,
            'reasons': reasons,
            'same_sale': same_number and in_window,
        })
    out.sort(key=lambda c: (not c['same_sale'], -len(c['reasons'])))
    return out


def _case_variants(patients):
    """Patient numbers are matched exactly by the server, but the till may have
    a different case; compare upper-cased on both sides."""
    if not patients:
        return []
    return list(Patient.objects.filter(
        Q(*[Q(patient_no__iexact=p) for p in patients], _connector=Q.OR)
    ).values_list('patient_no', flat=True))


# ── Diagnosis ─────────────────────────────────────────────────────────────


def _find_patient(raw):
    """``(patient, note)``: exact match, else a unique case-insensitive one."""
    raw = (raw or '').strip()
    if not raw:
        return None, None
    p = Patient.objects.filter(patient_no=raw).first()
    if p:
        return p, None
    matches = list(Patient.objects.filter(patient_no__iexact=raw)[:2])
    if len(matches) == 1:
        return matches[0], f'No. pasien "{raw}" dibaca sebagai {matches[0].patient_no} (beda huruf besar/kecil).'
    return None, None


def _find_item(code):
    code = (code or '').strip()
    if not code:
        return None
    item = InventoryItem.objects.filter(code=code).first()
    if item:
        return item
    matches = list(InventoryItem.objects.filter(code__iexact=code)[:2])
    return matches[0] if len(matches) == 1 else None


def diagnose(entry):
    """``(draft, problems)`` — the sale as the server reads it today.

    ``draft`` is the till's sale with every reference resolved against live
    data, the starting point of the webapp editor. ``problems`` are strings,
    each blocking until fixed. Advisory: ``create_invoice`` is the judge.
    """
    from ..views.pos_items_page import free_quantities  # lazy: views import services

    inv = entry.payload or {}
    problems = []
    notes = []

    patient, note = _find_patient(entry.patient_no)
    if note:
        notes.append(note)
    if entry.patient_no and patient is None:
        problems.append(f'No. pasien "{entry.patient_no}" tidak ada di server — cari dan pilih pasiennya.')

    warehouse = None
    if inv.get('warehouse_id'):
        warehouse = Warehouse.objects.filter(pk=Warehouse.resolve_id(inv.get('warehouse_id'))).first()
        if warehouse is not None and not warehouse.is_active:
            warehouse = None

    lines = []
    for raw in inv.get('items') or []:
        code = _text(raw.get('item_code'), 50)
        item = _find_item(code)
        treatment_id = raw.get('treatment_id') or None
        line = {
            'item_id': item.id if item else None,
            'item_code': item.code if item else code,
            'item_name': item.name if item else _text(raw.get('item_name'), 200),
            'till_item_name': _text(raw.get('item_name'), 200),
            'unit': (item.unit_small or '') if item else '',
            'is_service': bool(item.is_service) if item else None,
            'quantity': str(_dec(raw.get('quantity'), Decimal('1'))),
            'price': str(_dec(raw.get('price'))),
            'discount_pct': str(_dec(raw.get('discount_pct'))),
            'treatment_id': treatment_id,
            'redeem_patient_package_id': raw.get('redeem_patient_package_id') or None,
            'available_quantity': None,
            'problem': None,
        }
        label = f'[{code}] {line["till_item_name"]}' if code else f'"{line["till_item_name"]}"'
        if item is None:
            line['problem'] = ('Kode item tidak ada di server' if code
                               else 'Baris tanpa kode item')
            problems.append(f'{label}: {line["problem"].lower()} — pilih itemnya.')
        elif not item.is_active:
            line['problem'] = 'Item sudah nonaktif'
            problems.append(f'{label}: item sudah nonaktif di server — ganti itemnya.')
        lines.append(line)

    physical = [l for l in lines if l['item_id'] and l['is_service'] is False]
    if physical and warehouse is None:
        problems.append('Faktur berisi barang fisik tetapi tidak punya gudang — pilih gudang.')
    elif physical:
        free = free_quantities(warehouse.id, list({l['item_id'] for l in physical}))
        wanted = {}
        for l in physical:
            wanted[l['item_id']] = wanted.get(l['item_id'], Decimal('0')) + Decimal(l['quantity'])
        for l in physical:
            have = free.get(l['item_id'], Decimal('0'))
            l['available_quantity'] = str(have)
            if wanted[l['item_id']] > have and not l['problem']:
                l['problem'] = f'Stok tersedia {have.normalize():f}'
                problems.append(f'[{l["item_code"]}] {l["item_name"]}: stok di {warehouse.name} '
                                f'tinggal {have.normalize():f}, dibutuhkan {wanted[l["item_id"]].normalize():f}.')

    def method_ok(mid):
        return bool(mid) and mid > 0 and PaymentMethod.objects.filter(pk=mid, is_active=True).exists()

    grand_total = _dec(inv.get('grand_total', entry.grand_total))
    payments = []
    for p in inv.get('payments') or []:
        mid = p.get('payment_method_id')
        payments.append({
            'payment_method_id': mid if method_ok(mid) else None,
            'payment_method_name': _text(p.get('payment_method_name'), 100),
            'amount': str(_dec(p.get('amount'))),
        })
    method_id = inv.get('payment_method_id')
    if len(payments) > 1:
        if any(p['payment_method_id'] is None for p in payments):
            problems.append('Salah satu metode di pembayaran terbagi tidak dikenal server — pilih ulang.')
        split_sum = sum(Decimal(p['amount']) for p in payments)
        if abs(split_sum - grand_total) > CENT:
            problems.append(f'Pembayaran terbagi berjumlah {split_sum}, total faktur {grand_total}.')
    elif not method_ok(method_id) and grand_total != 0:
        name = _text(inv.get('payment_method'), 100)
        problems.append(f'Metode pembayaran{f" {name!r}" if name else ""} tidak dikenal server — pilih ulang.')
        method_id = None

    discount, tax, charges = (_dec(inv.get(k)) for k in ('discount', 'tax', 'additional_charges'))
    if lines:
        sub = sum(Decimal(l['quantity']) * Decimal(l['price']) * (1 - Decimal(l['discount_pct']) / 100)
                  for l in lines)
        expected = (sub - discount + tax + charges).quantize(CENT)
        if abs(expected - grand_total) > Decimal('1'):
            problems.append(f'Total tersimpan {grand_total}, tetapi baris + penyesuaian berjumlah {expected}.')
    else:
        problems.append('Faktur tidak punya baris item.')

    draft = {
        'patient_no': patient.patient_no if patient else entry.patient_no,
        'patient_name': patient.name if patient else None,
        'patient_found': patient is not None,
        'warehouse_id': warehouse.id if warehouse else None,
        'payment_method_id': method_id if method_ok(method_id) else None,
        'payment_method_name': _text(inv.get('payment_method'), 100),
        'discount': str(discount),
        'tax': str(tax),
        'additional_charges': str(charges),
        'grand_total': str(grand_total),
        'promotion_code': _text(inv.get('promotion_code'), 50),
        'notes': _text(inv.get('notes'), 500),
        'cashier_id': entry.cashier_id,
        'created_offline': bool(inv.get('created_offline')),
        'items': lines,
        'payments': payments if len(payments) > 1 else [],
        'notices': notes,
    }
    return draft, problems


# ── Settling ──────────────────────────────────────────────────────────────


def _locked_open(pk):
    entry = ProblemTransaction.objects.select_for_update().filter(pk=pk).first()
    if entry is None:
        raise ProblemTransactionError({'error': 'Tidak ditemukan.'}, status=404)
    if entry.status != ProblemTransaction.OPEN:
        raise ProblemTransactionError(
            {'error': 'Transaksi ini sudah diproses.', 'status': entry.status}, status=409)
    return entry


def _settle(entry, request, *, status, resolution, invoice=None, note=''):
    entry.status = status
    entry.resolution = resolution
    entry.invoice = invoice
    entry.resolved_by = _actor(request)
    entry.resolved_at = timezone.now()
    entry.resolution_note = _text(note, 500)
    entry.save()


def resolve(request, pk, invoice_payload, *, confirm_not_duplicate=False, note=''):
    """Create the sale from the operator's corrected payload. Returns the
    create Response (201 on success). Runs in one transaction with the entry
    locked, so two people resolving the same entry cannot both book it."""
    from ..views.invoice_page import create_invoice  # lazy: views import services

    if not isinstance(invoice_payload, dict):
        raise ProblemTransactionError({'invoice': 'Data faktur wajib dikirim.'})

    with transaction.atomic():
        entry = _locked_open(pk)

        items = invoice_payload.get('items') or []
        unlinked = [i + 1 for i, l in enumerate(items)
                    if isinstance(l, dict) and not l.get('item_id') and not l.get('treatment_id')]
        if unlinked:
            raise ProblemTransactionError({'items': (
                'Baris ' + ', '.join(map(str, unlinked))
                + ' belum tertaut ke item server — pilih itemnya.')})

        candidates = duplicate_candidates(
            entry,
            patient_nos=[invoice_payload.get('patient_no') or ''],
            grand_totals=[invoice_payload.get('grand_total')],
        )
        same = [c for c in candidates if c['same_sale']]
        if same:
            raise ProblemTransactionError({
                'error': (f'Transaksi ini sudah ada di server sebagai {same[0]["invoice_number"]} '
                          '(nomor kasir sama, waktu sama). Tandai sebagai sudah ada, jangan dibuat lagi.'),
                'duplicates': candidates,
            }, status=409)
        if candidates and not confirm_not_duplicate:
            raise ProblemTransactionError({
                'error': ('Ada faktur di server yang mirip dengan transaksi ini. Periksa dulu; '
                          'kalau memang transaksi berbeda, konfirmasi lalu simpan lagi.'),
                'duplicates': candidates,
                'needs_confirmation': True,
            }, status=409)

        payload = dict(invoice_payload)
        # Fixed by the entry, not the editor: the sale happened when and where
        # the till says, rung up by its cashier. No queue visit is closed — the
        # visit, if any, ended on the day.
        payload['datetime'] = entry.sale_datetime.isoformat()
        payload['till_invoice_number'] = entry.till_invoice_number
        payload['cashier_id'] = entry.cashier_id
        payload.pop('active_patient_ids', None)

        response = create_invoice(request, payload, branch=entry.branch)
        if response.status_code != 201:
            # Nothing was written: create_invoice refuses before its first write.
            return entry, response

        invoice = Invoice.objects.get(pk=response.data['id'])
        _settle(entry, request, status=ProblemTransaction.RESOLVED,
                resolution=ProblemTransaction.CREATED, invoice=invoice, note=note)
        AuditLog.objects.create(
            performed_by=_actor(request),
            action='RESOLVE',
            entity_type='ProblemTransaction',
            entity_id=str(entry.pk),
            description=(f'Transaksi bermasalah {entry.till_invoice_number} diperbaiki → '
                         f'{invoice.invoice_number}, total {invoice.grand_total}'
                         + (' (dikonfirmasi bukan duplikat)' if candidates else '')),
            metadata={'invoice_id': invoice.id, 'duplicates_confirmed': [c['id'] for c in candidates]},
        )
    return entry, response


def link_existing(request, pk, invoice_id, note=''):
    """The sale is already on the server as ``invoice_id``."""
    with transaction.atomic():
        entry = _locked_open(pk)
        try:
            invoice_id = int(invoice_id)
        except (TypeError, ValueError):
            raise ProblemTransactionError({'invoice_id': 'Pilih fakturnya.'})
        invoice = Invoice.objects.filter(pk=invoice_id, is_voided=False).first()
        if invoice is None:
            raise ProblemTransactionError({'invoice_id': 'Faktur tidak ditemukan (atau sudah dibatalkan).'})
        _settle(entry, request, status=ProblemTransaction.RESOLVED,
                resolution=ProblemTransaction.EXISTING, invoice=invoice, note=note)
        if not invoice.till_invoice_number:
            # Recognised from now on, if the till sends it yet again.
            invoice.till_invoice_number = entry.till_invoice_number
            invoice.save(update_fields=['till_invoice_number'])
        AuditLog.objects.create(
            performed_by=_actor(request),
            action='RESOLVE',
            entity_type='ProblemTransaction',
            entity_id=str(entry.pk),
            description=(f'Transaksi bermasalah {entry.till_invoice_number} ditandai sudah ada '
                         f'di server sebagai {invoice.invoice_number}'),
            metadata={'invoice_id': invoice.id},
        )
    return entry


def reject(request, pk, reason):
    reason = _text(reason, 500)
    if not reason:
        raise ProblemTransactionError({'reason': 'Tulis alasan penolakan.'})
    with transaction.atomic():
        entry = _locked_open(pk)
        _settle(entry, request, status=ProblemTransaction.REJECTED,
                resolution=ProblemTransaction.REJECTED, note=reason)
        AuditLog.objects.create(
            performed_by=_actor(request),
            action='REJECT',
            entity_type='ProblemTransaction',
            entity_id=str(entry.pk),
            description=f'Transaksi bermasalah {entry.till_invoice_number} ditolak: {reason}',
        )
    return entry

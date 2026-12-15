"""Fire-and-forget event push to the Vercel dashboard (cpms-dashboard-api).

The dashboard and the Medya mobile app read only what arrives here, so three
rules hold:

* **Invoices are pushed after commit, from the committed rows.** Every creation
  path does ``Invoice.objects.create()`` and only then ``bulk_create``s the
  lines and split tenders, so a payload built inside ``post_save`` always had
  an empty item list. See ``schedule_invoice_push``.
* **An invoice number is an upsert key.** An edit re-sends the same number and
  the dashboard keeps the newest copy; a void sends ``invoice_voided`` and the
  dashboard drops the sale.
* **A push never fails a request.** It runs on a daemon thread and only logs.
"""
import json
import logging
import os
import threading
import urllib.request
from datetime import datetime, timedelta, timezone as dt_timezone

from django.conf import settings
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

# The dashboard purges events older than this, so anything older would be
# deleted the moment it landed. Keep in step with RETENTION_DAYS in
# cpms-dashboard-api/api/ingest.js.
DASHBOARD_RETENTION_DAYS = 40


def ingest_url() -> str:
    explicit = os.environ.get('VERCEL_INGEST_URL', '').strip()
    if explicit:
        return explicit
    base = (getattr(settings, 'CPMS_VERCEL_URL', '') or '').rstrip('/')
    return f'{base}/api/ingest' if base else ''


def ingest_secret() -> str:
    # CPMS_INGEST_SECRET is the documented key (also used by tickets and the
    # reservation poller). VERCEL_INGEST_SECRET is the name this module used to
    # read, kept so an older .env keeps working.
    return (
        getattr(settings, 'CPMS_INGEST_SECRET', '')
        or os.environ.get('VERCEL_INGEST_SECRET', '')
    )


def sync_url() -> str:
    """The day re-send endpoint, next to /api/ingest."""
    url = ingest_url()
    return url.rsplit('/', 1)[0] + '/sync' if url else ''


def _post_json(url: str, payload: dict, timeout: float):
    """POST JSON with the ingest secret. Returns (ok, body_text)."""
    secret = ingest_secret()
    if not secret:
        return False, 'CPMS_INGEST_SECRET is not set'
    if not url:
        return False, 'CPMS_VERCEL_URL is not set'

    req = urllib.request.Request(
        url,
        data=json.dumps(payload, default=str).encode('utf-8'),
        headers={'Content-Type': 'application/json', 'x-cpms-secret': secret},
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode('utf-8', errors='replace')
            if resp.status != 200:
                return False, f'HTTP {resp.status}: {body[:200]}'
            return True, body
    except Exception as exc:  # urllib raises HTTPError for 4xx/5xx too
        return False, str(exc)


def send(payload: dict, timeout: float = 8):
    """POST one event synchronously. Returns (ok, detail)."""
    ok, body = _post_json(ingest_url(), payload, timeout)
    return ok, body[:200]


def send_day(day: str, events: list[dict], timeout: float = 65):
    """POST a chunk of one day's events to /api/sync.

    Returns (ok, parsed response or error text). An empty ``events`` list
    only reads back what the dashboard holds for that day. The timeout sits
    just above /api/sync's 60 s ``maxDuration`` (cpms-dashboard-api/vercel.json),
    so a slow chunk is answered by Vercel rather than abandoned here.
    """
    ok, body = _post_json(sync_url(), {'day': day, 'events': events}, timeout)
    if not ok:
        return False, body[:300]
    try:
        return True, json.loads(body)
    except ValueError:
        return False, f'Unreadable response: {body[:200]}'


def _post(payload: dict):
    ok, detail = send(payload)
    if not ok:
        logger.warning('[vercel_push] %s push failed: %s', payload.get('event_type'), detail)


def push(event_type: str, patient_name: str | None, patient_no: str | None,
         payload: dict, *, timestamp: datetime | None = None):
    if not ingest_secret():
        logger.debug('[vercel_push] CPMS_INGEST_SECRET not set — skipping push.')
        return
    when = timestamp or datetime.now(dt_timezone.utc)
    data = {
        'event_type':   event_type,
        'timestamp':    when.isoformat(),
        'patient_name': patient_name,
        'patient_no':   patient_no,
        'payload':      payload,
    }
    threading.Thread(target=_post, args=(data,), daemon=True).start()


def wire_event(event: dict) -> dict:
    """An event built below, in the shape /api/ingest and /api/sync take."""
    return {
        'event_type':   event['event_type'],
        'timestamp':    (event['timestamp'] or datetime.now(dt_timezone.utc)).isoformat(),
        'patient_name': event['patient_name'],
        'patient_no':   event['patient_no'],
        'payload':      event['payload'],
    }


def push_event(event: dict | None):
    if event is not None:
        push(event['event_type'], event['patient_name'], event['patient_no'],
             event['payload'], timestamp=event['timestamp'])


# ── Visits ───────────────────────────────────────────────────────────────────
#
# Every event carries payload.source_key, the dashboard's upsert key, so the
# same record pushed live and again by a re-sync is counted once.

def checkin_event(active_patient) -> dict:
    if active_patient.patient_no_id and active_patient.patient_no:
        patient_name = active_patient.patient_no.name
        patient_no = active_patient.patient_no.patient_no
    else:
        patient_name = active_patient.guest_name or 'Guest'
        patient_no = None
    return {
        'event_type':   'checkin',
        'patient_name': patient_name,
        'patient_no':   patient_no,
        'timestamp':    active_patient.visit_time,
        'payload':      {'source_key': f'ap:{active_patient.pk}',
                         'active_patient_id': active_patient.pk},
    }


def treatment_event(session) -> dict:
    if session.patient_no_id and session.patient_no:
        patient_name = session.patient_no.name
        patient_no = session.patient_no.patient_no
    elif session.active_patient_id and session.active_patient:
        ap = session.active_patient
        patient_name = (
            ap.patient_no.name if ap.patient_no_id and ap.patient_no
            else ap.guest_name or 'Guest'
        )
        patient_no = ap.patient_no.patient_no if ap.patient_no_id and ap.patient_no else None
    else:
        patient_name = 'Guest'
        patient_no = None
    return {
        'event_type':   'in_treatment',
        'patient_name': patient_name,
        'patient_no':   patient_no,
        'timestamp':    session.session_time,
        # The visit this session belongs to: the dashboard drops it from the
        # live count when that visit's visit_closed arrives.
        'payload':      {'source_key': f'ts:{session.pk}',
                         'active_patient_id': session.active_patient_id},
    }


def _closure_person(closure):
    if closure.patient_id and closure.patient:
        return closure.patient.name, closure.patient.patient_no
    return closure.guest_name or 'Guest', None


def closure_event(closure) -> dict:
    """``visit_closed`` for a VisitClosure: the visit left the clinic.

    Keyed on the visit, so a re-sync replaces rather than repeats it. The
    dashboard takes the visit out of "currently in treatment" on this, whatever
    the reason — paid, paid on another patient's bill, or dismissed.
    """
    name, number = _closure_person(closure)
    return {
        'event_type':   'visit_closed',
        'patient_name': name,
        'patient_no':   number,
        'timestamp':    closure.closed_at,
        'payload': {
            'source_key':        f'close:ap:{closure.active_patient_id}',
            'active_patient_id': closure.active_patient_id,
            'reason':            closure.reason,
            'invoice_number':    closure.invoice_number or None,
        },
    }


def closure_checkin_event(closure) -> dict | None:
    """The check-in of a closed visit, rebuilt from its VisitClosure — the
    ActivePatient row it was pushed from is gone. Same key as the live push."""
    if closure.visit_time is None:
        return None
    name, number = _closure_person(closure)
    return {
        'event_type':   'checkin',
        'patient_name': name,
        'patient_no':   number,
        'timestamp':    closure.visit_time,
        'payload':      {'source_key': f'ap:{closure.active_patient_id}',
                         'active_patient_id': closure.active_patient_id},
    }


# ── Invoices ─────────────────────────────────────────────────────────────────

def _is_imported(invoice_number: str | None) -> bool:
    from .accounting_checks import IMPORTED_INVOICE_PREFIX
    return (invoice_number or '').startswith(IMPORTED_INVOICE_PREFIX)


def build_invoice_event(invoice) -> dict | None:
    """The ``invoice_completed`` event for a committed invoice, or None to skip.

    Skipped: voided invoices, iPos imports (history from another system, not
    clinic activity today), and anything older than the dashboard keeps.
    """
    if invoice.is_voided or _is_imported(invoice.invoice_number):
        return None
    when = invoice.datetime or timezone.now()
    if when < timezone.now() - timedelta(days=DASHBOARD_RETENTION_DAYS):
        return None

    if invoice.patient_no_id and invoice.patient_no:
        patient_name = invoice.patient_no.name
        patient_no = invoice.patient_no.patient_no
    else:
        patient_name = patient_no = None

    def tender_name(method, account):
        if method is not None:
            return method.name
        if account is not None:
            return account.name
        return None

    primary_name = tender_name(invoice.payment_method, invoice.payment_account)

    patient_nos = [patient_no] if patient_no else []
    for link in invoice.shared_patient_links.all():
        if link.patient_id not in patient_nos:
            patient_nos.append(link.patient_id)

    # Split tenders are stored only for a genuine split; a single-method
    # invoice has no rows and settles its whole total on the invoice's method.
    payments = [
        {'name': tender_name(p.payment_method, p.payment_account) or 'Unknown',
         'amount': str(p.amount)}
        for p in invoice.payments.all()
    ] or [{'name': primary_name or 'Unknown', 'amount': str(invoice.grand_total)}]

    items = []
    for line in invoice.items.all():
        item = line.item if line.item_id else None
        category = (
            item.item_category.name
            if item is not None and item.item_category_id and item.item_category
            else 'Uncategorised'
        )
        items.append({
            'name':     item.name if item is not None else (line.item_name or 'Unknown'),
            'category': category,
            'qty':      str(line.quantity),
            'price':    str(line.price),
        })

    return {
        'event_type':   'invoice_completed',
        'patient_name': patient_name,
        'patient_no':   patient_no,
        'timestamp':    when,
        'payload': {
            'source_key':          f'inv:{invoice.invoice_number}',
            'invoice_number':      invoice.invoice_number,
            'grand_total':         str(invoice.grand_total),
            'payment_method_name': primary_name,
            # Every patient the bill covers, payer first: a shared bill settles
            # several visits, and each of them is no longer in treatment.
            'patient_nos':         patient_nos,
            'payments':            payments,
            'items':               items,
        },
    }


def push_invoice(invoice_pk: int):
    from .models import Invoice
    invoice = (
        Invoice.objects
        .select_related('patient_no', 'payment_method', 'payment_account')
        .prefetch_related(
            'items__item__item_category',
            'payments__payment_method', 'payments__payment_account',
            'shared_patient_links',
        )
        .filter(pk=invoice_pk)
        .first()
    )
    if invoice is None:
        return
    push_event(build_invoice_event(invoice))


def schedule_invoice_push(invoice_pk: int):
    """Push an invoice once the surrounding transaction commits.

    Callers must create the invoice's lines inside the same atomic block —
    outside one, on_commit runs immediately and the lines are not there yet.
    """
    if not ingest_secret():
        return
    transaction.on_commit(lambda: _safe(push_invoice, invoice_pk))


def void_event(invoice_number: str, patient_no: str | None = None,
               voided_at: datetime | None = None) -> dict | None:
    if _is_imported(invoice_number):
        return None
    return {
        'event_type':   'invoice_voided',
        'patient_name': None,
        'patient_no':   patient_no,
        'timestamp':    voided_at,
        'payload':      {'source_key': f'void:{invoice_number}', 'invoice_number': invoice_number},
    }


def schedule_invoice_void_push(invoice_number: str, patient_no: str | None = None):
    if not ingest_secret():
        return
    event = void_event(invoice_number, patient_no)
    if event is not None:
        transaction.on_commit(lambda: push_event(event))


def _safe(fn, *args):
    try:
        fn(*args)
    except Exception:
        logger.exception('[vercel_push] could not build event')

"""Re-send one clinic day to the Vercel dashboard, on demand.

Live pushes (``vercel_push``) are fire-and-forget: a push that fails, or one
made while ``CPMS_INGEST_SECRET`` was missing, is simply lost. This rebuilds a
day from the database and sends it again, in chunks, to ``/api/sync``.

**Re-sending never double-counts.** Every event carries ``payload.source_key``
and the dashboard replaces an event with the same key (``cpms-dashboard-api/
lib/events.js``), so a day can be synced any number of times.

**What can be rebuilt, and what cannot:**

* invoices and voids — always. Sales are counted from these.
* treatment starts — always; ``TreatmentSession`` rows are kept.
* check-ins — open visits from ``ActivePatient``, closed ones from their
  ``VisitClosure`` (migration 0132). A visit closed before 0132 left no
  closure, so its check-in survives only as the event pushed live.
* visit closures — always since 0132. They take a patient out of the
  dashboard's "currently in treatment"; without them a dismissed visit stayed
  live all day.

Days are cut in Asia/Jakarta, like the dashboard.
"""
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db.models import Q
from django.utils import timezone

from .. import vercel_push
from ..models import ActivePatient, Invoice, TreatmentSession, VisitClosure

JAKARTA = ZoneInfo('Asia/Jakarta')

# /api/sync takes at most 50 events and runs under a 10 s function limit.
CHUNK_SIZE = 25


class SyncDayError(ValueError):
    pass


def jakarta_today() -> date:
    return timezone.now().astimezone(JAKARTA).date()


def oldest_syncable_day() -> date:
    # The dashboard purges anything older than its retention, so an older day
    # would be deleted as it landed.
    return jakarta_today() - timedelta(days=vercel_push.DASHBOARD_RETENTION_DAYS - 1)


def parse_day(raw) -> date:
    if raw in (None, ''):
        return jakarta_today()
    try:
        day = date.fromisoformat(str(raw))
    except ValueError:
        raise SyncDayError('date must be YYYY-MM-DD')
    if day > jakarta_today():
        raise SyncDayError('Tanggal tidak boleh di masa depan.')
    if day < oldest_syncable_day():
        raise SyncDayError(
            f'Dasbor hanya menyimpan {vercel_push.DASHBOARD_RETENTION_DAYS} hari terakhir; '
            f'tanggal paling awal adalah {oldest_syncable_day().isoformat()}.'
        )
    return day


def _bounds(day: date):
    start = datetime.combine(day, time.min, tzinfo=JAKARTA)
    return start, start + timedelta(days=1)


def collect(day: date) -> dict:
    """Every event the server can rebuild for ``day``, grouped by kind."""
    start, end = _bounds(day)

    checkins = [
        vercel_push.checkin_event(ap)
        for ap in ActivePatient.objects
        .filter(visit_time__gte=start, visit_time__lt=end)
        .select_related('patient_no')
        .order_by('visit_time', 'pk')
    ]

    closed_checkins = [
        e for e in (
            vercel_push.closure_checkin_event(c)
            for c in VisitClosure.objects
            .filter(visit_time__gte=start, visit_time__lt=end)
            .select_related('patient')
            .order_by('visit_time', 'pk')
        ) if e
    ]

    closures = [
        vercel_push.closure_event(c)
        for c in VisitClosure.objects
        .filter(closed_at__gte=start, closed_at__lt=end)
        .select_related('patient')
        .order_by('closed_at', 'pk')
    ]

    treatments = [
        vercel_push.treatment_event(s)
        for s in TreatmentSession.objects
        .filter(session_time__gte=start, session_time__lt=end)
        .select_related('patient_no', 'active_patient__patient_no')
        .order_by('session_time', 'pk')
    ]

    invoices = list(
        Invoice.objects
        .filter(datetime__gte=start, datetime__lt=end)
        .select_related('patient_no', 'payment_method', 'payment_account')
        .prefetch_related(
            'items__item__item_category',
            'payments__payment_method', 'payments__payment_account',
            'shared_patient_links',
        )
        .order_by('datetime', 'pk')
    )
    sales = [e for e in (vercel_push.build_invoice_event(inv) for inv in invoices) if e]

    # A void dated today, and the void of any sale dated today whenever it
    # happened: without the second, re-sending a day could not take back a sale
    # the dashboard still shows from a live push.
    voided = (
        Invoice.objects
        .filter(is_voided=True)
        .filter(Q(voided_at__gte=start, voided_at__lt=end) | Q(datetime__gte=start, datetime__lt=end))
        .select_related('patient_no')
        .order_by('pk')
    )
    voids = [
        e for e in (
            vercel_push.void_event(
                inv.invoice_number,
                inv.patient_no.patient_no if inv.patient_no_id and inv.patient_no else None,
                inv.voided_at or inv.datetime,
            )
            for inv in voided
        ) if e
    ]

    revenue = sum((Decimal(e['payload']['grand_total']) for e in sales), Decimal('0'))
    return {
        'day': day,
        'checkins': checkins + closed_checkins,
        'closures': closures,
        'treatments': treatments,
        'sales': sales,
        'voids': voids,
        'clinic': {
            'open_visits': len(checkins),
            'closed_visits': len(closed_checkins),
            'visit_closures': len(closures),
            'treatment_starts': len(treatments),
            'invoices': len(sales),
            'revenue': f'{revenue:.2f}',
            'voids': len(voids),
            'skipped_invoices': len(invoices) - len(sales),
        },
    }


def config_status() -> dict:
    return {
        'url': vercel_push.sync_url(),
        'secret_set': bool(vercel_push.ingest_secret()),
    }


def dashboard_summary(day: date) -> tuple[dict | None, str | None]:
    """What the dashboard holds for ``day`` right now: (summary, error)."""
    ok, result = vercel_push.send_day(day.isoformat(), [])
    if not ok:
        return None, result
    return result.get('summary'), None


def preview(day: date) -> dict:
    data = collect(day)
    summary, error = dashboard_summary(day) if config_status()['secret_set'] else (None, None)
    return {
        'date': day.isoformat(),
        'oldest_date': oldest_syncable_day().isoformat(),
        'config': config_status(),
        'clinic': data['clinic'],
        'dashboard': summary,
        'dashboard_error': error,
    }


def _describe(event: dict) -> str:
    key = event['payload'].get('source_key', '')
    return f"{event['event_type']} {key}".strip()


def run(day: date, chunk_size: int = CHUNK_SIZE) -> dict:
    """Send every rebuildable event of ``day``. Never raises for a network fault."""
    config = config_status()
    data = collect(day)
    # Closures after the treatment starts they close, as they happened.
    events = data['checkins'] + data['treatments'] + data['closures'] + data['sales'] + data['voids']
    wire = [vercel_push.wire_event(e) for e in events]

    report = {
        'date': day.isoformat(),
        'config': config,
        'clinic': data['clinic'],
        'sent': len(wire),
        'written': 0,
        'failed': [],
        'errors': [],
        'dashboard': None,
    }
    if not config['secret_set']:
        report['errors'].append('CPMS_INGEST_SECRET belum diatur di server ini.')
        return report

    chunks = [wire[i:i + chunk_size] for i in range(0, len(wire), chunk_size)] or [[]]
    offset = 0
    for chunk in chunks:
        ok, result = vercel_push.send_day(day.isoformat(), chunk)
        if not ok:
            report['errors'].append(f'Event {offset + 1}–{offset + len(chunk)}: {result}')
        else:
            report['written'] += int(result.get('written', 0))
            for f in result.get('failed', []):
                index = offset + int(f.get('index', 0))
                report['failed'].append({
                    'event': _describe(events[index]) if index < len(events) else '?',
                    'error': f.get('error', ''),
                })
            report['dashboard'] = result.get('summary')
        offset += len(chunk)
    return report

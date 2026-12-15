"""How a queue visit ends, recorded and told to the dashboard.

A visit closes by deleting its ``ActivePatient`` row — paid at the till,
dismissed from the appointments page, or settled on another patient's bill.
Before this module nothing recorded the close, so the Vercel dashboard (which
only ever saw ``checkin`` and ``in_treatment``) kept a dismissed patient "in
treatment" all day: its live count only dropped a patient whose own number
appeared on an invoice.

Two rules:

* **Every delete is recorded**, whichever path made it. The ``post_delete``
  signal calls :func:`record_closure`; callers that know *why* the visit closed
  say so first with :func:`close_visit` (or :func:`mark_closing`). A delete
  nobody annotated is still recorded, as ``closed``.
* **Recording never fails the close.** It runs in a savepoint and only logs.
"""
import logging

from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

_ATTR = '_visit_closure'


def mark_closing(active_patient, reason, *, invoice=None, actor=None):
    """Say why ``active_patient`` is about to be deleted."""
    setattr(active_patient, _ATTR, (reason, invoice, actor))


def close_visit(active_patient, reason, *, invoice=None, actor=None):
    """Delete a visit, recording why. The one way a view should end a visit."""
    mark_closing(active_patient, reason, invoice=invoice, actor=actor)
    active_patient.delete()


def record_closure(active_patient):
    """Write the VisitClosure for a just-deleted ActivePatient and schedule the
    dashboard push. Called from the post_delete signal."""
    from ..models import AppUser, VisitClosure
    from .. import vercel_push

    reason, invoice, actor = getattr(active_patient, _ATTR, (VisitClosure.CLOSED, None, None))
    if active_patient.pk is None:
        return None
    try:
        with transaction.atomic():
            closure, _ = VisitClosure.objects.update_or_create(
                active_patient_id=active_patient.pk,
                defaults={
                    'patient_id': active_patient.patient_no_id,
                    'guest_name': (active_patient.guest_name or '')[:100],
                    'branch_id': active_patient.branch_id,
                    'visit_time': active_patient.visit_time,
                    'closed_at': timezone.now(),
                    'reason': reason,
                    'invoice': invoice,
                    'invoice_number': invoice.invoice_number if invoice is not None else '',
                    'closed_by': actor if isinstance(actor, AppUser) else None,
                },
            )
    except Exception:
        logger.exception('[visit_closure] could not record close of visit %s', active_patient.pk)
        return None

    event = vercel_push.closure_event(closure)
    if vercel_push.ingest_secret():
        transaction.on_commit(lambda: vercel_push.push_event(event))
    return closure


# ── One bill, several visits ─────────────────────────────────────────────────

def parse_visit_ids(raw):
    """``active_patient_ids`` from a request, de-duplicated, order kept."""
    ids = []
    for value in raw or []:
        try:
            pk = int(value)
        except (TypeError, ValueError):
            continue
        if pk > 0 and pk not in ids:
            ids.append(pk)
    return ids


def lock_visits(ids):
    """Lock the visits a bill will settle. Returns ``(visits, missing_ids)``.

    Locked so a visit cannot be dismissed (or settled by another till) between
    this check and the close: two tills billing the same visit serialise here,
    and the second finds it gone.
    """
    from ..models import ActivePatient
    if not ids:
        return [], []
    found = {
        v.pk: v for v in
        ActivePatient.objects.select_for_update(of=('self',))
        .select_related('patient_no').filter(pk__in=ids)
    }
    return [found[i] for i in ids if i in found], [i for i in ids if i not in found]


def settle_visits(invoice, visits, *, actor=None):
    """Close every visit ``invoice`` paid for, and link their patients to it.

    The payer (``invoice.patient_no``) keeps the invoice; every other patient
    on the bill gets an ``InvoicePatient`` row so the same invoice shows in
    their history. A visit is closed ``paid`` when it is the payer's own (or the
    only one), otherwise ``shared_bill`` — never ``cancelled``, which is what
    the cashier used to have to do by hand.
    """
    from ..models import AuditLog, InvoicePatient, VisitClosure
    from ..views.patient_page import _release_beauticians  # local: services ↔ views

    payer_id = invoice.patient_no_id
    for visit in visits:
        if visit.patient_no_id and visit.patient_no_id != payer_id:
            InvoicePatient.objects.get_or_create(
                invoice=invoice, patient_id=visit.patient_no_id,
                defaults={'active_patient_id': visit.pk},
            )

    for visit in visits:
        own = visit.patient_no_id is not None and visit.patient_no_id == payer_id
        reason = VisitClosure.PAID if own or len(visits) == 1 else VisitClosure.SHARED_BILL
        label = visit.patient_no.name if visit.patient_no_id else (visit.guest_name or f'Guest #{visit.pk}')
        if visit.status == 4:
            _release_beauticians(visit)
        AuditLog.objects.create(
            performed_by=actor if getattr(actor, 'pk', None) else None,
            action='DELETE',
            entity_type='ActivePatient',
            entity_id=str(visit.pk),
            description=(
                f'Visit closed for {label} — paid on {invoice.invoice_number}'
                + ('' if reason == VisitClosure.PAID else ' (shared bill)')
            ),
        )
        close_visit(visit, reason, invoice=invoice, actor=actor)

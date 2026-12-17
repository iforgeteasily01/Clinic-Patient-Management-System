"""Selisih opname — where each stock-opname difference will be journalled.

Completing an opname already moved the stock (``stock_reconciliation
.create_cases``) and booked each difference to Koreksi 5000900. Until the
journal run posts it, a manager can switch it, per case or several at once:

* ``cogs``        → HPP 5100000 (a shortage raises cost of sales, a surplus lowers it)
* ``correction``  → Koreksi 5000900

Switching never moves stock (``set_treatment``). An ``open`` case filed before
migration 0134 is applied by the same call (``resolve``), which does move it.
superuser/manager only — it decides a GL account.
"""
from decimal import Decimal

from django.db.models import Q
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import AppUser, AuditLog, ChartOfAccounts, StockReconciliation
from ..services.stock_reconciliation import (
    ReconciliationError, can_change_treatment, latest_purchase_unit_cost, set_treatment,
)

MANAGER_ROLES = ('superuser', 'manager')
CENT = Decimal('0.01')


def _actor(request):
    return request.user if isinstance(request.user, AppUser) else None


def _forbidden(request):
    if getattr(request.user, 'role', None) not in MANAGER_ROLES:
        return Response({'error': 'Hanya superuser atau manajer.'}, status=403)
    return None


def _estimate(case):
    """What resolving an open case would be worth, for the operator to weigh.

    Shortage: a dry FIFO walk over today's batches. Surplus: latest purchase
    cost. Only an estimate — the real figure is captured at resolution.
    """
    from .inventory_page import _fifo_deduct, FifoSimulation  # lazy: cycle-safe
    if case.difference < 0:
        _short, cost = _fifo_deduct(case.item_id, case.warehouse_id, case.quantity,
                                    commit=False, sim=FifoSimulation())
        return Decimal(cost).quantize(CENT)
    return (latest_purchase_unit_cost(case.item_id) * case.quantity).quantize(CENT)


def _serialize(case, *, with_estimate=False):
    item, session, row = case.item, case.session, case.opname_item
    out = {
        'id': case.id,
        'status': case.status,
        'direction': 'shortage' if case.difference < 0 else 'surplus',
        'item': {'id': item.id, 'code': item.code, 'name': item.name, 'unit': item.unit_small},
        'warehouse': {'id': case.warehouse_id, 'name': case.warehouse.name},
        'session': {'id': session.id, 'date': str(session.date),
                    'conducted_by': session.conducted_by},
        'system_qty': str(case.system_qty),
        'physical_qty': str(case.physical_qty),
        'difference': str(case.difference),
        'opname_notes': row.notes if row else '',
        'treatment': case.treatment,
        'treatment_label': case.get_treatment_display() if case.treatment else '',
        'account_number': case.account_number,
        'value': str(case.value),
        'unit_cost': str(case.unit_cost),
        'adjustment_date': str(case.adjustment_date) if case.adjustment_date else None,
        'posting_status': case.posting_status,
        'can_change': case.status == 'open' or can_change_treatment(case),
        'resolution_notes': case.resolution_notes,
        'resolved_by': case.resolved_by.display_name if case.resolved_by else None,
        'resolved_at': case.resolved_at.isoformat() if case.resolved_at else None,
        'created_at': case.created_at.isoformat(),
    }
    if with_estimate:
        out['estimated_value'] = str(_estimate(case))
    return out


def _treatment_catalog():
    numbers = set(StockReconciliation.TREATMENT_ACCOUNTS.values())
    names = dict(ChartOfAccounts.objects.filter(account_number__in=numbers)
                 .values_list('account_number', 'name'))
    return [
        {'code': code, 'label': label,
         'account_number': StockReconciliation.TREATMENT_ACCOUNTS[code],
         'account_name': names.get(StockReconciliation.TREATMENT_ACCOUNTS[code])}
        for code, label in StockReconciliation.TREATMENT_CHOICES
    ]


class StockReconciliationListView(APIView):
    """``status`` pending (default: not journalled yet, legacy open included) |
    open | resolved | superseded | all; ``warehouse_id``, ``session_id``, ``q``."""

    def get(self, request):
        if (denied := _forbidden(request)):
            return denied
        p = request.query_params
        qs = (StockReconciliation.objects
              .select_related('item', 'warehouse', 'session', 'opname_item', 'resolved_by'))
        status_ = p.get('status', 'pending')
        if status_ == 'pending':
            qs = qs.filter(Q(status='open') | Q(status='resolved', posting_status='unposted'))
        elif status_ in ('open', 'resolved', 'superseded'):
            qs = qs.filter(status=status_)
        if p.get('warehouse_id'):
            qs = qs.filter(warehouse_id=p['warehouse_id'])
        if p.get('session_id'):
            qs = qs.filter(session_id=p['session_id'])
        if (q := (p.get('q') or '').strip()):
            qs = qs.filter(Q(item__code__icontains=q) | Q(item__name__icontains=q))
        if status_ in ('open', 'pending'):
            qs = qs.order_by('session__date', 'item__code', 'id')
        cases = list(qs[:1000])
        open_count = StockReconciliation.objects.filter(
            status=StockReconciliation.STATUS_OPEN).count()
        pending_count = StockReconciliation.objects.filter(
            Q(status='open') | Q(status='resolved', posting_status='unposted')).count()
        return Response({
            'results': [_serialize(c, with_estimate=c.status == 'open') for c in cases],
            'open_count': open_count,
            'pending_count': pending_count,
            'truncated': len(cases) == 1000,
            'treatments': _treatment_catalog(),
        })


class StockReconciliationResolveView(APIView):
    """Body ``{ids: [..], treatment: 'cogs'|'correction', notes?}`` — set the account.

    Each case is handled in its own transaction, so one already journalled (or a
    legacy open case whose stock was used since the count) is reported and the
    rest go through. 200 when at least one changed, 400 when none did.
    """

    def post(self, request):
        if (denied := _forbidden(request)):
            return denied
        ids = request.data.get('ids') or []
        treatment = request.data.get('treatment')
        notes = request.data.get('notes') or ''
        if not isinstance(ids, list) or not ids:
            return Response({'error': 'Pilih minimal satu selisih.'}, status=400)
        if treatment not in StockReconciliation.TREATMENT_ACCOUNTS:
            return Response({'error': 'Pilih perlakuan: Masuk HPP atau Jurnal koreksi.'},
                            status=400)

        actor = _actor(request)
        resolved, errors = [], []
        cases = {c.pk: c for c in StockReconciliation.objects.filter(pk__in=ids)}
        for raw in ids:
            case = cases.get(int(raw)) if str(raw).isdigit() else None
            if case is None:
                errors.append({'id': raw, 'error': 'Tidak ditemukan.'})
                continue
            try:
                done = set_treatment(case, treatment, actor, notes=notes)
            except ReconciliationError as exc:
                errors.append({'id': case.pk, 'error': str(exc)})
                continue
            resolved.append(done)
            AuditLog.objects.create(
                performed_by=actor, action='UPDATE',
                entity_type='StockReconciliation', entity_id=str(done.pk),
                description=(
                    f'Selisih opname #{done.pk} [{done.item.code}] {done.item.name}: '
                    f'selisih {done.difference.normalize():f} {done.item.unit_small} dijurnal ke '
                    f'{done.get_treatment_display()} (akun {done.account_number}), '
                    f'nilai Rp {done.value:,.0f}.'
                ),
            )

        fresh = (StockReconciliation.objects
                 .select_related('item', 'warehouse', 'session', 'opname_item', 'resolved_by')
                 .filter(pk__in=[c.pk for c in resolved]))
        body = {'resolved': [_serialize(c) for c in fresh], 'errors': errors}
        return Response(body, status=200 if resolved else 400)

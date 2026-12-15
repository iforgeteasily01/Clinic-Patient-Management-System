"""Transaksi Bermasalah — till sales handed over to be fixed here.

All rules live in ``services/problem_transactions.py``; these views gate by
role, scope by branch and shape the JSON.

| Method | Path | Purpose |
|---|---|---|
| GET  | ``/api/problem-transactions/`` | List (``status`` open/resolved/rejected/all, ``q``, ``page``) + counts |
| POST | ``/api/problem-transactions/`` | Upload from the till (idempotent per till + number) |
| GET  | ``/api/problem-transactions/status/`` | Till read-back: ``machine`` + ``numbers`` (comma-separated) |
| GET  | ``/api/problem-transactions/<pk>/`` | Entry + live diagnosis + draft + duplicate candidates |
| POST | ``/api/problem-transactions/<pk>/resolve/`` | ``{invoice, confirm_not_duplicate, note}`` → invoice |
| POST | ``/api/problem-transactions/<pk>/link/`` | ``{invoice_id, note}`` — already on the server |
| POST | ``/api/problem-transactions/<pk>/reject/`` | ``{reason}`` |
"""
from django.db.models import Count, Q
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import Patient, ProblemTransaction
from ..services import problem_transactions as svc
from ..services.branches import filter_by_branch, write_branch

ACCESS_ROLES = svc.UPLOAD_ROLES
PAGE_SIZE = 100


def _denied(request):
    if getattr(request.user, 'role', None) not in ACCESS_ROLES:
        return Response({'error': 'Hanya kasir, manager atau admin.'}, status=403)
    return None


def _name(user):
    return user.display_name if user else None


def serialize(entry, *, patient_names=None):
    inv = entry.payload or {}
    if patient_names is None:
        p = Patient.objects.filter(patient_no=entry.patient_no).first() if entry.patient_no else None
        patient_name = p.name if p else None
    else:
        patient_name = patient_names.get(entry.patient_no)
    return {
        'id': entry.id,
        'till_invoice_number': entry.till_invoice_number,
        'till_machine': entry.till_machine,
        'app_version': entry.app_version,
        'sale_datetime': entry.sale_datetime.isoformat(),
        'patient_no': entry.patient_no,
        'patient_name': patient_name,
        'grand_total': str(entry.grand_total),
        'line_count': len(inv.get('items') or []),
        'created_offline': bool(inv.get('created_offline')),
        'till_problems': entry.till_problems or [],
        'cashier_id': entry.cashier_id,
        'cashier_name': _name(entry.cashier),
        'uploaded_by_name': _name(entry.uploaded_by),
        'uploaded_at': entry.uploaded_at.isoformat(),
        'upload_count': entry.upload_count,
        'status': entry.status,
        'resolution': entry.resolution,
        'invoice_id': entry.invoice_id,
        'invoice_number': entry.invoice.invoice_number if entry.invoice_id else None,
        'resolved_by_name': _name(entry.resolved_by),
        'resolved_at': entry.resolved_at.isoformat() if entry.resolved_at else None,
        'resolution_note': entry.resolution_note,
    }


def _base_qs(request):
    qs = ProblemTransaction.objects.select_related('cashier', 'uploaded_by', 'resolved_by', 'invoice')
    return filter_by_branch(qs, request)


def _error(exc):
    return Response(exc.body, status=exc.status)


class ProblemTransactionListView(APIView):
    def get(self, request):
        if (denied := _denied(request)) is not None:
            return denied
        qs = _base_qs(request)
        counts = {s: 0 for s, _ in ProblemTransaction.STATUS_CHOICES}
        for row in qs.order_by().values('status').annotate(n=Count('id')):
            counts[row['status']] = row['n']

        status = (request.GET.get('status') or ProblemTransaction.OPEN).strip()
        if status != 'all':
            qs = qs.filter(status=status)
        if q := (request.GET.get('q') or '').strip():
            qs = qs.filter(Q(till_invoice_number__icontains=q) | Q(patient_no__icontains=q)
                           | Q(till_machine__icontains=q) | Q(invoice__invoice_number__icontains=q))
        total = qs.count()
        try:
            page = max(1, int(request.GET.get('page') or 1))
        except ValueError:
            page = 1
        rows = list(qs[(page - 1) * PAGE_SIZE: page * PAGE_SIZE])
        names = dict(Patient.objects.filter(patient_no__in={r.patient_no for r in rows if r.patient_no})
                     .values_list('patient_no', 'name'))
        results = []
        for entry in rows:
            data = serialize(entry, patient_names=names)
            if entry.status == ProblemTransaction.OPEN:
                data['possible_duplicates'] = len(svc.duplicate_candidates(entry))
            results.append(data)
        return Response({'count': total, 'page': page, 'page_size': PAGE_SIZE,
                         'counts': counts, 'results': results})

    def post(self, request):
        if (denied := _denied(request)) is not None:
            return denied
        try:
            entry, created = svc.upload(request, request.data, branch=write_branch(request, locked=True))
        except svc.ProblemTransactionError as exc:
            return _error(exc)
        data = serialize(entry)
        data['created'] = created
        data['possible_duplicates'] = (len(svc.duplicate_candidates(entry))
                                       if entry.status == ProblemTransaction.OPEN else 0)
        return Response(data, status=201 if created else 200)


class ProblemTransactionStatusView(APIView):
    """What became of the sales one till handed over — the till's read-back."""

    def get(self, request):
        if (denied := _denied(request)) is not None:
            return denied
        machine = (request.GET.get('machine') or '').strip()
        numbers = [n.strip() for n in (request.GET.get('numbers') or '').split(',') if n.strip()][:200]
        qs = (ProblemTransaction.objects.select_related('invoice')
              .filter(till_machine=machine, till_invoice_number__in=numbers))
        return Response([{
            'id': e.id,
            'till_invoice_number': e.till_invoice_number,
            'status': e.status,
            'resolution': e.resolution,
            'invoice_id': e.invoice_id,
            'invoice_number': e.invoice.invoice_number if e.invoice_id else None,
            'resolution_note': e.resolution_note,
        } for e in qs])


class ProblemTransactionDetailView(APIView):
    def get(self, request, pk):
        if (denied := _denied(request)) is not None:
            return denied
        entry = _base_qs(request).filter(pk=pk).first()
        if entry is None:
            return Response({'error': 'Tidak ditemukan.'}, status=404)
        data = serialize(entry)
        data['payload'] = entry.payload
        if entry.status == ProblemTransaction.OPEN:
            draft, problems = svc.diagnose(entry)
            data['draft'] = draft
            data['problems'] = problems
            data['duplicates'] = svc.duplicate_candidates(entry)
            data['duplicate_window_minutes'] = int(svc.DUPLICATE_WINDOW.total_seconds() // 60)
        return Response(data)


class ProblemTransactionResolveView(APIView):
    def post(self, request, pk):
        if (denied := _denied(request)) is not None:
            return denied
        if not _base_qs(request).filter(pk=pk).exists():
            return Response({'error': 'Tidak ditemukan.'}, status=404)
        try:
            entry, response = svc.resolve(
                request, pk, request.data.get('invoice'),
                confirm_not_duplicate=bool(request.data.get('confirm_not_duplicate')),
                note=request.data.get('note') or '')
        except svc.ProblemTransactionError as exc:
            return _error(exc)
        if response.status_code != 201:
            return response
        entry.refresh_from_db()
        return Response({'entry': serialize(entry), 'invoice': response.data}, status=201)


class ProblemTransactionLinkView(APIView):
    def post(self, request, pk):
        if (denied := _denied(request)) is not None:
            return denied
        if not _base_qs(request).filter(pk=pk).exists():
            return Response({'error': 'Tidak ditemukan.'}, status=404)
        try:
            entry = svc.link_existing(request, pk, request.data.get('invoice_id'),
                                      note=request.data.get('note') or '')
        except svc.ProblemTransactionError as exc:
            return _error(exc)
        return Response(serialize(entry))


class ProblemTransactionRejectView(APIView):
    def post(self, request, pk):
        if (denied := _denied(request)) is not None:
            return denied
        if not _base_qs(request).filter(pk=pk).exists():
            return Response({'error': 'Tidak ditemukan.'}, status=404)
        try:
            entry = svc.reject(request, pk, request.data.get('reason'))
        except svc.ProblemTransactionError as exc:
            return _error(exc)
        return Response(serialize(entry))

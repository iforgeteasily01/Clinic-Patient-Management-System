"""Superuser tool: compare one day against the Vercel dashboard and re-send it.

GET  /api/admin/vercel-sync/?date=YYYY-MM-DD   what the server would send, and
                                               what the dashboard holds now
POST /api/admin/vercel-sync/  {date}           send it; returns the report

Both default to today (Jakarta). See services/vercel_sync.py.
"""
from rest_framework.response import Response
from rest_framework.views import APIView

from ..auth_backend import IsAppAuthenticated
from ..models import AuditLog
from ..services import vercel_sync


def _refuse(request):
    if request.user.role != 'superuser':
        return Response({'error': 'Hanya superuser yang dapat menyinkronkan dasbor.'}, status=403)
    return None


class VercelSyncView(APIView):
    permission_classes = [IsAppAuthenticated]

    def get(self, request):
        refused = _refuse(request)
        if refused:
            return refused
        try:
            day = vercel_sync.parse_day(request.query_params.get('date'))
        except vercel_sync.SyncDayError as exc:
            return Response({'error': str(exc)}, status=400)
        return Response(vercel_sync.preview(day))

    def post(self, request):
        refused = _refuse(request)
        if refused:
            return refused
        try:
            day = vercel_sync.parse_day((request.data or {}).get('date'))
        except vercel_sync.SyncDayError as exc:
            return Response({'error': str(exc)}, status=400)

        report = vercel_sync.run(day)

        AuditLog.objects.create(
            performed_by=request.user,
            action='SYNC',
            entity_type='VercelDashboard',
            entity_id=day.isoformat(),
            description=(
                f'Dasbor Vercel disinkronkan untuk {day.isoformat()}: '
                f'{report["written"]}/{report["sent"]} event tertulis'
                + (f', {len(report["failed"])} ditolak' if report['failed'] else '')
                + (f', {len(report["errors"])} galat' if report['errors'] else '')
            ),
            metadata={
                'sent': report['sent'], 'written': report['written'],
                'failed': report['failed'][:20], 'errors': report['errors'][:5],
                'clinic': report['clinic'], 'dashboard': report['dashboard'],
            },
        )
        return Response(report, status=200 if not report['errors'] else 502)

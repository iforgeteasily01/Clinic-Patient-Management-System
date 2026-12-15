import datetime
import io
import os
from decimal import Decimal
from zoneinfo import ZoneInfo

import openpyxl
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from django.db.models import BooleanField, Case, Count, DecimalField, F, Q, Sum, Value, When
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status
from rest_framework.negotiation import DefaultContentNegotiation
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView


class IgnoreFormatQueryNegotiation(DefaultContentNegotiation):
    """
    Content negotiation that ignores the reserved ``?format=`` query parameter.

    DRF's default negotiation treats ``?format=xxx`` as a renderer selector and
    raises 404 when no renderer matches (e.g. ``?format=xlsx``). This view uses
    ``?output=`` to pick json vs. xlsx itself, so we always return the first
    (JSON) renderer and let the view decide the real output.
    """

    def select_renderer(self, request, renderers, format_suffix=None):
        renderer = renderers[0]
        return renderer, renderer.media_type

from ..models import (
    InventoryBatch,
    InventoryItem,
    Invoice,
    InvoiceItem,
    InvoicePayment,
    PurchaseInvoice,
    SiteConfig,
    StockOutLog,
)
from ..services import sales_report
from ..accounting_checks import IMPORTED_INVOICE_PREFIX
from ..services.branches import filter_by_branch

_JAKARTA = ZoneInfo('Asia/Jakarta')


def payment_method_breakdown(invoices):
    """Sales per payment method over ``invoices``, honouring split payments.

    Grouping straight on ``Invoice.payment_method`` credits a split invoice's
    whole grand total to whichever method the cashier picked first — the cash
    drawer then reads high by the part that went to the bank, which is exactly
    what the cashier is trying to reconcile. So: invoices with no split rows are
    summed on their own method as before, and split invoices are summed from
    their ``InvoicePayment`` rows instead.

    ``invoice_count`` counts an invoice once per method it touched, so the counts
    across methods can exceed the number of invoices in the range.

    Voided invoices are excluded here as well as by every caller. Belt and braces
    on purpose: the two branches below must agree about what is in scope, and a
    caller that forgot the filter would otherwise drop a voided split invoice
    while still counting a voided single-method one.

    A sale with no payment method is bucketed by what *is* known about it, via
    ``sales_report.payment_label``: iPos imports get their own *Impor iPos*
    row, a sale with only a payment account gets one row per account
    (*Bank BCA (metode tidak tercatat)*), and only a sale with neither is
    *Tidak Diketahui*. Those rows carry ``payment_method_id = None``.

    Returns ``[{'payment_method_id', 'method', 'account_number', 'total',
    'invoice_count'}]``, largest first, with ``total`` as a Decimal.
    """
    invoices = invoices.filter(is_voided=False)

    split_invoice_ids = set(
        InvoicePayment.objects
        .filter(invoice__in=invoices)
        .values_list('invoice_id', flat=True)
    )

    rows = {}

    def add(r, is_ipos, total, count):
        if r['payment_method_id']:
            key = ('method', r['payment_method_id'])
            account_number = r['payment_method__linked_account__account_number']
        elif is_ipos:
            key, account_number = ('ipos',), None
        elif r['payment_account_id']:
            key = ('account', r['payment_account_id'])
            account_number = r['payment_account__account_number']
        else:
            key, account_number = ('unknown',), None
        row = rows.setdefault(key, {
            'payment_method_id': r['payment_method_id'],
            'method': sales_report.payment_label(
                r['payment_method__name'], r['payment_account__name'], is_ipos),
            'account_number': account_number,
            'total': Decimal('0'),
            'invoice_count': 0,
        })
        row['total'] += total or Decimal('0')
        row['invoice_count'] += count

    group_by = (
        'payment_method_id', 'payment_method__name',
        'payment_method__linked_account__account_number',
        'payment_account_id', 'payment_account__name',
        'payment_account__account_number',
    )

    unsplit = (
        invoices.exclude(id__in=split_invoice_ids)
        .annotate(is_ipos=Case(
            When(invoice_number__startswith=sales_report.IPOS_PREFIX, then=True),
            default=False, output_field=BooleanField(),
        ))
        .values(*group_by, 'is_ipos')
        .annotate(total=Sum('grand_total'), invoice_count=Count('id'))
    )
    for r in unsplit:
        add(r, r['is_ipos'], r['total'], r['invoice_count'])

    # A split tender with no method is named by its account, never as iPos:
    # imports carry no tenders at all.
    split = (
        InvoicePayment.objects
        .filter(invoice__in=invoices)
        .values(*group_by)
        .annotate(total=Sum('amount'), invoice_count=Count('invoice_id', distinct=True))
    )
    for r in split:
        add(r, False, r['total'], r['invoice_count'])

    return sorted(rows.values(), key=lambda r: r['total'], reverse=True)


class DashboardReportView(APIView):
    def get(self, request):
        now = timezone.now()
        # Use Jakarta local time so "today" and "this month" match clinic hours.
        local_now = now.astimezone(_JAKARTA)

        today_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        month_start = local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

        if local_now.month == 1:
            last_month_start = local_now.replace(
                year=local_now.year - 1, month=12, day=1,
                hour=0, minute=0, second=0, microsecond=0,
            )
        else:
            last_month_start = month_start.replace(month=month_start.month - 1)

        # A voided invoice is not revenue and its money never reached a drawer,
        # so it must leave these totals the moment it is voided — whether or not
        # its transaction date has been journalled yet. The GL side of a void is
        # handled separately (unposted invoices are skipped by the journal sweep,
        # posted ones get a same-day reversing void memo); these aggregates read
        # Invoice rows directly and so need the filter of their own.
        # Branch-scoped as well: the three windows must agree about what is in
        # scope, and a month-on-month delta that silently compares one branch
        # against the group is worse than no delta at all.
        sales = filter_by_branch(Invoice.objects.filter(is_voided=False), request)
        inv_today = sales.filter(datetime__gte=today_start)
        inv_month = sales.filter(datetime__gte=month_start)
        inv_last_month = sales.filter(
            datetime__gte=last_month_start, datetime__lt=month_start
        )

        today_agg = inv_today.aggregate(total=Sum('grand_total'), count=Count('id'))
        month_agg = inv_month.aggregate(total=Sum('grand_total'), count=Count('id'))
        last_month_agg = inv_last_month.aggregate(total=Sum('grand_total'), count=Count('id'))

        payment_breakdown = payment_method_breakdown(inv_month)

        # Deliberately NOT branch-scoped. The item catalog is shared across
        # branches and ``min_stock`` belongs to the item, not to a location —
        # the same reasoning InventoryDashboardView already applies when it
        # classifies stock per item across warehouses rather than per row. A
        # per-branch low-stock view would need a per-branch min_stock to mean
        # anything, and that field does not exist.
        items_qs = InventoryItem.objects.filter(is_service=False, is_active=True).annotate(
            total_stock=Coalesce(Sum('batches__quantity_remaining'), Value(0, output_field=DecimalField()))
        )
        low_stock_items = list(
            items_qs
            .filter(total_stock__lt=F('min_stock'))
            .values('id', 'code', 'name', 'unit_small', 'min_stock', 'total_stock')
            .order_by('name')
        )

        recent = (
            sales
            .select_related('patient_no', 'payment_method')
            .order_by('-datetime')[:10]
        )
        recent_data = [
            {
                'invoice_number': inv.invoice_number,
                'datetime': inv.datetime,
                'patient_name': inv.patient_no.name if inv.patient_no else None,
                'grand_total': str(inv.grand_total),
                'payment_method_id': inv.payment_method_id,
                'payment_method_name': inv.payment_method.name if inv.payment_method_id else None,
            }
            for inv in recent
        ]

        return Response({
            'revenue': {
                'today_total': str(today_agg['total'] or 0),
                'today_count': today_agg['count'] or 0,
                'this_month_total': str(month_agg['total'] or 0),
                'this_month_count': month_agg['count'] or 0,
                'last_month_total': str(last_month_agg['total'] or 0),
                'last_month_count': last_month_agg['count'] or 0,
                'by_payment_method': [
                    {
                        'payment_method_id': r['payment_method_id'],
                        'method': r['method'],
                        'total': str(r['total'] or 0),
                        'count': r['invoice_count'],
                    }
                    for r in payment_breakdown
                ],
            },
            'inventory': {
                'total_active_items': items_qs.count(),
                'low_stock_count': len(low_stock_items),
                'low_stock_items': low_stock_items,
            },
            'recent_invoices': recent_data,
        })


class SalesRangeReportView(APIView):
    """
    GET /api/reports/sales/?start=YYYY-MM-DD&end=YYYY-MM-DD

    Sales over an inclusive date range (a single date is ``start == end``):
    the total, the per-payment-method split, and one row per calendar day.
    Returns are reported beside sales (``returns_total`` / ``net_total``),
    never subtracted from ``total``. Defaults to month-to-date in Jakarta time.
    Scoping rules live in ``services/sales_report.py``.
    """

    def get(self, request):
        start, end, err = _parse_report_range(request)
        if err:
            return Response({'error': err}, status=status.HTTP_400_BAD_REQUEST)

        invoices = sales_report.sales_invoices(request, start, end)
        returns = sales_report.sales_returns(request, start, end)
        totals = sales_report.range_totals(invoices, returns)

        return Response({
            'start': str(start),
            'end': str(end),
            'total': str(totals['total']),
            'invoice_count': totals['invoice_count'],
            'discount': str(totals['discount']),
            'tax': str(totals['tax']),
            'additional_charges': str(totals['additional_charges']),
            'returns_total': str(totals['returns_total']),
            'returns_count': totals['returns_count'],
            'net_total': str(totals['net_total']),
            'by_account': [
                {
                    'account_id': r['payment_method_id'],
                    'account_number': r['account_number'],
                    'account_name': r['method'],
                    'total': str(r['total'] or 0),
                    'invoice_count': r['invoice_count'],
                }
                for r in payment_method_breakdown(invoices)
            ],
            'by_day': [
                {
                    **row,
                    'date': str(row['date']),
                    **{k: str(row[k]) for k in ('total', 'discount', 'tax', 'returns_total', 'net_total')},
                }
                for row in sales_report.daily_breakdown(invoices, returns, start, end)
            ],
        })


_POSTING_LABELS = {
    'unposted': 'Belum dijurnal',
    'posted':   'Sudah dijurnal',
    'excluded': 'Dicatat manual',
}


def _posting_label(row):
    """'excluded' means two different things: a sale booked by hand (mark-paid)
    or imported iPos history (exclude_ipos_invoices). Say which."""
    status = row['posting_status']
    if status == 'excluded' and (row['invoice_number'] or '').startswith(
            f'{IMPORTED_INVOICE_PREFIX}-'):
        return 'Impor iPos'
    return _POSTING_LABELS.get(status, status)


class SalesInvoiceListView(APIView):
    """
    GET /api/reports/sales/invoices/?start=&end=&q=&page=&page_size=

    The invoices behind ``/api/reports/sales/``'s total, oldest first, paged
    server-side (default 50, max 500). Same scope as the summary by
    construction — both read ``services/sales_report.sales_invoices``. ``q``
    narrows by invoice number, patient number or patient name.
    """

    def get(self, request):
        start, end, err = _parse_report_range(request)
        if err:
            return Response({'error': err}, status=status.HTTP_400_BAD_REQUEST)

        qs = sales_report.sales_invoices(request, start, end)
        q = request.query_params.get('q', '').strip()
        if q:
            qs = qs.filter(
                Q(invoice_number__icontains=q)
                | Q(patient_no__patient_no__icontains=q)
                | Q(patient_no__name__icontains=q)
            )
        qs = qs.order_by('datetime', 'id')

        try:
            page = max(int(request.query_params.get('page', 1)), 1)
            page_size = min(max(int(request.query_params.get('page_size', 50)), 1), 500)
        except ValueError:
            return Response({'error': 'page dan page_size harus angka.'},
                            status=status.HTTP_400_BAD_REQUEST)

        count = qs.count()
        offset = (page - 1) * page_size
        rows = sales_report.invoice_rows(qs[offset:offset + page_size])

        return Response({
            'start': str(start),
            'end': str(end),
            'count': count,
            'page': page,
            'page_size': page_size,
            'total_pages': max((count + page_size - 1) // page_size, 1),
            'results': [
                {
                    **r,
                    'date': str(r['date']),
                    'discount': str(r['discount']),
                    'tax': str(r['tax']),
                    'grand_total': str(r['grand_total']),
                    'posting_label': _posting_label(r),
                }
                for r in rows
            ],
        })


def _num(v):
    """Decimal -> float for openpyxl; ints stay ints."""
    return float(v) if isinstance(v, Decimal) else v


def _money_format(ws, first_row, last_row, cols):
    for r in range(first_row, last_row):
        for c in cols:
            ws.cell(r, c).number_format = '#,##0'


class SalesReportExportView(APIView):
    """
    GET /api/reports/sales/export/?start=YYYY-MM-DD&end=YYYY-MM-DD

    The sales report as a workbook: Ringkasan, Per Hari, Faktur, Per Item.

    Authenticated and branch-scoped like the JSON — unlike GenerateReportView,
    which is AllowAny because it is opened as a bare link. The page downloads
    this through ``apiFetch`` as a blob instead, so the token and the
    ``X-Branch-Id`` header both travel with it.
    """
    content_negotiation_class = IgnoreFormatQueryNegotiation

    def get(self, request):
        start, end, err = _parse_report_range(request)
        if err:
            return Response({'error': err}, status=status.HTTP_400_BAD_REQUEST)

        invoices = sales_report.sales_invoices(request, start, end)
        returns = sales_report.sales_returns(request, start, end)
        totals = sales_report.range_totals(invoices, returns)
        period = (
            start.strftime('%d/%m/%Y') if start == end
            else f'{start.strftime("%d/%m/%Y")} - {end.strftime("%d/%m/%Y")}'
        )

        wb = openpyxl.Workbook()

        # ── Ringkasan ──
        ws = wb.active
        ws.title = 'Ringkasan'
        ws.sheet_view.showGridLines = False
        row, _ = _write_banner(ws, 'Laporan Penjualan', period, 4)
        summary = [
            ['Total Penjualan', _num(totals['total'])],
            ['Jumlah Faktur', totals['invoice_count']],
            ['Total Diskon', _num(totals['discount'])],
            ['Total Pajak', _num(totals['tax'])],
            ['Biaya Tambahan', _num(totals['additional_charges'])],
            [f'Retur ({totals["returns_count"]} dokumen)', _num(totals['returns_total'])],
            ['Penjualan Bersih (setelah retur)', _num(totals['net_total'])],
        ]
        first = row
        for line in summary:
            row = _write_data_row(ws, row, line)
            ws.cell(row - 1, 1).font = Font(bold=True)
        for r in range(first, row):
            if r != first + 1:  # the invoice count is a count, not money
                ws.cell(r, 2).number_format = '#,##0'
        row += 1
        method_cols = ['Metode Pembayaran', 'No. Akun', 'Jml. Faktur', 'Total']
        row = _write_table_header(ws, row, method_cols)
        method_rows = [
            [r['method'], r['account_number'] or '', r['invoice_count'], _num(r['total'] or 0)]
            for r in payment_method_breakdown(invoices)
        ]
        first = row
        for line in method_rows:
            row = _write_data_row(ws, row, line)
        _money_format(ws, first, row, [4])
        _autosize(ws, method_cols, summary + method_rows)

        # ── Per Hari ──
        ws = wb.create_sheet('Per Hari')
        ws.sheet_view.showGridLines = False
        day_cols = ['Tanggal', 'Hari', 'Jml. Faktur', 'Diskon', 'Pajak',
                    'Penjualan', 'Retur', 'Bersih']
        row, _ = _write_banner(ws, 'Laporan Penjualan Per Hari', period, len(day_cols))
        row = _write_table_header(ws, row, day_cols)
        day_rows = [
            [d['date'].strftime('%d/%m/%Y'), d['weekday'], d['invoice_count'],
             _num(d['discount']), _num(d['tax']), _num(d['total']),
             _num(d['returns_total']), _num(d['net_total'])]
            for d in sales_report.daily_breakdown(invoices, returns, start, end)
        ]
        first = row
        for line in day_rows:
            row = _write_data_row(ws, row, line)
        total_row = ['TOTAL', '', totals['invoice_count'], _num(totals['discount']),
                     _num(totals['tax']), _num(totals['total']),
                     _num(totals['returns_total']), _num(totals['net_total'])]
        row = _write_data_row(ws, row, total_row)
        for c in range(1, len(day_cols) + 1):
            ws.cell(row - 1, c).font = Font(bold=True)
        _money_format(ws, first, row, [4, 5, 6, 7, 8])
        _autosize(ws, day_cols, day_rows + [total_row])

        # ── Faktur ──
        ws = wb.create_sheet('Faktur')
        ws.sheet_view.showGridLines = False
        inv_cols = ['No. Faktur', 'Tanggal', 'Jam', 'No. Pasien', 'Nama Pasien',
                    'Kasir', 'Pembayaran', 'Diskon', 'Pajak', 'Total', 'Status Jurnal']
        row, _ = _write_banner(ws, 'Daftar Faktur Penjualan', period, len(inv_cols))
        row = _write_table_header(ws, row, inv_cols)
        inv_rows = [
            [r['invoice_number'], r['date'].strftime('%d/%m/%Y'), r['time'],
             r['patient_no'], r['patient_name'], r['cashier'], r['payment'],
             _num(r['discount']), _num(r['tax']), _num(r['grand_total']),
             _posting_label(r)]
            for r in sales_report.invoice_rows(invoices.order_by('datetime', 'id'))
        ]
        first = row
        for line in inv_rows:
            row = _write_data_row(ws, row, line)
        _money_format(ws, first, row, [8, 9, 10])
        _autosize(ws, inv_cols, inv_rows)

        # ── Per Item ──
        ws = wb.create_sheet('Per Item')
        ws.sheet_view.showGridLines = False
        lo, hi = sales_report.jakarta_bounds(start, end)
        lines = filter_by_branch(
            InvoiceItem.objects
            .select_related('item', 'item__item_category', 'invoice')
            .filter(invoice__datetime__gte=lo, invoice__datetime__lt=hi,
                    invoice__is_voided=False),
            request, field='invoice__branch',
        )
        items = _build_sales_by_item(start, end, lines=lines)
        row, _ = _write_banner(ws, 'Penjualan Per Item Per Jenis', period, len(_SALES_COLUMNS))
        row = _write_table_header(ws, row, _SALES_COLUMNS)
        first = row
        for line in items['rows']:
            row = _write_data_row(ws, row, line)
        _money_format(ws, first, row, [6])
        _autosize(ws, _SALES_COLUMNS, items['rows'])

        buf = io.BytesIO()
        wb.save(buf)
        filename = (
            f'laporan_penjualan_{start}.xlsx' if start == end
            else f'laporan_penjualan_{start}_{end}.xlsx'
        )
        response = HttpResponse(
            buf.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response


_ID_MONTHS = [
    '', 'Januari', 'Februari', 'Maret', 'April', 'Mei', 'Juni',
    'Juli', 'Agustus', 'September', 'Oktober', 'November', 'Desember',
]


def _month_label(year, month):
    return f'{_ID_MONTHS[month]} {year}'


class SalesItemsBreakdownView(APIView):
    """
    GET /api/reports/sales-items/?start=YYYY-MM-DD&end=YYYY-MM-DD

    Item-level sales analytics over an inclusive date range, grouped by calendar
    month (Jakarta time). For each month and for the whole range it reports the
    revenue/quantity split per category, the top treatment, the top physical
    item, and the leading category. Defaults to the current month-to-date.
    """

    def get(self, request):
        today = timezone.now().astimezone(_JAKARTA).date()

        def parse(param, default):
            raw = request.query_params.get(param, '').strip()
            if not raw:
                return default, None
            try:
                return datetime.date.fromisoformat(raw), None
            except ValueError:
                return None, f'Tanggal {param} tidak valid. Gunakan format YYYY-MM-DD.'

        start, err = parse('start', today.replace(day=1))
        if err:
            return Response({'error': err}, status=status.HTTP_400_BAD_REQUEST)
        end, err = parse('end', today)
        if err:
            return Response({'error': err}, status=status.HTTP_400_BAD_REQUEST)
        if start > end:
            return Response(
                {'error': 'Tanggal mulai tidak boleh setelah tanggal akhir.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        range_start = datetime.datetime(start.year, start.month, start.day, tzinfo=_JAKARTA)
        range_end = datetime.datetime(end.year, end.month, end.day, tzinfo=_JAKARTA) + datetime.timedelta(days=1)

        lines = (
            InvoiceItem.objects
            .select_related('item', 'item__item_category', 'invoice')
            .filter(
                invoice__datetime__gte=range_start,
                invoice__datetime__lt=range_end,
                invoice__is_voided=False,
            )
        )

        # month key -> aggregation buckets
        months = {}

        def new_month(year, month):
            return {
                'month': f'{year:04d}-{month:02d}',
                'label': _month_label(year, month),
                'revenue': 0.0,
                'qty': 0.0,
                'line_count': 0,
                'categories': {},    # name -> {revenue, qty, line_count}
                'treatments': {},    # key  -> {name, revenue, qty}
                'items': {},         # key  -> {name, revenue, qty}
            }

        def accumulate(bucket, ii, is_service, cat_name, name, key, revenue, qty):
            bucket['revenue'] += revenue
            bucket['qty'] += qty
            bucket['line_count'] += 1

            cat = bucket['categories'].get(cat_name)
            if cat is None:
                cat = {'revenue': 0.0, 'qty': 0.0, 'line_count': 0}
                bucket['categories'][cat_name] = cat
            cat['revenue'] += revenue
            cat['qty'] += qty
            cat['line_count'] += 1

            target = bucket['treatments'] if is_service else bucket['items']
            entry = target.get(key)
            if entry is None:
                entry = {'name': name, 'category': cat_name, 'revenue': 0.0, 'qty': 0.0}
                target[key] = entry
            entry['revenue'] += revenue
            entry['qty'] += qty

        overall = new_month(0, 0)
        overall['month'] = None
        overall['label'] = 'Total'

        for ii in lines:
            revenue = float(ii.price) * float(ii.quantity) * (1 - float(ii.discount_pct) / 100)
            qty = float(ii.quantity)

            if ii.item_id:
                is_service = bool(ii.item.is_service)
                name = ii.item.name
                key = ii.item_id
                if ii.item.item_category_id:
                    cat_name = ii.item.item_category.name
                else:
                    cat_name = ii.item.category or 'Tanpa Kategori'
            else:
                is_service = False
                name = ii.item_name or 'Item Lain'
                key = f'name:{name}'
                cat_name = 'Tanpa Kategori'

            local_dt = ii.invoice.datetime.astimezone(_JAKARTA)
            mkey = (local_dt.year, local_dt.month)
            bucket = months.get(mkey)
            if bucket is None:
                bucket = new_month(local_dt.year, local_dt.month)
                months[mkey] = bucket

            accumulate(bucket, ii, is_service, cat_name, name, key, revenue, qty)
            accumulate(overall, ii, is_service, cat_name, name, key, revenue, qty)

        def finalize(bucket):
            categories = sorted(
                (
                    {
                        'name': cname,
                        'revenue': round(c['revenue'], 2),
                        'qty': round(c['qty'], 3),
                        'line_count': c['line_count'],
                    }
                    for cname, c in bucket['categories'].items()
                ),
                key=lambda c: c['revenue'],
                reverse=True,
            )

            def top(entries, metric):
                if not entries:
                    return None
                best = max(entries.values(), key=lambda e: e[metric])
                return {
                    'name': best['name'],
                    'category': best.get('category', ''),
                    'qty': round(best['qty'], 3),
                    'revenue': round(best['revenue'], 2),
                }

            return {
                'month': bucket['month'],
                'label': bucket['label'],
                'total_revenue': round(bucket['revenue'], 2),
                'total_qty': round(bucket['qty'], 3),
                'line_count': bucket['line_count'],
                'by_category': categories,
                'top_category': categories[0] if categories else None,
                'top_treatment': top(bucket['treatments'], 'qty'),
                'top_item': top(bucket['items'], 'qty'),
            }

        months_out = [finalize(months[k]) for k in sorted(months.keys())]

        return Response({
            'start': str(start),
            'end': str(end),
            'overall': finalize(overall),
            'months': months_out,
        })


# ── Generate Report (parametrized, JSON preview + .xlsx download) ─────────────

_REPORT_TITLES = {
    'stock_in':      'Laporan Daftar Item Masuk',
    'stock_out':     'Laporan Daftar Item Keluar',
    'purchases':     'Laporan Pembelian Detail',
    'sales_by_item': 'Daftar Penjualan Per Item Per Jenis',
}

_STOCK_COLUMNS = [
    'No Transaksi', 'Dept.', 'Tanggal', 'Kode Item',
    'Nama Item', 'Jumlah', 'Satuan', 'Keterangan',
]
_PURCHASE_LINE_COLUMNS = [
    'No.', 'Kd. Item', 'Nama Item', 'Jml', 'Satuan', 'Harga', 'Pot. %', 'Total',
]
_SALES_COLUMNS = [
    'Kode Item', 'Nama Item', 'Jenis', 'Jumlah', 'Satuan', 'Total Harga',
]


def _parse_report_range(request):
    """Return (start_date, end_date, error_str). Defaults to month-to-date (Jakarta)."""
    today = timezone.now().astimezone(_JAKARTA).date()

    def parse(param, default):
        raw = request.query_params.get(param, '').strip()
        if not raw:
            return default, None
        try:
            return datetime.date.fromisoformat(raw), None
        except ValueError:
            return None, f'Tanggal {param} tidak valid. Gunakan format YYYY-MM-DD.'

    start, err = parse('start', today.replace(day=1))
    if err:
        return None, None, err
    end, err = parse('end', today)
    if err:
        return None, None, err
    if start > end:
        return None, None, 'Tanggal mulai tidak boleh setelah tanggal akhir.'
    return start, end, None


def _build_stock_in(start, end):
    qs = (
        InventoryBatch.objects
        .select_related('item', 'warehouse', 'purchase_invoice')
        .filter(input_date__gte=start, input_date__lte=end)
        .order_by('input_date', 'id')
    )
    rows = []
    for b in qs:
        if b.purchase_invoice_id:
            no_trx = b.purchase_invoice.internal_id
            keterangan = b.purchase_invoice.notes or ''
        else:
            no_trx = f'IB-{b.id}'
            keterangan = ''
        rows.append([
            no_trx,
            b.warehouse.code if b.warehouse_id else '',
            b.input_date.isoformat(),
            b.item.code if b.item_id else '',
            b.item.name if b.item_id else '',
            float(b.quantity_initial),
            b.item.unit_small if b.item_id else '',
            keterangan,
        ])
    return {'kind': 'flat', 'columns': _STOCK_COLUMNS, 'rows': rows}


def _build_stock_out(start, end):
    qs = (
        StockOutLog.objects
        .select_related('item', 'warehouse')
        .filter(out_date__gte=start, out_date__lte=end)
        .order_by('out_date', 'id')
    )
    rows = []
    for log in qs:
        rows.append([
            f'SO-{log.id}',
            log.warehouse.code if log.warehouse_id else '',
            log.out_date.isoformat(),
            log.item.code if log.item_id else '',
            log.item.name if log.item_id else '',
            float(log.quantity),
            log.item.unit_small if log.item_id else '',
            log.notes or '',
        ])
    return {'kind': 'flat', 'columns': _STOCK_COLUMNS, 'rows': rows}


def _build_purchases(start, end):
    qs = (
        PurchaseInvoice.objects
        .select_related('supplier', 'warehouse')
        .prefetch_related('items__item', 'payments')
        .filter(purchase_date__gte=start, purchase_date__lte=end, is_voided=False)
        .order_by('purchase_date', 'id')
    )
    groups = []
    for inv in qs:
        lines = []
        for idx, it in enumerate(inv.items.all(), start=1):
            qty = float(it.quantity)
            unit_cost = float(it.unit_cost)
            discount = float(it.total_discount)
            gross = qty * unit_cost
            total = gross - discount
            pot_pct = (discount / gross * 100) if gross else 0.0
            lines.append([
                idx,
                it.item.code if it.item_id else '',
                it.item_name,
                qty,
                it.unit or '',
                unit_cost,
                round(pot_pct, 2),
                round(total, 2),
            ])
        # The newest settlement against this invoice. A purchase is paid in
        # instalments, each with its own date, so there is no single payment date
        # on the invoice itself — the latest one is what the report files it
        # under. Unpaid invoices have no payment rows and report ''.
        pay_dates = [p.payment_date for p in inv.payments.all()]
        last_payment = max(pay_dates) if pay_dates else None
        groups.append({
            'header': {
                'No Transaksi': inv.internal_id,
                'Tanggal': inv.purchase_date.isoformat(),
                'Tgl. Bayar': last_payment.isoformat() if last_payment else '',
                'Dept.': inv.warehouse.code if inv.warehouse_id else '',
                'Kode Supp.': inv.supplier_id,
                'Nama Supplier': inv.supplier.name if inv.supplier_id else '',
            },
            'lines': lines,
        })
    return {'kind': 'grouped', 'line_columns': _PURCHASE_LINE_COLUMNS, 'groups': groups}


def _build_sales_by_item(start, end, lines=None):
    """``lines`` lets a caller pass an already branch-scoped InvoiceItem queryset
    (the sales export does); GenerateReportView passes none and keeps its
    original, unscoped behaviour."""
    if lines is None:
        range_start = datetime.datetime(start.year, start.month, start.day, tzinfo=_JAKARTA)
        range_end = datetime.datetime(end.year, end.month, end.day, tzinfo=_JAKARTA) + datetime.timedelta(days=1)
        lines = (
            InvoiceItem.objects
            .select_related('item', 'item__item_category', 'invoice')
            .filter(
                invoice__datetime__gte=range_start,
                invoice__datetime__lt=range_end,
                invoice__is_voided=False,
            )
        )
    items = lines

    agg = {}
    for ii in items:
        line_total = float(ii.price) * float(ii.quantity) * (1 - float(ii.discount_pct) / 100)
        if ii.item_id:
            key = ii.item_id
            code = ii.item.code
            name = ii.item.name
            if ii.item.item_category_id:
                jenis = ii.item.item_category.name
            else:
                jenis = ii.item.category or ''
            unit = ii.item.unit_small
        else:
            key = f'name:{ii.item_name}'
            code = ''
            name = ii.item_name
            jenis = ''
            unit = ''
        bucket = agg.get(key)
        if bucket is None:
            bucket = {'code': code, 'name': name, 'jenis': jenis, 'unit': unit, 'qty': 0.0, 'total': 0.0}
            agg[key] = bucket
        bucket['qty'] += float(ii.quantity)
        bucket['total'] += line_total

    rows = [
        [b['code'], b['name'], b['jenis'], b['qty'], b['unit'], round(b['total'], 2)]
        for b in sorted(agg.values(), key=lambda b: (b['jenis'].lower(), b['name'].lower()))
    ]
    return {'kind': 'flat', 'columns': _SALES_COLUMNS, 'rows': rows}


_REPORT_BUILDERS = {
    'stock_in':      _build_stock_in,
    'stock_out':     _build_stock_out,
    'purchases':     _build_purchases,
    'sales_by_item': _build_sales_by_item,
}


_CENTER = Alignment(horizontal='center', vertical='center')
_RIGHT = Alignment(horizontal='right', vertical='center')
_LEFT = Alignment(horizontal='left', vertical='center')
_THIN = Side(style='thin', color='D0D5DD')
_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)
_HDR_FILL = PatternFill('solid', fgColor='EEF2F6')
_HDR_FONT = Font(bold=True, size=10)


# Logo is bounded to this box (px) and scaled with its aspect ratio preserved.
_LOGO_MAX_W = 130
_LOGO_MAX_H = 78
# Approx px width of one indent step (Calibri 11 "0"), used to push the header
# text just past the logo without depending on data-driven column widths.
_INDENT_PX = 7


def _write_banner(ws, title, period_label, ncols):
    """
    Write the logo + clinic identity + title + period block, left-aligned.

    The text is one full-width merged cell per line, indented just past the logo,
    so it sits tight against the logo regardless of how wide the data columns are.
    Returns (next_free_row, has_logo).
    """
    cfg = SiteConfig.get_solo()
    last_col = get_column_letter(max(ncols, 1))

    # Place + size the logo first so we know how far to indent the text.
    indent = 0
    # `.path` raises ValueError on an ImageField with no file (and on non-local
    # storage), so a bare getattr() default is not enough of a guard here.
    logo = getattr(cfg, 'logo', None)
    logo_path = None
    if logo:
        try:
            logo_path = logo.path
        except (ValueError, NotImplementedError):
            logo_path = None
    has_logo = bool(logo_path and os.path.exists(logo_path))
    if has_logo:
        try:
            img = XLImage(logo_path)
            if img.width and img.height:
                scale = min(_LOGO_MAX_W / img.width, _LOGO_MAX_H / img.height)
                img.width = int(img.width * scale)
                img.height = int(img.height * scale)
            ws.add_image(img, 'A1')
            indent = round(img.width / _INDENT_PX) + 1  # clear the logo, tight
        except Exception:
            has_logo = False  # bad logo: fall back to full-width text

    def line(text, font, row):
        ws.merge_cells(f'A{row}:{last_col}{row}')
        cell = ws.cell(row, 1, text)
        cell.font = font
        cell.alignment = Alignment(horizontal='left', vertical='center', indent=indent)
        return row + 1

    r = 1
    r = line(title, Font(size=14, bold=True), r)
    if cfg.clinic_name:
        r = line(cfg.clinic_name.upper(), Font(size=12, bold=True), r)
    address = ', '.join(p for p in (cfg.address_line1, cfg.address_line2) if p)
    if address:
        r = line(address, Font(size=10), r)
    if cfg.phone_fax:
        r = line(cfg.phone_fax, Font(size=10), r)
    r = line(f'PERIODE : {period_label}', Font(size=10, italic=True), r)

    return r + 1, has_logo  # blank spacer row after the banner


def _write_table_header(ws, row, columns):
    for i, label in enumerate(columns, start=1):
        cell = ws.cell(row, i, label)
        cell.font = _HDR_FONT
        cell.fill = _HDR_FILL
        cell.border = _BORDER
        cell.alignment = _CENTER
    return row + 1


def _write_data_row(ws, row, values):
    for i, v in enumerate(values, start=1):
        cell = ws.cell(row, i, v)
        cell.border = _BORDER
        cell.alignment = _RIGHT if isinstance(v, (int, float)) else _LEFT
    return row + 1


def _autosize(ws, columns, rows):
    """Fit each column to the widest of its header label and data cells."""
    for i, label in enumerate(columns):
        letter = get_column_letter(i + 1)
        longest = len(str(label))
        for row in rows:
            if i >= len(row):
                continue
            v = row[i]
            if v is None:
                continue
            if isinstance(v, float):
                text = f'{v:,.2f}'.rstrip('0').rstrip('.') if v % 1 else f'{int(v):,}'
            elif isinstance(v, int):
                text = f'{v:,}'
            else:
                text = str(v)
            longest = max(longest, len(text))
        ws.column_dimensions[letter].width = min(max(longest + 2, 9), 48)


def _report_to_xlsx(report, title, period_label, filename):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Laporan'
    ws.sheet_view.showGridLines = False

    columns = report['columns'] if report['kind'] == 'flat' else report['line_columns']
    ncols = len(columns)
    row, has_logo = _write_banner(ws, title, period_label, ncols)

    if report['kind'] == 'flat':
        row = _write_table_header(ws, row, columns)
        for data_row in report['rows']:
            row = _write_data_row(ws, row, data_row)
        _autosize(ws, columns, report['rows'])
    else:  # grouped (purchases)
        all_lines = []
        for grp in report['groups']:
            h = grp['header']
            info = (
                f"No Transaksi: {h['No Transaksi']}    Tanggal: {h['Tanggal']}    "
                f"Tgl. Bayar: {h.get('Tgl. Bayar') or '-'}    "
                f"Dept.: {h['Dept.']}    Supplier: {h['Nama Supplier']}"
            )
            ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=max(ncols, 1))
            cell = ws.cell(row, 1, info)
            cell.font = Font(bold=True, size=10)
            cell.alignment = _LEFT
            row += 1
            row = _write_table_header(ws, row, columns)
            for line in grp['lines']:
                row = _write_data_row(ws, row, line)
                all_lines.append(line)
            row += 1  # spacer between invoices
        _autosize(ws, columns, all_lines)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    response = HttpResponse(
        buf.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


class GenerateReportView(APIView):
    """
    GET /api/reports/generate/?type=<slug>&start=YYYY-MM-DD&end=YYYY-MM-DD&format=json|xlsx

    type ∈ {stock_in, stock_out, purchases, sales_by_item}. Defaults: range =
    month-to-date (Jakarta), format = json (on-screen preview). format=xlsx
    returns a downloadable spreadsheet.
    """
    permission_classes = [AllowAny]  # reached via anchor download (no auth header), mirrors InvoiceExportView
    content_negotiation_class = IgnoreFormatQueryNegotiation

    def get(self, request):
        report_type = request.query_params.get('type', '').strip()
        if report_type not in _REPORT_BUILDERS:
            return Response(
                {'error': 'Jenis laporan tidak dikenal.', 'valid_types': list(_REPORT_BUILDERS)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        start, end, err = _parse_report_range(request)
        if err:
            return Response({'error': err}, status=status.HTTP_400_BAD_REQUEST)

        report = _REPORT_BUILDERS[report_type](start, end)
        title = _REPORT_TITLES[report_type]
        period_label = f'{start.strftime("%d/%m/%y")} - {end.strftime("%d/%m/%y")}'

        # Accept both ?output= and the legacy ?format=. DRF normally 404s on an
        # unknown ?format value, but IgnoreFormatQueryNegotiation disables that.
        fmt = (
            request.query_params.get('output')
            or request.query_params.get('format')
            or 'json'
        ).strip().lower()
        if fmt == 'xlsx':
            filename = f'{report_type}_{start}_{end}.xlsx'
            return _report_to_xlsx(report, title, period_label, filename)

        meta = {
            'type': report_type,
            'title': title,
            'start': str(start),
            'end': str(end),
            'period_label': period_label,
        }
        if report['kind'] == 'flat':
            meta['total_rows'] = len(report['rows'])
            return Response({'meta': meta, **report})
        # grouped
        meta['total_rows'] = sum(len(g['lines']) for g in report['groups'])
        meta['group_count'] = len(report['groups'])
        return Response({'meta': meta, **report})

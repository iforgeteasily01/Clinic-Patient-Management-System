"""Item lookup for a till: what can be sold from one warehouse, right now.

``GET /api/pos/items/?warehouse_id=<id>&search=<text>`` (or ``&code=<exact>``;
neither = the whole active catalogue, for a browse picker)

The sale guard (``stock_reconciliation.sale_stock_errors``) refuses an invoice
that takes more of a physical item than its warehouse has free. A till that only
learns this when it sends the invoice is too late — the goods have left. This
endpoint lets the till ask first, with the guard's own arithmetic:
``free_quantity`` = on hand − sold-but-unposted − open opname shortages, for that
one warehouse. So "sellable" here and "accepted" at create time cannot disagree.

Each row carries ``available_quantity`` (null for a service — never stock) and
``sellable``: a service always is; a physical item only with a warehouse and
``available_quantity > 0``. Inactive items are never returned. Read-only.
"""
from decimal import Decimal

from django.db.models import Case, IntegerField, Q, Sum, Value, When
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import InventoryBatch, InventoryItem, Warehouse
from ..services.stock_reconciliation import open_differences, pending_sale_quantities

ZERO = Decimal('0')
MAX_SEARCH_RESULTS = 50


def free_quantities(warehouse_id, item_ids):
    """``{item_id: free}`` for one warehouse — ``free_quantity`` in bulk (three
    queries, not three per item): on hand − sold-but-unposted − open shortage."""
    on_hand = dict(InventoryBatch.objects
                   .filter(warehouse_id=warehouse_id, item_id__in=item_ids, quantity_remaining__gt=0)
                   .values('item_id').annotate(q=Sum('quantity_remaining'))
                   .values_list('item_id', 'q'))
    pending = pending_sale_quantities(item_ids=item_ids, warehouse_id=warehouse_id)
    short = open_differences(item_ids=item_ids, warehouse_id=warehouse_id)
    return {
        i: (on_hand.get(i) or ZERO)
           - pending.get((i, warehouse_id), ZERO)
           - short.get((i, warehouse_id), (ZERO, ZERO))[0]
        for i in item_ids
    }


class PosItemLookupView(APIView):
    def get(self, request):
        search = (request.GET.get('search') or '').strip()
        code = (request.GET.get('code') or '').strip()

        warehouse = None
        raw_wh = request.GET.get('warehouse_id')
        if raw_wh:
            try:
                # A till still set to a merged warehouse (Farmasi) is served
                # from the one that now holds its stock.
                warehouse = Warehouse.objects.get(pk=int(raw_wh)).resolve()
            except (ValueError, Warehouse.DoesNotExist):
                return Response({'warehouse_id': f'Gudang {raw_wh} tidak ditemukan.'},
                                status=status.HTTP_400_BAD_REQUEST)
            if not warehouse.is_active:
                return Response({'warehouse_id': f'Gudang {warehouse.name} tidak aktif.'},
                                status=status.HTTP_400_BAD_REQUEST)

        qs = InventoryItem.objects.filter(is_active=True)
        if code or search:
            needle = code or search
            qs = (qs.filter(code__iexact=code) if code
                  else qs.filter(Q(code__icontains=search) | Q(name__icontains=search)))
            # An exact code first, so a scan of "KIL M" is not buried under "KIL M2".
            # Case-sensitive exact before case-insensitive: codes differ by case
            # alone (BOTOX Rp 1.500.000, Botox Rp 750.000), and tills take the
            # first row whose code matches ignoring case.
            qs = qs.annotate(_exact=Case(When(code=needle, then=Value(0)),
                                         When(code__iexact=needle, then=Value(1)),
                                         default=Value(2), output_field=IntegerField())
                             ).order_by('_exact', 'name')[:MAX_SEARCH_RESULTS]
        else:
            qs = qs.order_by('name')
        items = list(qs)

        free = {}
        if warehouse is not None:
            free = free_quantities(warehouse.id, [i.id for i in items if not i.is_service])

        rows = []
        for item in items:
            if item.is_service:
                available, sellable = None, True
            elif warehouse is None:
                available, sellable = None, False
            else:
                available = free.get(item.id, ZERO)
                sellable = available > 0
            rows.append({
                'id': item.id,
                'code': item.code,
                'name': item.name,
                'selling_price': str(item.selling_price),
                'unit_small': item.unit_small,
                'unit_medium': item.unit_medium or '',
                'unit_medium_qty': item.unit_medium_qty,
                'unit_large': item.unit_large or '',
                'unit_large_qty': item.unit_large_qty,
                'category': item.category or '',
                'legal_code': item.legal_code,
                'is_service': item.is_service,
                'is_active': item.is_active,
                'available_quantity': None if available is None else float(max(available, Decimal('0'))),
                'sellable': sellable,
            })
        return Response({
            'warehouse_id': warehouse.id if warehouse else None,
            'warehouse_name': warehouse.name if warehouse else None,
            'items': rows,
        })

"""Server side of Medya-Cashier's "Cocokkan ke Server" (ItemReconcileService).

The cashier reads the whole catalogue through the sync endpoint, creates
local-only products with POST /api/inventory/items/, and — only when the
cashier ticks the box — pushes name/price/units with a partial PUT. These tests
pin the exact bodies ApiService.ItemBody sends.
"""
from decimal import Decimal

import pytest

from managementsys.models import InventoryItem

from .factories import InventoryItemFactory

pytestmark = pytest.mark.django_db


def _cashier_create_body(**over):
    # Mirrors ApiService.ItemBody: unit_large/category are '' never null,
    # quantities may be null, price is a 2-dp invariant string.
    body = {
        "code": "LOKAL-001",
        "name": "Serum Lokal",
        "selling_price": "125000.00",
        "unit_small": "btl",
        "unit_medium": "",
        "unit_medium_qty": None,
        "unit_large": "",
        "unit_large_qty": None,
        "category": "",
        "legal_code": None,
        "is_active": True,
    }
    body.update(over)
    return body


def test_sync_endpoint_returns_inactive_and_service_items(auth_api):
    """The reconciler matches against the WHOLE catalogue; a missing inactive or
    service item would be offered for re-creation as a duplicate code."""
    InventoryItemFactory(code="AKTIF")
    InventoryItemFactory(code="NONAKTIF", is_active=False)
    InventoryItemFactory(code="JASA", is_service=True)

    resp = auth_api.get("/api/inventory/sync/items/?page=1&page_size=1000")

    assert resp.status_code == 200
    codes = {i["code"] for i in resp.data["items"]}
    assert {"AKTIF", "NONAKTIF", "JASA"} <= codes
    assert resp.data["has_more"] is False


def test_create_with_cashier_body_returns_id(auth_api):
    resp = auth_api.post("/api/inventory/items/", _cashier_create_body(), format="json")

    assert resp.status_code == 201, resp.data
    item = InventoryItem.objects.get(pk=resp.data["id"])
    assert item.code == "LOKAL-001"
    assert item.selling_price == Decimal("125000.00")
    assert item.unit_large == "" and item.category == ""
    assert item.is_service is False


def test_create_existing_code_is_refused(auth_api):
    """Creating is only offered for codes the server lacks; if one slips through
    (created elsewhere meanwhile) the server must refuse, not duplicate."""
    InventoryItemFactory(code="LOKAL-001")
    resp = auth_api.post("/api/inventory/items/", _cashier_create_body(), format="json")

    assert resp.status_code == 400
    assert "code" in resp.data
    assert InventoryItem.objects.filter(code="LOKAL-001").count() == 1


def test_create_without_unit_is_refused(auth_api):
    resp = auth_api.post("/api/inventory/items/", _cashier_create_body(unit_small=""), format="json")
    assert resp.status_code == 400
    assert "unit_small" in resp.data


def test_partial_push_changes_only_sent_fields(auth_api):
    item = InventoryItemFactory(code="PUSH", name="Lama", selling_price=10000,
                                category="Skincare", legal_code="BPOM-1", is_active=True)
    # UpdateServerItemAsync strips code, is_active, category and legal_code.
    body = _cashier_create_body(name="Baru", selling_price="15000.00", unit_small="pcs")
    for k in ("code", "is_active", "category", "legal_code"):
        body.pop(k)

    resp = auth_api.put(f"/api/inventory/items/{item.id}/", body, format="json")

    assert resp.status_code == 200, resp.data
    item.refresh_from_db()
    assert item.name == "Baru"
    assert item.selling_price == Decimal("15000.00")
    assert item.code == "PUSH"
    assert item.category == "Skincare"
    assert item.legal_code == "BPOM-1"
    assert item.is_active is True


def test_push_to_service_item_is_refused(auth_api):
    """The cashier never offers this, but if it did the server must say no."""
    svc = InventoryItemFactory(code="SVC", is_service=True)
    resp = auth_api.put(f"/api/inventory/items/{svc.id}/", {"name": "x"}, format="json")
    assert resp.status_code == 400

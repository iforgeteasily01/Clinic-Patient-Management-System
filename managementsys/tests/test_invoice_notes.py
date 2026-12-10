"""The till's "Keterangan" (Invoice.notes) end to end.

Medya-Cashier sends it as `notes` on create and, since 2026-12-10, on edit. The
edit endpoint used to drop it silently, so a note corrected on the till never
reached the server. It is free text with no accounting effect: an edit that
only touches it must not move stock or rebuild lines.
"""

import pytest
from django.urls import reverse

from managementsys.models import AuditLog, InventoryBatch, Invoice


def _create(auth_api, stock, gl_accounts, notes):
    res = auth_api.post(reverse("invoice-create"), {
        "warehouse_id": stock["warehouse"].id,
        "payment_method_id": gl_accounts["cash_method"].id,
        "grand_total": 10000,
        "notes": notes,
        "items": [{"item_id": stock["item"].id, "price": 10000, "quantity": 1}],
    }, format="json")
    assert res.status_code in (200, 201), res.content
    return Invoice.objects.latest("id")


@pytest.mark.django_db
class TestInvoiceNotes:
    def test_create_stores_notes_and_read_returns_them(self, auth_api, stock, gl_accounts):
        inv = _create(auth_api, stock, gl_accounts, "Titip obat untuk ibu")
        assert inv.notes == "Titip obat untuk ibu"

        detail = auth_api.get(reverse("invoice-detail", args=[inv.pk])).json()
        assert detail["notes"] == "Titip obat untuk ibu"

    def test_edit_changes_notes_without_touching_stock(self, auth_api, stock, gl_accounts):
        inv = _create(auth_api, stock, gl_accounts, "lama")
        on_hand = InventoryBatch.objects.get(pk=stock["batch"].pk).quantity_remaining
        line_ids = list(inv.items.values_list("id", flat=True))

        res = auth_api.patch(reverse("invoice-detail", args=[inv.pk]),
                             {"notes": "  baru  "}, format="json")
        assert res.status_code == 200, res.content

        inv.refresh_from_db()
        assert inv.notes == "baru"                       # trimmed
        assert list(inv.items.values_list("id", flat=True)) == line_ids
        assert InventoryBatch.objects.get(pk=stock["batch"].pk).quantity_remaining == on_hand
        # The view's own row — the middleware writes a generic 'http' one beside it.
        log = AuditLog.objects.filter(entity_type="Invoice", entity_id=str(inv.pk), source="app").latest("id")
        assert "notes" in log.description

    def test_absent_notes_are_left_alone_and_blank_clears(self, auth_api, stock, gl_accounts):
        inv = _create(auth_api, stock, gl_accounts, "tetap")
        url = reverse("invoice-detail", args=[inv.pk])

        assert auth_api.patch(url, {"discount": "0.00"}, format="json").status_code == 200
        inv.refresh_from_db()
        assert inv.notes == "tetap"

        assert auth_api.patch(url, {"notes": ""}, format="json").status_code == 200
        inv.refresh_from_db()
        assert inv.notes == ""

    def test_notes_longer_than_the_column_are_refused(self, auth_api, stock, gl_accounts):
        inv = _create(auth_api, stock, gl_accounts, "")
        res = auth_api.patch(reverse("invoice-detail", args=[inv.pk]),
                             {"notes": "x" * 501}, format="json")
        assert res.status_code == 400
        assert "notes" in res.json()

    def test_list_search_finds_by_notes(self, auth_api, stock, gl_accounts):
        inv = _create(auth_api, stock, gl_accounts, "Bayar via transfer kakaknya")
        _create(auth_api, stock, gl_accounts, "lain")

        res = auth_api.get(reverse("invoice-list"), {"q": "KAKAKNYA"})
        assert res.status_code == 200
        assert [r["id"] for r in res.json()["results"]] == [inv.pk]
        assert res.json()["results"][0]["notes"] == "Bayar via transfer kakaknya"


@pytest.mark.django_db
def test_lines_carry_their_unit_for_receipts(auth_api, stock, gl_accounts):
    """A reprint shows "2 btl" like the till did, so each read line names its unit."""
    inv = _create(auth_api, stock, gl_accounts, "")
    line = auth_api.get(reverse("invoice-detail", args=[inv.pk])).json()["items"][0]
    assert line["unit"] == stock["item"].unit_small

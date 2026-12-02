"""POST /api/tickets/ — the contract the Medya-Cashier sync-error report relies on.

The cashier's "Laporkan sebagai Tiket" sends {submitted_by, category, title,
description}. IssueTicketSerializer validates submitted_by (it is a writable FK)
before the view overwrites it with request.user, so a body without it is refused.
"""
import pytest

from managementsys.models import IssueTicket

from .factories import AppUserFactory

pytestmark = pytest.mark.django_db


def _cashier_body(user_id):
    return {
        "submitted_by": user_id,
        "category": "sistem",
        "title": "Error sinkronisasi kasir: 2 masalah (KASIR-01)",
        "description": "── Resync faktur (2) ──\n1. INV/01122026/003\n   HTTP 400: ...",
    }


def test_cashier_payload_creates_ticket(auth_api, auth_user):
    resp = auth_api.post("/api/tickets/", _cashier_body(auth_user.id), format="json")

    assert resp.status_code == 201, resp.data
    assert resp.data["ticket_no"].startswith("TKT-")
    ticket = IssueTicket.objects.get(ticket_no=resp.data["ticket_no"])
    assert ticket.category == "sistem"
    assert ticket.submitted_by_id == auth_user.id
    assert "INV/01122026/003" in ticket.description


def test_submitter_is_the_authenticated_user_not_the_body(auth_api, auth_user):
    other = AppUserFactory()
    resp = auth_api.post("/api/tickets/", _cashier_body(other.id), format="json")

    assert resp.status_code == 201, resp.data
    assert IssueTicket.objects.get(pk=resp.data["id"]).submitted_by_id == auth_user.id


def test_body_without_submitted_by_is_refused(auth_api):
    body = _cashier_body(None)
    del body["submitted_by"]
    resp = auth_api.post("/api/tickets/", body, format="json")

    assert resp.status_code == 400
    assert "submitted_by" in resp.data


def test_unauthenticated_is_refused(api, auth_user):
    resp = api.post("/api/tickets/", _cashier_body(auth_user.id), format="json")
    assert resp.status_code in (401, 403)

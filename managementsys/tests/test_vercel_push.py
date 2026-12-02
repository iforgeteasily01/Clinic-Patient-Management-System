"""What the Vercel dashboard (and the Medya mobile app behind it) is told.

The original post_save signal built the invoice payload before any line or
split tender existed, so the dashboard's top items were always empty and a split
sale was booked entirely under its first method. The push now runs on commit
from the committed rows; these tests pin that, plus edits, voids, iPos imports
and the secret name.
"""
import datetime
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from managementsys import vercel_push
from managementsys.models import ActivePatient, Invoice
from managementsys.views.billing_page import _create_visit_invoice

from .factories import PaymentMethodFactory


@pytest.fixture
def pushed(monkeypatch, settings):
    """Configure a secret and capture events instead of sending them."""
    settings.CPMS_INGEST_SECRET = "test-secret"
    events = []

    def fake_push(event_type, patient_name, patient_no, payload, *, timestamp=None):
        events.append({
            "event_type": event_type, "patient_no": patient_no,
            "payload": payload, "timestamp": timestamp,
        })

    monkeypatch.setattr(vercel_push, "push", fake_push)
    return events


@pytest.fixture
def bank_method(gl_accounts):
    return PaymentMethodFactory(name="Bank BCA", linked_account=gl_accounts["bank"])


def _create(auth_api, stock, extra=None, grand_total=350000):
    payload = {
        "warehouse_id": stock["warehouse"].id,
        "discount": 0, "tax": 0, "additional_charges": 0,
        "grand_total": grand_total,
        "items": [
            {"item_id": stock["item"].id, "price": 50000, "quantity": 1},
            {"item_name": "Light Peel", "price": grand_total - 50000, "quantity": 1},
        ],
    }
    payload.update(extra or {})
    res = auth_api.post(reverse("invoice-create"), payload, format="json")
    assert res.status_code == 201, res.content
    return Invoice.objects.latest("id")


@pytest.mark.django_db
class TestInvoicePush:
    def test_lines_are_in_the_payload(
            self, auth_api, stock, gl_accounts, pushed, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            invoice = _create(auth_api, stock, {"payment_method_id": gl_accounts["cash_method"].id})

        [event] = [e for e in pushed if e["event_type"] == "invoice_completed"]
        p = event["payload"]
        assert p["invoice_number"] == invoice.invoice_number
        assert sorted(i["name"] for i in p["items"]) == sorted([stock["item"].name, "Light Peel"])
        assert p["payments"] == [{"name": "Cash", "amount": str(invoice.grand_total)}]
        assert event["timestamp"] == invoice.datetime

    def test_split_tenders_are_reported_separately(
            self, auth_api, stock, gl_accounts, bank_method, pushed,
            django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            _create(auth_api, stock, {"payments": [
                {"payment_method_id": gl_accounts["cash_method"].id, "amount": 200000},
                {"payment_method_id": bank_method.id, "amount": 150000},
            ]})

        [event] = [e for e in pushed if e["event_type"] == "invoice_completed"]
        assert [(t["name"], Decimal(t["amount"])) for t in event["payload"]["payments"]] == [
            ("Cash", Decimal("200000")), ("Bank BCA", Decimal("150000"))]

    def test_nothing_is_sent_before_commit(self, auth_api, stock, gl_accounts, pushed,
                                           django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            _create(auth_api, stock, {"payment_method_id": gl_accounts["cash_method"].id})
        assert pushed == []
        assert callbacks

    def test_void_sends_a_tombstone(self, auth_api, stock, gl_accounts, pushed,
                                    django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            invoice = _create(auth_api, stock, {"payment_method_id": gl_accounts["cash_method"].id})
        with django_capture_on_commit_callbacks(execute=True):
            res = auth_api.delete(reverse("invoice-detail", args=[invoice.pk]))
        assert res.status_code == 200, res.content
        assert [e["event_type"] for e in pushed] == ["invoice_completed", "invoice_voided"]
        assert pushed[-1]["payload"] == {
            "source_key": f"void:{invoice.invoice_number}",
            "invoice_number": invoice.invoice_number,
        }

    def test_billing_checkout_carries_its_lines(self, gl_accounts, pushed,
                                                django_capture_on_commit_callbacks):
        visit = ActivePatient.objects.create(guest_name="Walk-in", status=5, consult_status=False)
        with django_capture_on_commit_callbacks(execute=True):
            _create_visit_invoice(
                None, visit, [(None, "Facial", Decimal("120000"), None)],
                payment_method=gl_accounts["cash_method"],
                payment_account=gl_accounts["cash"],
            )
        [event] = [e for e in pushed if e["event_type"] == "invoice_completed"]
        assert [i["name"] for i in event["payload"]["items"]] == ["Facial"]


@pytest.mark.django_db
class TestWhatIsNotPushed:
    def _invoice(self, **kw):
        defaults = dict(discount=0, tax=0, additional_charges=0, grand_total=Decimal("1000"))
        defaults.update(kw)
        return Invoice.objects.create(**defaults)

    def test_ipos_import_is_skipped(self, pushed, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            self._invoice(invoice_number="IPOS-123", datetime=timezone.now())
        assert pushed == []

    def test_history_older_than_the_dashboard_keeps_is_skipped(
            self, pushed, django_capture_on_commit_callbacks):
        old = timezone.now() - datetime.timedelta(days=vercel_push.DASHBOARD_RETENTION_DAYS + 1)
        with django_capture_on_commit_callbacks(execute=True):
            self._invoice(datetime=old)
        assert pushed == []

    def test_no_secret_means_no_push(self, pushed, settings, monkeypatch,
                                     django_capture_on_commit_callbacks):
        settings.CPMS_INGEST_SECRET = ""
        monkeypatch.delenv("VERCEL_INGEST_SECRET", raising=False)
        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            self._invoice(datetime=timezone.now())
        assert pushed == [] and callbacks == []


class TestConfig:
    def test_documented_secret_name_is_read(self, settings, monkeypatch):
        monkeypatch.delenv("VERCEL_INGEST_SECRET", raising=False)
        settings.CPMS_INGEST_SECRET = "abc"
        assert vercel_push.ingest_secret() == "abc"

    def test_legacy_secret_name_still_works(self, settings, monkeypatch):
        settings.CPMS_INGEST_SECRET = ""
        monkeypatch.setenv("VERCEL_INGEST_SECRET", "legacy")
        assert vercel_push.ingest_secret() == "legacy"

    def test_url_follows_cpms_vercel_url(self, settings, monkeypatch):
        monkeypatch.delenv("VERCEL_INGEST_URL", raising=False)
        settings.CPMS_VERCEL_URL = "https://example.test/"
        assert vercel_push.ingest_url() == "https://example.test/api/ingest"

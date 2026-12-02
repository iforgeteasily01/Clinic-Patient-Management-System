"""Re-sending a day to the Vercel dashboard (services/vercel_sync.py).

The load-bearing property is that every event carries a stable source_key, so
the dashboard can replace rather than duplicate: a live push and a re-sync of
the same record must produce the same key.
"""
import datetime
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from managementsys import vercel_push
from managementsys.models import ActivePatient, AuditLog, Invoice, Patient, TreatmentSession
from managementsys.services import vercel_sync

from .factories import AppUserFactory


@pytest.fixture
def configured(settings, monkeypatch):
    settings.CPMS_INGEST_SECRET = "test-secret"
    settings.CPMS_VERCEL_URL = "https://dash.test"
    monkeypatch.delenv("VERCEL_INGEST_URL", raising=False)


@pytest.fixture
def sent(monkeypatch):
    """Capture /api/sync calls and answer like the dashboard does."""
    calls = []

    def fake_send_day(day, events, timeout=20):
        calls.append({"day": day, "events": events})
        return True, {
            "written": len(events), "failed": [],
            "summary": {"day": day, "checkins": 0, "treatment_starts": 0,
                        "invoices": 0, "revenue": "0.00", "voids": 0, "keyless_events": 0},
        }

    monkeypatch.setattr(vercel_push, "send_day", fake_send_day)
    return calls


@pytest.fixture
def live(monkeypatch):
    """Capture live pushes from the signals."""
    events = []
    monkeypatch.setattr(
        vercel_push, "push",
        lambda event_type, patient_name, patient_no, payload, *, timestamp=None:
            events.append({"event_type": event_type, "payload": payload}),
    )
    return events


@pytest.fixture
def superuser_api(api):
    user = AppUserFactory(role="superuser")
    user.generate_token()
    api.credentials(HTTP_AUTHORIZATION=f"Bearer {user.auth_token}")
    return api


def _invoice(**kw):
    defaults = dict(discount=0, tax=0, additional_charges=0,
                    grand_total=Decimal("150000"), datetime=timezone.now())
    defaults.update(kw)
    return Invoice.objects.create(**defaults)


def _keys(events):
    return [e["payload"]["source_key"] for e in events]


@pytest.mark.django_db
class TestCollect:
    def test_live_push_and_resync_share_a_key(self, configured, live):
        patient = Patient.objects.create(name="Rina", phone_number="0812")
        visit = ActivePatient.objects.create(patient_no=patient, status=1, consult_status=False)
        session = TreatmentSession.objects.create(active_patient=visit, patient_no=patient)

        data = vercel_sync.collect(vercel_sync.jakarta_today())

        assert _keys(live) == [f"ap:{visit.pk}", f"ts:{session.pk}"]
        assert _keys(data["checkins"]) == [f"ap:{visit.pk}"]
        assert _keys(data["treatments"]) == [f"ts:{session.pk}"]
        assert data["checkins"][0]["patient_no"] == patient.patient_no

    def test_sales_voids_and_skips(self, configured, live):
        kept = _invoice()
        voided = _invoice(is_voided=True, voided_at=timezone.now())
        _invoice(invoice_number="IPOS-9", datetime=timezone.now())

        data = vercel_sync.collect(vercel_sync.jakarta_today())

        assert _keys(data["sales"]) == [f"inv:{kept.invoice_number}"]
        assert _keys(data["voids"]) == [f"void:{voided.invoice_number}"]
        assert data["clinic"]["invoices"] == 1
        assert data["clinic"]["revenue"] == "150000.00"
        assert data["clinic"]["skipped_invoices"] == 2

    def test_void_of_an_earlier_sale_is_sent_on_the_void_day(self, configured, live):
        two_days_ago = timezone.now() - datetime.timedelta(days=2)
        old = _invoice(datetime=two_days_ago, is_voided=True, voided_at=timezone.now())

        data = vercel_sync.collect(vercel_sync.jakarta_today())

        assert _keys(data["voids"]) == [f"void:{old.invoice_number}"]
        assert data["sales"] == []

    def test_days_are_cut_in_jakarta(self, configured, live):
        today = vercel_sync.jakarta_today()
        # 23:30 WIB yesterday is 16:30 UTC yesterday — not today in Jakarta.
        late_yesterday = datetime.datetime.combine(
            today - datetime.timedelta(days=1), datetime.time(23, 30), tzinfo=vercel_sync.JAKARTA)
        _invoice(datetime=late_yesterday)

        assert vercel_sync.collect(today)["sales"] == []
        assert len(vercel_sync.collect(today - datetime.timedelta(days=1))["sales"]) == 1


class TestParseDay:
    def test_blank_is_today(self):
        assert vercel_sync.parse_day("") == vercel_sync.jakarta_today()

    def test_future_and_too_old_are_refused(self):
        today = vercel_sync.jakarta_today()
        with pytest.raises(vercel_sync.SyncDayError):
            vercel_sync.parse_day((today + datetime.timedelta(days=1)).isoformat())
        with pytest.raises(vercel_sync.SyncDayError):
            vercel_sync.parse_day((vercel_sync.oldest_syncable_day() - datetime.timedelta(days=1)).isoformat())
        assert vercel_sync.parse_day(vercel_sync.oldest_syncable_day().isoformat())

    def test_garbage_is_refused(self):
        with pytest.raises(vercel_sync.SyncDayError):
            vercel_sync.parse_day("02-12-2026")


@pytest.mark.django_db
class TestRun:
    def test_chunks_and_totals(self, configured, live, sent):
        for _ in range(5):
            ActivePatient.objects.create(guest_name="Tamu", status=1, consult_status=False)
        _invoice()

        report = vercel_sync.run(vercel_sync.jakarta_today(), chunk_size=2)

        assert [len(c["events"]) for c in sent] == [2, 2, 2]
        assert report["sent"] == report["written"] == 6
        assert report["errors"] == [] and report["failed"] == []
        assert all(e["timestamp"] and e["payload"]["source_key"] for c in sent for e in c["events"])

    def test_empty_day_still_reads_the_dashboard(self, configured, sent):
        report = vercel_sync.run(vercel_sync.jakarta_today())
        assert sent == [{"day": vercel_sync.jakarta_today().isoformat(), "events": []}]
        assert report["dashboard"]["day"] == vercel_sync.jakarta_today().isoformat()

    def test_network_failure_is_reported_not_raised(self, configured, live, monkeypatch):
        ActivePatient.objects.create(guest_name="Tamu", status=1, consult_status=False)
        monkeypatch.setattr(vercel_push, "send_day", lambda day, events, timeout=20: (False, "HTTP 401: no"))

        report = vercel_sync.run(vercel_sync.jakarta_today())

        assert report["written"] == 0
        assert report["errors"] == ["Event 1–1: HTTP 401: no"]

    def test_rejected_events_are_named(self, configured, live, monkeypatch):
        visit = ActivePatient.objects.create(guest_name="Tamu", status=1, consult_status=False)
        monkeypatch.setattr(vercel_push, "send_day", lambda day, events, timeout=20: (
            True, {"written": 0, "failed": [{"index": 0, "error": "Invalid timestamp"}], "summary": None}))

        report = vercel_sync.run(vercel_sync.jakarta_today())

        assert report["failed"] == [{"event": f"checkin ap:{visit.pk}", "error": "Invalid timestamp"}]

    def test_without_a_secret_nothing_is_sent(self, settings, monkeypatch, sent):
        settings.CPMS_INGEST_SECRET = ""
        monkeypatch.delenv("VERCEL_INGEST_SECRET", raising=False)

        report = vercel_sync.run(vercel_sync.jakarta_today())

        assert sent == []
        assert report["errors"] == ["CPMS_INGEST_SECRET belum diatur di server ini."]


@pytest.mark.django_db
class TestEndpoint:
    def test_superuser_only(self, auth_api, configured, sent):
        # auth_api is a cashier.
        assert auth_api.get(reverse("admin-vercel-sync")).status_code == 403
        assert auth_api.post(reverse("admin-vercel-sync"), {}, format="json").status_code == 403
        assert sent == []

    def test_preview_writes_nothing_but_reads_the_dashboard(self, superuser_api, configured, live, sent):
        ActivePatient.objects.create(guest_name="Tamu", status=1, consult_status=False)

        res = superuser_api.get(reverse("admin-vercel-sync"))

        assert res.status_code == 200, res.content
        assert res.data["clinic"]["open_visits"] == 1
        assert res.data["config"] == {"url": "https://dash.test/api/sync", "secret_set": True}
        assert [c["events"] for c in sent] == [[]]

    def test_post_sends_and_audits(self, superuser_api, configured, live, sent):
        ActivePatient.objects.create(guest_name="Tamu", status=1, consult_status=False)

        res = superuser_api.post(reverse("admin-vercel-sync"), {"date": ""}, format="json")

        assert res.status_code == 200, res.content
        assert res.data["written"] == 1
        row = AuditLog.objects.get(action="SYNC", entity_type="VercelDashboard")
        assert row.entity_id == vercel_sync.jakarta_today().isoformat()
        assert "1/1 event" in row.description

    def test_bad_date_is_400(self, superuser_api, configured, sent):
        res = superuser_api.post(reverse("admin-vercel-sync"), {"date": "2999-01-01"}, format="json")
        assert res.status_code == 400
        assert sent == []

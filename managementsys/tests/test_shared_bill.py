"""Shared bills and visit closures (migration 0132).

The bug: a cashier billed two queue patients on one invoice. The till only
remembered the last visit it was given, so the other stayed open and was later
dismissed as "ended early" — and since a visit closes by being deleted, the
Vercel dashboard never heard of it and kept that patient "in treatment" all day.

Pinned here:
* every visit close is recorded (VisitClosure) and pushed as visit_closed;
* one invoice can settle several visits, closing all of them as paid, not
  cancelled, and linking every patient on it;
* each of those patients sees the same invoice in their own history.
"""
from decimal import Decimal

import pytest
from django.urls import reverse

from managementsys import vercel_push
from managementsys.models import (
    ActivePatient, Invoice, InvoicePatient, Patient, PatientCRMProfile, VisitClosure,
)
from managementsys.services import vercel_sync


@pytest.fixture
def pushed(monkeypatch, settings):
    settings.CPMS_INGEST_SECRET = "test-secret"
    events = []

    def fake_push(event_type, patient_name, patient_no, payload, *, timestamp=None):
        events.append({"event_type": event_type, "patient_no": patient_no, "payload": payload})

    monkeypatch.setattr(vercel_push, "push", fake_push)
    return events


def _patient(name):
    return Patient.objects.create(name=name, phone_number="0812")


def _visit(patient=None, guest=None, status=5):
    return ActivePatient.objects.create(
        patient_no=patient, guest_name=guest, status=status, consult_status=False,
    )


def _bill(auth_api, gl_accounts, payer, visit_ids, total=300000):
    payload = {
        "patient_no": payer.patient_no if payer else None,
        "payment_method_id": gl_accounts["cash_method"].id,
        "discount": 0, "tax": 0, "additional_charges": 0,
        "grand_total": total,
        "items": [{"item_name": "Facial", "price": total, "quantity": 1}],
        "active_patient_ids": visit_ids,
    }
    return auth_api.post(reverse("invoice-create"), payload, format="json")


@pytest.mark.django_db
class TestVisitClosure:
    def test_dismissing_a_visit_is_recorded_and_pushed(
            self, auth_api, pushed, django_capture_on_commit_callbacks):
        rina = _patient("Rina")
        visit = _visit(rina, status=4)

        with django_capture_on_commit_callbacks(execute=True):
            res = auth_api.post(
                reverse("activepatient-update-status"),
                {"active_patient_id": visit.pk, "status": 0}, format="json",
            )
        assert res.status_code == 200, res.content

        closure = VisitClosure.objects.get(active_patient_id=visit.pk)
        assert closure.reason == VisitClosure.CANCELLED
        assert closure.patient == rina

        [event] = [e for e in pushed if e["event_type"] == "visit_closed"]
        assert event["patient_no"] == rina.patient_no
        assert event["payload"]["source_key"] == f"close:ap:{visit.pk}"
        assert event["payload"]["active_patient_id"] == visit.pk
        assert event["payload"]["reason"] == "cancelled"

    def test_any_delete_is_recorded_even_unannotated(self, db):
        visit = _visit(guest="Tamu")
        pk = visit.pk
        ActivePatient.objects.filter(pk=pk).delete()
        closure = VisitClosure.objects.get(active_patient_id=pk)
        assert closure.reason == VisitClosure.CLOSED
        assert closure.guest_name == "Tamu"

    def test_treatment_start_names_its_visit(self, pushed):
        from managementsys.models import TreatmentSession
        visit = _visit(_patient("Rina"), status=4)
        session = TreatmentSession.objects.create(active_patient=visit, patient_no=visit.patient_no)
        [event] = [e for e in pushed if e["event_type"] == "in_treatment"]
        assert event["payload"] == {"source_key": f"ts:{session.pk}", "active_patient_id": visit.pk}


@pytest.mark.django_db
class TestSharedBill:
    def test_one_invoice_settles_both_visits(
            self, auth_api, gl_accounts, pushed, django_capture_on_commit_callbacks):
        ani, budi = _patient("Ani"), _patient("Budi")
        va, vb = _visit(ani), _visit(budi, status=4)

        with django_capture_on_commit_callbacks(execute=True):
            res = _bill(auth_api, gl_accounts, ani, [va.pk, vb.pk])
        assert res.status_code == 201, res.content
        invoice = Invoice.objects.get(invoice_number=res.json()["invoice_number"])

        # Both visits are gone, and neither was "cancelled".
        assert not ActivePatient.objects.filter(pk__in=[va.pk, vb.pk]).exists()
        reasons = dict(VisitClosure.objects.values_list("active_patient_id", "reason"))
        assert reasons == {va.pk: VisitClosure.PAID, vb.pk: VisitClosure.SHARED_BILL}
        assert set(VisitClosure.objects.values_list("invoice_id", flat=True)) == {invoice.pk}

        # The payer is unchanged; Budi is linked, Ani is not repeated.
        assert invoice.patient_no == ani
        assert list(InvoicePatient.objects.values_list("patient_id", "active_patient_id")) == [
            (budi.patient_no, vb.pk)]
        assert res.json()["shared_patients"] == [{"patient_no": budi.patient_no, "name": "Budi"}]

        # The dashboard hears both closures and sees both patients on the sale.
        closed = sorted(e["payload"]["active_patient_id"] for e in pushed
                        if e["event_type"] == "visit_closed")
        assert closed == sorted([va.pk, vb.pk])
        [sale] = [e for e in pushed if e["event_type"] == "invoice_completed"]
        assert sale["payload"]["patient_nos"] == [ani.patient_no, budi.patient_no]

    def test_a_visit_already_closed_refuses_the_sale(self, auth_api, gl_accounts):
        ani = _patient("Ani")
        va = _visit(ani)
        gone = _visit(_patient("Budi"))
        gone_pk = gone.pk
        gone.delete()

        res = _bill(auth_api, gl_accounts, ani, [va.pk, gone_pk])

        assert res.status_code == 400
        assert "active_patient_ids" in res.json()
        assert not Invoice.objects.exists()
        assert ActivePatient.objects.filter(pk=va.pk).exists()

    def test_guest_on_a_shared_bill(self, auth_api, gl_accounts):
        ani = _patient("Ani")
        va, guest = _visit(ani), _visit(guest="Tamu")
        res = _bill(auth_api, gl_accounts, ani, [va.pk, guest.pk])
        assert res.status_code == 201, res.content
        assert not InvoicePatient.objects.exists()  # a guest has no record to link
        assert VisitClosure.objects.get(active_patient_id=guest.pk).reason == VisitClosure.SHARED_BILL

    def test_a_single_visit_is_paid(self, auth_api, gl_accounts):
        budi = _patient("Budi")
        vb = _visit(budi)
        # Paid on a bill with no payer named: still the visit's own payment.
        res = _bill(auth_api, gl_accounts, None, [vb.pk])
        assert res.status_code == 201, res.content
        assert VisitClosure.objects.get(active_patient_id=vb.pk).reason == VisitClosure.PAID
        assert InvoicePatient.objects.get().patient == budi

    def test_without_visit_ids_the_queue_is_untouched(self, auth_api, gl_accounts):
        ani = _patient("Ani")
        va = _visit(ani)
        res = _bill(auth_api, gl_accounts, ani, [])
        assert res.status_code == 201, res.content
        assert ActivePatient.objects.filter(pk=va.pk).exists()


@pytest.mark.django_db
class TestHistory:
    @pytest.fixture
    def shared(self, auth_api, gl_accounts):
        ani, budi = _patient("Ani"), _patient("Budi")
        res = _bill(auth_api, gl_accounts, ani, [_visit(ani).pk, _visit(budi).pk])
        assert res.status_code == 201, res.content
        return ani, budi, res.json()["invoice_number"]

    def test_both_patients_see_the_same_invoice(self, auth_api, shared):
        ani, budi, number = shared
        for patient in (ani, budi):
            res = auth_api.get(reverse("invoice-list"), {"patient_no": patient.patient_no})
            assert res.status_code == 200
            assert [r["invoice_number"] for r in res.json()["results"]] == [number]

    def test_patient_filter_is_exact_and_does_not_repeat_rows(self, auth_api, gl_accounts, shared):
        ani, budi, number = shared
        other = _patient("Cici")
        res = auth_api.get(reverse("invoice-list"), {"patient_no": other.patient_no})
        assert res.json()["count"] == 0
        res = auth_api.get(reverse("invoice-list"), {"q": "Budi"})
        assert [r["invoice_number"] for r in res.json()["results"]] == [number]

    def test_crm_counts_the_visit_but_not_the_money(self, shared):
        ani, budi, _ = shared
        a = PatientCRMProfile.objects.get(patient_no=ani)
        b = PatientCRMProfile.objects.get(patient_no=budi)
        assert (a.total_visits, a.total_spend) == (1, Decimal("300000"))
        assert (b.total_visits, b.total_spend) == (1, Decimal("0"))
        assert b.last_visit_date is not None

    def test_void_takes_the_visit_back_from_everyone(self, auth_api, shared):
        ani, budi, number = shared
        invoice = Invoice.objects.get(invoice_number=number)
        res = auth_api.delete(reverse("invoice-detail", args=[invoice.pk]))
        assert res.status_code in (200, 204), res.content
        assert PatientCRMProfile.objects.get(patient_no=budi).total_visits == 0

    def test_payer_moved_onto_a_linked_patient_is_not_listed_twice(self, auth_api, shared):
        ani, budi, number = shared
        invoice = Invoice.objects.get(invoice_number=number)
        res = auth_api.patch(reverse("invoice-detail", args=[invoice.pk]),
                             {"patient_no": budi.patient_no}, format="json")
        assert res.status_code == 200, res.content
        assert not InvoicePatient.objects.filter(invoice=invoice).exists()


@pytest.mark.django_db
class TestResync:
    def test_closures_and_closed_checkins_are_rebuilt(self, settings):
        settings.CPMS_INGEST_SECRET = ""
        rina = _patient("Rina")
        visit = _visit(rina, status=4)
        pk = visit.pk
        visit.delete()

        data = vercel_sync.collect(vercel_sync.jakarta_today())

        assert [e["payload"]["source_key"] for e in data["closures"]] == [f"close:ap:{pk}"]
        assert f"ap:{pk}" in [e["payload"]["source_key"] for e in data["checkins"]]
        assert data["clinic"]["visit_closures"] == 1

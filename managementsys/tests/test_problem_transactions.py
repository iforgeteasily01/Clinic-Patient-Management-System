"""Transaksi Bermasalah: till sales handed to the server to be fixed (migration 0133).

The load-bearing properties:
- an upload is stored whatever is wrong with it, and is not a sale;
- the same till + number never makes a second entry;
- resolve books the sale through the ordinary create path, dated at the sale;
- a sale already on the server is never booked twice — same till number and
  time is refused outright, same time + patient/total needs a confirmation.
"""
import datetime
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from managementsys.models import (
    AuditLog, InventoryBatch, Invoice, Patient, ProblemTransaction,
)

from .factories import AppUserFactory

SALE_AT = timezone.now().replace(microsecond=0) - datetime.timedelta(hours=3)
NUMBER = 'INV/15122026/007'


def _upload_body(stock, gl_accounts, *, patient_no='X999999', code=None, qty=2, price=10000,
                 number=NUMBER, machine='KASIR-1', total=None, items=None):
    total = qty * price if total is None else total
    return {
        'till_invoice_number': number,
        'till_machine': machine,
        'app_version': '1.0.35.0',
        'sale_datetime': SALE_AT.isoformat(),
        'patient_no': patient_no,
        'grand_total': total,
        'invoice': {
            'warehouse_id': stock['warehouse'].id,
            'payment_method_id': gl_accounts['cash_method'].id,
            'payment_method': 'Cash',
            'discount': 0, 'tax': 0, 'additional_charges': 0,
            'grand_total': total,
            'notes': 'dari kasir',
            'created_offline': True,
            'items': items if items is not None else [{
                'item_code': code or stock['item'].code,
                'item_name': 'Barang till', 'quantity': qty, 'price': price, 'discount_pct': 0,
            }],
            'payments': [],
        },
        'problems': ['Dibuat dalam mode offline'],
    }


def _resolve_body(stock, gl_accounts, patient, *, qty=2, price=10000, confirm=False):
    return {
        'invoice': {
            'patient_no': patient.patient_no,
            'warehouse_id': stock['warehouse'].id,
            'payment_method_id': gl_accounts['cash_method'].id,
            'discount': 0, 'tax': 0, 'additional_charges': 0,
            'grand_total': qty * price,
            'notes': 'diperbaiki',
            'items': [{'item_id': stock['item'].id, 'item_name': '', 'quantity': qty,
                       'price': price, 'discount_pct': 0}],
        },
        'confirm_not_duplicate': confirm,
    }


@pytest.fixture
def patient(db):
    return Patient.objects.create(name='Ana', phone_number='0812')


def _upload(api, body):
    res = api.post(reverse('problem-transactions'), body, format='json')
    assert res.status_code in (200, 201), res.content
    return res.json()


def _existing_invoice(stock, gl_accounts, patient, *, at, total=Decimal('20000'), till_number=''):
    return Invoice.objects.create(
        datetime=at, patient_no=patient, grand_total=total,
        payment_method=gl_accounts['cash_method'], warehouse=stock['warehouse'],
        till_invoice_number=till_number,
    )


@pytest.mark.django_db
class TestUpload:
    def test_a_broken_sale_is_stored_and_is_not_a_sale(self, auth_api, stock, gl_accounts):
        body = _upload_body(stock, gl_accounts, patient_no='r00235', code='NOPE')
        data = _upload(auth_api, body)

        assert data['created'] is True
        assert data['status'] == 'open'
        assert data['line_count'] == 1
        entry = ProblemTransaction.objects.get()
        assert entry.till_invoice_number == NUMBER
        assert entry.sale_datetime == SALE_AT
        assert entry.till_problems == ['Dibuat dalam mode offline']
        # Not a sale: no invoice, stock untouched.
        assert Invoice.objects.count() == 0
        assert InventoryBatch.objects.get(pk=stock['batch'].pk).quantity_remaining == Decimal('100')

    def test_same_till_and_number_updates_the_open_entry(self, auth_api, stock, gl_accounts):
        _upload(auth_api, _upload_body(stock, gl_accounts, qty=1))
        data = _upload(auth_api, _upload_body(stock, gl_accounts, qty=3))

        assert data['created'] is False
        entry = ProblemTransaction.objects.get()
        assert entry.upload_count == 2
        assert entry.payload['items'][0]['quantity'] == 3

    def test_same_number_from_another_till_is_its_own_entry(self, auth_api, stock, gl_accounts):
        _upload(auth_api, _upload_body(stock, gl_accounts, machine='KASIR-1'))
        _upload(auth_api, _upload_body(stock, gl_accounts, machine='KASIR-2'))
        assert ProblemTransaction.objects.count() == 2

    def test_a_settled_entry_is_returned_unchanged(self, auth_api, stock, gl_accounts):
        _upload(auth_api, _upload_body(stock, gl_accounts))
        entry = ProblemTransaction.objects.get()
        auth_api.post(reverse('problem-transaction-reject', args=[entry.pk]),
                      {'reason': 'transaksi uji'}, format='json')

        data = _upload(auth_api, _upload_body(stock, gl_accounts, qty=5))
        assert data['status'] == 'rejected'
        entry.refresh_from_db()
        assert entry.upload_count == 1
        assert entry.payload['items'][0]['quantity'] == 2

    def test_number_and_moment_of_sale_are_required(self, auth_api, stock, gl_accounts):
        body = _upload_body(stock, gl_accounts)
        body['sale_datetime'] = 'kemarin'
        res = auth_api.post(reverse('problem-transactions'), body, format='json')
        assert res.status_code == 400
        assert 'sale_datetime' in res.json()

    @pytest.mark.parametrize('role', ['doctor', 'beautician'])
    def test_other_roles_are_refused(self, api, stock, gl_accounts, role):
        user = AppUserFactory(role=role)
        user.generate_token()
        api.credentials(HTTP_AUTHORIZATION=f'Bearer {user.auth_token}')
        res = api.post(reverse('problem-transactions'), _upload_body(stock, gl_accounts), format='json')
        assert res.status_code == 403
        assert api.get(reverse('problem-transactions')).status_code == 403

    @pytest.mark.parametrize('role', ['cashier', 'manager', 'superuser'])
    def test_cashier_manager_and_superuser_may_use_it(self, api, stock, gl_accounts, role):
        user = AppUserFactory(role=role)
        user.generate_token()
        api.credentials(HTTP_AUTHORIZATION=f'Bearer {user.auth_token}')
        _upload(api, _upload_body(stock, gl_accounts))
        res = api.get(reverse('problem-transactions'))
        assert res.status_code == 200
        assert res.json()['counts']['open'] == 1


@pytest.mark.django_db
class TestDiagnosis:
    def test_draft_resolves_codes_and_names_the_problems(self, auth_api, stock, gl_accounts):
        body = _upload_body(stock, gl_accounts, patient_no='NOBODY', items=[
            {'item_code': stock['item'].code.lower(), 'item_name': 'x', 'quantity': 1,
             'price': 10000, 'discount_pct': 0},
            {'item_code': 'GONE', 'item_name': 'Barang hilang', 'quantity': 1,
             'price': 10000, 'discount_pct': 0},
        ])
        entry_id = _upload(auth_api, body)['id']
        data = auth_api.get(reverse('problem-transaction-detail', args=[entry_id])).json()

        known, unknown = data['draft']['items']
        assert known['item_id'] == stock['item'].id           # case-insensitive code
        assert known['problem'] is None
        assert unknown['item_id'] is None
        assert unknown['problem'] == 'Kode item tidak ada di server'
        assert any('NOBODY' in p for p in data['problems'])
        assert any('GONE' in p for p in data['problems'])

    def test_too_little_stock_is_a_problem(self, auth_api, stock, gl_accounts):
        entry_id = _upload(auth_api, _upload_body(stock, gl_accounts, qty=150))['id']
        data = auth_api.get(reverse('problem-transaction-detail', args=[entry_id])).json()
        assert data['draft']['items'][0]['problem'].startswith('Stok tersedia')
        assert any('dibutuhkan 150' in p for p in data['problems'])

    def test_patient_number_in_the_wrong_case_is_read_as_the_patient(
            self, auth_api, stock, gl_accounts, patient):
        entry_id = _upload(auth_api, _upload_body(
            stock, gl_accounts, patient_no=patient.patient_no.lower()))['id']
        data = auth_api.get(reverse('problem-transaction-detail', args=[entry_id])).json()
        assert data['draft']['patient_no'] == patient.patient_no
        assert data['draft']['patient_found'] is True
        assert data['draft']['notices']


@pytest.mark.django_db
class TestResolve:
    def test_creates_the_sale_dated_at_the_moment_of_sale(
            self, auth_api, stock, gl_accounts, patient):
        entry_id = _upload(auth_api, _upload_body(stock, gl_accounts))['id']
        res = auth_api.post(reverse('problem-transaction-resolve', args=[entry_id]),
                            _resolve_body(stock, gl_accounts, patient), format='json')
        assert res.status_code == 201, res.content

        inv = Invoice.objects.get()
        assert inv.datetime == SALE_AT
        assert inv.till_invoice_number == NUMBER
        assert inv.patient_no == patient
        assert inv.stock_moved_at is not None
        assert InventoryBatch.objects.get(pk=stock['batch'].pk).quantity_remaining == Decimal('98')

        entry = ProblemTransaction.objects.get()
        assert entry.status == 'resolved'
        assert entry.resolution == 'created'
        assert entry.invoice == inv
        assert AuditLog.objects.filter(entity_type='ProblemTransaction', action='RESOLVE').exists()

    def test_twice_is_refused(self, auth_api, stock, gl_accounts, patient):
        entry_id = _upload(auth_api, _upload_body(stock, gl_accounts))['id']
        url = reverse('problem-transaction-resolve', args=[entry_id])
        assert auth_api.post(url, _resolve_body(stock, gl_accounts, patient), format='json').status_code == 201
        res = auth_api.post(url, _resolve_body(stock, gl_accounts, patient), format='json')
        assert res.status_code == 409
        assert Invoice.objects.count() == 1

    def test_a_refusal_by_the_sale_rules_leaves_the_entry_open(
            self, auth_api, stock, gl_accounts, patient):
        entry_id = _upload(auth_api, _upload_body(stock, gl_accounts))['id']
        body = _resolve_body(stock, gl_accounts, patient)
        body['invoice']['patient_no'] = 'NOBODY'
        res = auth_api.post(reverse('problem-transaction-resolve', args=[entry_id]), body, format='json')

        assert res.status_code == 400
        assert 'patient_no' in res.json()
        assert Invoice.objects.count() == 0
        assert ProblemTransaction.objects.get().status == 'open'

    def test_an_unlinked_line_is_refused(self, auth_api, stock, gl_accounts, patient):
        entry_id = _upload(auth_api, _upload_body(stock, gl_accounts))['id']
        body = _resolve_body(stock, gl_accounts, patient)
        body['invoice']['items'][0]['item_id'] = None
        body['invoice']['items'][0]['item_name'] = 'teks bebas'
        res = auth_api.post(reverse('problem-transaction-resolve', args=[entry_id]), body, format='json')
        assert res.status_code == 400
        assert 'Baris 1' in res.json()['items']

    def test_the_datetime_and_till_number_cannot_be_overridden(
            self, auth_api, stock, gl_accounts, patient):
        entry_id = _upload(auth_api, _upload_body(stock, gl_accounts))['id']
        body = _resolve_body(stock, gl_accounts, patient)
        body['invoice']['datetime'] = timezone.now().isoformat()
        body['invoice']['till_invoice_number'] = 'LAIN'
        auth_api.post(reverse('problem-transaction-resolve', args=[entry_id]), body, format='json')
        inv = Invoice.objects.get()
        assert inv.datetime == SALE_AT
        assert inv.till_invoice_number == NUMBER


@pytest.mark.django_db
class TestDuplicates:
    def test_same_till_number_and_time_is_the_same_sale(self, auth_api, stock, gl_accounts, patient):
        existing = _existing_invoice(stock, gl_accounts, patient,
                                     at=SALE_AT + datetime.timedelta(seconds=40), till_number=NUMBER)
        entry_id = _upload(auth_api, _upload_body(stock, gl_accounts))['id']

        detail = auth_api.get(reverse('problem-transaction-detail', args=[entry_id])).json()
        assert detail['duplicates'][0]['id'] == existing.id
        assert detail['duplicates'][0]['same_sale'] is True

        body = _resolve_body(stock, gl_accounts, patient, confirm=True)
        res = auth_api.post(reverse('problem-transaction-resolve', args=[entry_id]), body, format='json')
        # Refused even when confirmed: it is the same sale.
        assert res.status_code == 409
        assert existing.invoice_number in res.json()['error']
        assert Invoice.objects.count() == 1

        res = auth_api.post(reverse('problem-transaction-link', args=[entry_id]),
                            {'invoice_id': existing.id}, format='json')
        assert res.status_code == 200
        entry = ProblemTransaction.objects.get()
        assert (entry.status, entry.resolution, entry.invoice) == ('resolved', 'existing', existing)

    def test_same_total_within_five_minutes_needs_confirmation(
            self, auth_api, stock, gl_accounts, patient):
        other = Patient.objects.create(name='Budi')
        _existing_invoice(stock, gl_accounts, other, at=SALE_AT + datetime.timedelta(minutes=4))
        entry_id = _upload(auth_api, _upload_body(stock, gl_accounts))['id']
        url = reverse('problem-transaction-resolve', args=[entry_id])

        res = auth_api.post(url, _resolve_body(stock, gl_accounts, patient), format='json')
        assert res.status_code == 409
        assert res.json()['needs_confirmation'] is True
        assert res.json()['duplicates'][0]['reasons'] == ['Total sama, selisih 4 menit']

        res = auth_api.post(url, _resolve_body(stock, gl_accounts, patient, confirm=True), format='json')
        assert res.status_code == 201, res.content
        assert Invoice.objects.count() == 2

    def test_same_patient_within_five_minutes_is_a_candidate(
            self, auth_api, stock, gl_accounts, patient):
        _existing_invoice(stock, gl_accounts, patient, at=SALE_AT - datetime.timedelta(minutes=2),
                          total=Decimal('777'))
        entry_id = _upload(auth_api, _upload_body(stock, gl_accounts, patient_no=patient.patient_no))['id']
        dups = auth_api.get(reverse('problem-transaction-detail', args=[entry_id])).json()['duplicates']
        assert dups[0]['reasons'] == ['Pasien sama, selisih 2 menit']

    def test_time_alone_is_not_a_duplicate(self, auth_api, stock, gl_accounts, patient):
        # Sales are keyed in bursts: a neighbour minutes away with another
        # patient and another total is an ordinary, different sale.
        other = Patient.objects.create(name='Budi')
        _existing_invoice(stock, gl_accounts, other, at=SALE_AT + datetime.timedelta(minutes=1),
                          total=Decimal('55555'))
        entry_id = _upload(auth_api, _upload_body(stock, gl_accounts))['id']
        assert auth_api.get(reverse('problem-transaction-detail', args=[entry_id])).json()['duplicates'] == []
        res = auth_api.post(reverse('problem-transaction-resolve', args=[entry_id]),
                            _resolve_body(stock, gl_accounts, patient), format='json')
        assert res.status_code == 201, res.content

    def test_same_total_outside_the_window_is_not_a_duplicate(
            self, auth_api, stock, gl_accounts, patient):
        _existing_invoice(stock, gl_accounts, patient, at=SALE_AT + datetime.timedelta(minutes=6))
        entry_id = _upload(auth_api, _upload_body(stock, gl_accounts))['id']
        assert auth_api.get(reverse('problem-transaction-detail', args=[entry_id])).json()['duplicates'] == []

    def test_same_till_number_on_another_time_needs_confirmation(
            self, auth_api, stock, gl_accounts, patient):
        # Two tills number their days independently: same number, other time.
        other = Patient.objects.create(name='Budi')
        _existing_invoice(stock, gl_accounts, other, at=SALE_AT + datetime.timedelta(hours=2),
                          total=Decimal('1'), till_number=NUMBER)
        entry_id = _upload(auth_api, _upload_body(stock, gl_accounts))['id']
        url = reverse('problem-transaction-resolve', args=[entry_id])
        res = auth_api.post(url, _resolve_body(stock, gl_accounts, patient), format='json')
        assert res.status_code == 409
        assert res.json()['duplicates'][0]['reasons'] == ['Nomor kasir sama']
        assert auth_api.post(url, _resolve_body(stock, gl_accounts, patient, confirm=True),
                             format='json').status_code == 201

    def test_voided_invoices_are_not_candidates(self, auth_api, stock, gl_accounts, patient):
        inv = _existing_invoice(stock, gl_accounts, patient, at=SALE_AT, till_number=NUMBER)
        inv.is_voided = True
        inv.save(update_fields=['is_voided'])
        entry_id = _upload(auth_api, _upload_body(stock, gl_accounts))['id']
        assert auth_api.get(reverse('problem-transaction-detail', args=[entry_id])).json()['duplicates'] == []


@pytest.mark.django_db
class TestRejectAndStatus:
    def test_reject_needs_a_reason(self, auth_api, stock, gl_accounts):
        entry_id = _upload(auth_api, _upload_body(stock, gl_accounts))['id']
        url = reverse('problem-transaction-reject', args=[entry_id])
        assert auth_api.post(url, {'reason': '  '}, format='json').status_code == 400
        res = auth_api.post(url, {'reason': 'transaksi uji'}, format='json')
        assert res.status_code == 200
        assert res.json()['status'] == 'rejected'
        assert res.json()['resolution_note'] == 'transaksi uji'

    def test_the_till_reads_back_what_became_of_its_sales(self, auth_api, stock, gl_accounts, patient):
        a = _upload(auth_api, _upload_body(stock, gl_accounts, number='INV/15122026/001'))['id']
        _upload(auth_api, _upload_body(stock, gl_accounts, number='INV/15122026/002'))
        _upload(auth_api, _upload_body(stock, gl_accounts, number='INV/15122026/003', machine='LAIN'))
        auth_api.post(reverse('problem-transaction-resolve', args=[a]),
                      _resolve_body(stock, gl_accounts, patient), format='json')

        res = auth_api.get(reverse('problem-transactions-status'), {
            'machine': 'KASIR-1', 'numbers': 'INV/15122026/001,INV/15122026/002,INV/15122026/003'})
        rows = {r['till_invoice_number']: r for r in res.json()}
        assert set(rows) == {'INV/15122026/001', 'INV/15122026/002'}
        assert rows['INV/15122026/001']['status'] == 'resolved'
        assert rows['INV/15122026/001']['invoice_number'] == Invoice.objects.get().invoice_number
        assert rows['INV/15122026/002']['status'] == 'open'


@pytest.mark.django_db
def test_invoice_create_keeps_the_till_number(auth_api, stock, gl_accounts):
    res = auth_api.post(reverse('invoice-create'), {
        'warehouse_id': stock['warehouse'].id,
        'payment_method_id': gl_accounts['cash_method'].id,
        'grand_total': 10000,
        'till_invoice_number': NUMBER,
        'items': [{'item_id': stock['item'].id, 'price': 10000, 'quantity': 1}],
    }, format='json')
    assert res.status_code == 201, res.content
    assert res.json()['till_invoice_number'] == NUMBER
    assert Invoice.objects.get().till_invoice_number == NUMBER

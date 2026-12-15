"""reconcile_ipos_sales: CPMS sales brought in line with an iPos backup.

The matcher is pure, so most cases are built from plain dataclasses. The last
class runs a plan through the real void / edit / create paths.
"""
import datetime as dt
from decimal import Decimal

import pytest

from managementsys.models import AuditLog, Invoice, InvoiceItem
from managementsys.services import ipos_reconciliation as rec

from .factories import (
    AppUserFactory, BranchFactory, InventoryBatchFactory, InventoryItemFactory,
    PaymentMethodFactory, WarehouseFactory,
)

J = rec.JAKARTA
SINCE = dt.date(2026, 1, 1)


def at(day, hour=10):
    return dt.datetime(2026, 6, 1, hour, tzinfo=J) + dt.timedelta(days=day - 1)


_ids = iter(range(1, 10_000))


def cp(no, day, pat, amt, hour=10):
    return rec.CpmsInvoice(id=next(_ids), no=no, t=at(day, hour), pat=pat, amt=Decimal(amt))


def ip(no, day, pat, amt, hour=10):
    return rec.IposSale(no=no, t=at(day, hour), pat=pat, amt=Decimal(amt))


def plan_for(ipos, cpms):
    # A late iPos sale fixes the cutoff after every case's dates.
    return rec.build_plan(ipos + [ip('LAST', 60, 'ZZZ', 1)], cpms, since=SINCE)


def voids(plan):
    return {(c.no, reason) for c, reason in plan.voids}


class TestMatching:
    def test_exact_match_needs_nothing(self):
        p = plan_for([ip('1/KSR', 1, 'A1', 300000)], [cp('INV-1', 1, 'A1', 300000)])
        assert not p.voids and not p.edits and [s.no for s in p.creates] == ['LAST']

    def test_cpms_keyed_a_month_late_still_matches(self):
        p = plan_for([ip('1/KSR', 1, 'A1', 300000)], [cp('INV-1', 31, 'A1', 300000)])
        assert not p.voids and not p.edits

    def test_second_identical_cpms_invoice_is_voided(self):
        p = plan_for([ip('1/KSR', 1, 'A1', 300000)],
                     [cp('INV-1', 1, 'A1', 300000), cp('INV-2', 1, 'A1', 300000, hour=11)])
        assert voids(p) == {('INV-2', 'not_in_ipos')}

    def test_sale_missing_from_cpms_is_created(self):
        p = plan_for([ip('1/KSR', 1, 'A1', 300000)], [])
        assert [s.no for s in p.creates] == ['1/KSR', 'LAST']

    def test_parallel_run_double_voids_the_import(self):
        p = plan_for([ip('1/KSR', 1, 'A1', 300000)],
                     [cp('IPOS-1/KSR', 1, 'A1', 300000), cp('INV-1', 1, 'A1', 300000, hour=12)])
        assert voids(p) == {('IPOS-1/KSR', 'duplicate_of_cpms_sale')}

    def test_repeat_visit_does_not_steal_an_older_imported_sale(self):
        """The regression: an extra CPMS invoice weeks later is the duplicate,
        not the genuine iPos sale it happens to equal."""
        p = plan_for([ip('1/KSR', 1, 'A1', 300000)],
                     [cp('IPOS-1/KSR', 1, 'A1', 300000), cp('INV-9', 20, 'A1', 300000)])
        assert voids(p) == {('INV-9', 'not_in_ipos')}

    def test_internal_issue_import_is_voided(self):
        p = plan_for([], [cp('IPOS-7/IK/GD', 3, '', 7300000)])
        assert voids(p) == {('IPOS-7/IK/GD', 'ipos_internal_issue')}

    def test_amount_difference_rewrites_the_first_invoice_and_voids_the_rest(self):
        p = plan_for([ip('1/KSR', 1, 'A1', 1000000)],
                     [cp('INV-1', 1, 'A1', 400000), cp('INV-2', 1, 'A1', 150000, hour=11)])
        (keeper, others, sales), = p.edits
        assert keeper.no == 'INV-1' and [o.no for o in others] == ['INV-2']
        assert [s.no for s in sales] == ['1/KSR']
        assert voids(p) == {('INV-2', 'merged_into_corrected_visit')}

    def test_split_and_shared_bill_are_left_alone(self):
        p = plan_for(
            [ip('1/KSR', 1, 'A1', 500000), ip('2/KSR', 5, 'G1', 8400000)],
            [cp('INV-1', 1, 'A1', 300000), cp('INV-2', 1, 'A1', 200000, hour=11),
             cp('INV-3', 5, 'G1', 4100000), cp('INV-4', 5, 'L9', 4300000)],
        )
        assert not p.voids and not p.edits

    def test_new_patient_number_matches_on_amount(self):
        p = plan_for([ip('1/KSR', 1, 'H00638', 2150000)], [cp('INV-1', 3, 'H000638', 2150000)])
        assert not p.voids and not p.edits

    def test_zero_invoices_and_sales_after_the_backup_are_kept(self):
        p = plan_for([], [cp('INV-1', 2, 'A1', 0), cp('INV-2', 61, 'A1', 500000)])
        assert not p.voids


@pytest.fixture
def setup(db, gl_accounts):
    for name in set(rec.TENDER_METHODS.values()) - {'Cash'}:
        PaymentMethodFactory(name=name, linked_account=gl_accounts['bank'])
    BranchFactory(is_default=True)
    wh = WarehouseFactory(code='MEDYA')
    product = InventoryItemFactory(code='SERUM', name='Serum', selling_price=150000)
    InventoryBatchFactory(item=product, warehouse=wh, quantity_initial=Decimal('5'),
                          quantity_remaining=Decimal('5'), value=Decimal('250000'))
    service = InventoryItemFactory(code='PEELING', name='Light Peel', is_service=True)
    return {'actor': AppUserFactory(role='superuser'), 'wh': wh, 'product': product,
            'service': service, 'resolver': lambda: rec.Resolver('MEDYA')}


def _sale(no, day, amt, lines, tenders=None, pat='UMUM'):
    s = ip(no, day, pat, amt)
    s.subtotal = Decimal(amt)
    s.lines = [{'code': c, 'name': n, 'qty': Decimal(q), 'price': Decimal(p),
                'pct': Decimal(0), 'total': Decimal(q) * Decimal(p)} for c, n, q, p in lines]
    s.tenders = {'tunai': Decimal(0), 'debit': (Decimal(0), ''), 'kk': (Decimal(0), ''),
                 'kredit': Decimal(0), 'emoney': Decimal(0), 'deposit': Decimal(0),
                 **(tenders or {})}
    return s


@pytest.mark.django_db
class TestApply:
    def _run(self, setup, ipos):
        plan = rec.build_plan(ipos, rec.load_cpms_invoices(SINCE), since=SINCE)
        done, failed = rec.apply_plan(plan, setup['actor'], setup['resolver']())
        assert not failed, failed
        return done

    def test_void_edit_and_create_then_nothing_left(self, setup, gl_accounts):
        cash = gl_accounts['cash_method']
        extra = Invoice.objects.create(datetime=at(1), grand_total=Decimal('300000'),
                                       payment_method=cash)
        visit = Invoice.objects.create(datetime=at(2), grand_total=Decimal('100000'),
                                       payment_method=cash)
        InvoiceItem.objects.create(invoice=visit, item=setup['service'], quantity=1, price=100000)
        ipos = [
            _sale('V/KSR', 2, 450000, [('PEELING', 'Light Peel', 1, 300000),
                                       ('SERUM', 'Serum', 1, 150000)],
                  tenders={'debit': (Decimal(450000), 'QRMANDIRI')}),
            _sale('N/KSR', 3, 400000, [('SERUM', 'Serum', 2, 150000), ('NEW', 'Krim Baru', 1, 100000)],
                  tenders={'kredit': Decimal(300000), 'tunai': Decimal(200000)}),
        ]
        # A patient code for the edit: the visit and the iPos sale are UMUM's.
        Invoice.objects.filter(pk__in=[extra.pk, visit.pk]).update(patient_no=None)
        from managementsys.models import Patient
        Patient.objects.create(patient_no='UMUM', name='UMUM')
        Invoice.objects.filter(pk=visit.pk).update(patient_no='UMUM')

        done = self._run(setup, ipos)
        assert done == {'edit': 1, 'void': 1, 'create': 1}

        extra.refresh_from_db()
        assert extra.is_voided

        visit.refresh_from_db()
        assert visit.grand_total == Decimal('450000')
        assert visit.payment_method.name == 'QRIS Mandiri'
        assert sorted(i.item.code for i in visit.items.all()) == ['PEELING', 'SERUM']

        new = Invoice.objects.get(notes__startswith='iPos N/KSR')
        assert new.datetime == at(3) and new.grand_total == Decimal('400000')
        assert new.warehouse == setup['wh'] and new.posting_status == 'unposted'
        assert {(p.payment_method.name, p.amount) for p in new.payments.all()} == {
            ('Transfer BCA', Decimal('300000')), ('Cash', Decimal('100000'))}
        lines = {(i.item.code if i.item else i.item_name): i for i in new.items.all()}
        assert lines['Krim Baru'].item is None                # unmapped -> named line
        assert lines['SERUM'].cogs == Decimal('100000')       # 2 of 5 units at 50.000

        assert AuditLog.objects.filter(metadata__repair=rec.REPAIR_TAG).count() == 3
        plan = rec.build_plan(ipos, rec.load_cpms_invoices(SINCE), since=SINCE)
        assert not (plan.voids or plan.edits or plan.creates)

    def test_sale_recorded_even_when_stock_is_gone(self, setup, gl_accounts):
        self._run(setup, [_sale('S/KSR', 1, 1200000, [('SERUM', 'Serum', 8, 150000)])])
        line = Invoice.objects.get(notes__startswith='iPos S/KSR').items.get()
        assert line.stock_shortfall == Decimal('3')           # 5 drawn, 3 short

    def test_failed_edit_keeps_the_visits_other_invoices(self, setup, gl_accounts, monkeypatch):
        a = Invoice.objects.create(datetime=at(1), grand_total=Decimal('100000'))
        b = Invoice.objects.create(datetime=at(1, 11), grand_total=Decimal('50000'))
        from managementsys.models import Patient
        Patient.objects.create(patient_no='A1', name='Ani')
        Invoice.objects.filter(pk__in=[a.pk, b.pk]).update(patient_no='A1')
        sale = _sale('E/KSR', 1, 400000, [('PEELING', 'Light Peel', 1, 400000)], pat='A1')

        def refuse(*args, **kwargs):
            raise rec.ActionFailed('refused')
        monkeypatch.setattr(rec, '_ok', refuse)
        plan = rec.build_plan([sale], rec.load_cpms_invoices(SINCE), since=SINCE)
        done, failed = rec.apply_plan(plan, setup['actor'], setup['resolver']())
        assert [f[0] for f in failed] == ['edit']
        b.refresh_from_db()
        assert not b.is_voided

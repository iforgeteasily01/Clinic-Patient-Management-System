"""Sales with no payment method are named by what is known about them.

iPos imports get *Impor iPos*, a sale with only an account gets
*<account> (metode tidak tercatat)*, and only a sale with neither is
*Tidak Diketahui*. ``backfill_invoice_payment_method`` fills the method
only where the account names exactly one.
"""
import datetime
from decimal import Decimal
from io import StringIO

import pytest
from django.core.management import call_command
from django.utils import timezone

from managementsys.models import AuditLog, Invoice, InvoicePayment
from managementsys.services import sales_report
from managementsys.views.reports_page import payment_method_breakdown

from .factories import ChartOfAccountsFactory, PaymentMethodFactory

WHEN = timezone.make_aware(datetime.datetime(2026, 8, 14, 10, 0))


def _inv(number, total, **kw):
    inv = Invoice.objects.create(datetime=WHEN, grand_total=Decimal(total), **kw)
    Invoice.objects.filter(pk=inv.pk).update(invoice_number=number)
    inv.refresh_from_db()
    return inv


@pytest.fixture
def mandiri(gl_accounts):
    """An account backing two methods, so the method cannot be read off it."""
    acct = ChartOfAccountsFactory(
        account_number=1105000, name="Bank Mandiri", account_type="asset",
        parent=gl_accounts["cash"].parent,
    )
    PaymentMethodFactory(name="QRIS Mandiri", linked_account=acct)
    PaymentMethodFactory(name="Debit Mandiri", linked_account=acct)
    return acct


@pytest.fixture
def sales(gl_accounts, mandiri):
    return {
        "method": _inv("INV-20260814-1", 100000,
                       payment_method=gl_accounts["cash_method"],
                       payment_account=gl_accounts["cash"]),
        "ipos_a": _inv("IPOS-A1", 200000),
        "ipos_b": _inv("IPOS-A2", 300000),
        "cash_only": _inv("INV-20260814-2", 40000, payment_account=gl_accounts["cash"]),
        "mandiri_only": _inv("INV-20260814-3", 70000, payment_account=mandiri),
        "nothing": _inv("INV-20260814-4", 5000),
    }


@pytest.mark.django_db
class TestBreakdownLabels:
    def test_each_kind_of_missing_method_gets_its_own_row(self, sales, gl_accounts, mandiri):
        rows = {r["method"]: r for r in payment_method_breakdown(Invoice.objects.all())}

        assert rows["Impor iPos"]["total"] == Decimal("500000")
        assert rows["Impor iPos"]["invoice_count"] == 2
        assert rows["Impor iPos"]["account_number"] is None

        unrecorded = rows["Bank Mandiri (metode tidak tercatat)"]
        assert unrecorded["total"] == Decimal("70000")
        assert unrecorded["account_number"] == mandiri.account_number
        assert unrecorded["payment_method_id"] is None

        assert rows["Cash Drawer (metode tidak tercatat)"]["total"] == Decimal("40000")
        assert rows["Tidak Diketahui"]["total"] == Decimal("5000")
        # A recorded method is unchanged, and not merged with its account's gap.
        assert rows["Cash"]["total"] == Decimal("100000")
        assert rows["Cash"]["payment_method_id"] == gl_accounts["cash_method"].id

    def test_rows_still_sum_to_the_total(self, sales):
        rows = payment_method_breakdown(Invoice.objects.all())
        assert sum(r["total"] for r in rows) == Decimal("715000")

    def test_split_tender_without_method_is_named_by_its_account(self, gl_accounts, mandiri):
        inv = _inv("INV-20260814-9", 90000, payment_method=gl_accounts["cash_method"])
        InvoicePayment.objects.create(invoice=inv, payment_method=gl_accounts["cash_method"],
                                      payment_account=gl_accounts["cash"], amount=50000)
        InvoicePayment.objects.create(invoice=inv, payment_account=mandiri, amount=40000)

        rows = {r["method"]: r["total"] for r in payment_method_breakdown(Invoice.objects.all())}
        assert rows == {"Cash": Decimal("50000"),
                        "Bank Mandiri (metode tidak tercatat)": Decimal("40000")}
        label = sales_report.invoice_rows(Invoice.objects.filter(pk=inv.pk))[0]["payment"]
        assert label == "Cash 50.000 + Bank Mandiri (metode tidak tercatat) 40.000"

    def test_invoice_list_uses_the_same_labels(self, sales):
        by_number = {r["invoice_number"]: r["payment"]
                     for r in sales_report.invoice_rows(Invoice.objects.all())}
        assert by_number == {
            "INV-20260814-1": "Cash",
            "IPOS-A1": "Impor iPos",
            "IPOS-A2": "Impor iPos",
            "INV-20260814-2": "Cash Drawer (metode tidak tercatat)",
            "INV-20260814-3": "Bank Mandiri (metode tidak tercatat)",
            "INV-20260814-4": "Tidak Diketahui",
        }


def _run(*args):
    out = StringIO()
    call_command("backfill_invoice_payment_method", *args, stdout=out)
    return out.getvalue()


@pytest.mark.django_db
class TestBackfillCommand:
    def test_dry_run_writes_nothing(self, sales):
        out = _run()
        assert "DRY RUN" in out
        sales["cash_only"].refresh_from_db()
        assert sales["cash_only"].payment_method_id is None
        assert not AuditLog.objects.filter(metadata__command="backfill_invoice_payment_method").exists()

    def test_fills_only_an_account_with_exactly_one_method(self, sales, gl_accounts):
        _run("--apply")
        for key in sales:
            sales[key].refresh_from_db()

        assert sales["cash_only"].payment_method_id == gl_accounts["cash_method"].id
        assert sales["mandiri_only"].payment_method_id is None  # two methods: not guessed
        assert sales["ipos_a"].payment_method_id is None
        assert sales["nothing"].payment_method_id is None

        log = AuditLog.objects.get(metadata__command="backfill_invoice_payment_method")
        assert log.metadata["filled"]["Cash"]["invoice_ids"] == [sales["cash_only"].pk]
        # Rerun: only the ambiguous account is left, and it stays left.
        assert "No account maps" in _run("--apply")

    def test_an_inactive_second_method_still_makes_the_account_ambiguous(self, sales, gl_accounts):
        PaymentMethodFactory(name="Cash (lama)", linked_account=gl_accounts["cash"], is_active=False)
        _run("--apply")
        sales["cash_only"].refresh_from_db()
        assert sales["cash_only"].payment_method_id is None

    def test_split_invoice_is_left_to_its_tenders(self, gl_accounts):
        inv = _inv("INV-20260814-7", 40000, payment_account=gl_accounts["cash"])
        InvoicePayment.objects.create(invoice=inv, payment_account=gl_accounts["cash"], amount=40000)
        _run("--apply")
        inv.refresh_from_db()
        assert inv.payment_method_id is None

"""Invoice numbers must never be reissued.

Numbering used to be COUNT(today's invoices) + 1. Any gap in the day's
numbers — or two invoices created at the same moment — handed out a number
that already existed, and the insert died on the unique constraint (a 500,
and the sale was lost). Now the next number is max + 1, and a collision moves
on to the next free number until the insert succeeds.
"""
from decimal import Decimal
from unittest import mock

import pytest
from django.db import IntegrityError, transaction
from django.utils import timezone

from managementsys.models import Invoice


def _base():
    return f"INV-{timezone.now().strftime('%Y%m%d')}"


def _invoice(gl_accounts, number=''):
    return Invoice.objects.create(
        invoice_number=number,
        datetime=timezone.now(),
        payment_account=gl_accounts['cash'],
        grand_total=Decimal('10000'),
    )


@pytest.mark.django_db
def test_numbers_run_in_sequence(gl_accounts):
    a, b, c = (_invoice(gl_accounts) for _ in range(3))
    assert [a.invoice_number, b.invoice_number, c.invoice_number] == [
        f'{_base()}-1', f'{_base()}-2', f'{_base()}-3']


@pytest.mark.django_db
def test_gap_in_the_day_does_not_reissue_a_number(gl_accounts):
    """Count + 1 = 3 here, which is taken. Max + 1 = 4."""
    _invoice(gl_accounts, f'{_base()}-1')
    _invoice(gl_accounts, f'{_base()}-3')

    inv = _invoice(gl_accounts)

    assert inv.invoice_number == f'{_base()}-4'
    assert Invoice.objects.filter(invoice_number__startswith=_base()).count() == 3


@pytest.mark.django_db
def test_taken_number_moves_on_to_the_next_one(gl_accounts):
    """The chosen number turns out to be taken (e.g. a concurrent insert the
    max() could not see): the save retries with the next number."""
    _invoice(gl_accounts, f'{_base()}-1')
    _invoice(gl_accounts, f'{_base()}-2')

    # Pretend the day is empty, so the first pick (…-1) collides, then …-2.
    with mock.patch.object(Invoice, '_next_number_suffix', return_value=1):
        inv = _invoice(gl_accounts)

    assert inv.pk is not None
    assert inv.invoice_number == f'{_base()}-3'


@pytest.mark.django_db
def test_collision_inside_an_outer_transaction_keeps_it_usable(gl_accounts):
    """The create view runs in a transaction; a collision must not poison it."""
    _invoice(gl_accounts, f'{_base()}-1')

    with transaction.atomic():
        with mock.patch.object(Invoice, '_next_number_suffix', return_value=1):
            inv = _invoice(gl_accounts)
        # Still usable after the failed attempt.
        assert Invoice.objects.filter(pk=inv.pk).exists()

    assert inv.invoice_number == f'{_base()}-2'


@pytest.mark.django_db
def test_other_integrity_errors_are_not_swallowed(gl_accounts):
    """Only a taken number is retried; any other failure surfaces as before."""
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            Invoice.objects.create(
                datetime=timezone.now(),
                payment_account=gl_accounts['cash'],
                grand_total=None,  # NOT NULL violation, unrelated to the number
            )
    assert not Invoice.objects.exists()


@pytest.mark.django_db
def test_explicit_number_is_kept(gl_accounts):
    inv = _invoice(gl_accounts, 'IPOS-ABC-1')
    assert inv.invoice_number == 'IPOS-ABC-1'

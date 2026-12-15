"""Migration 0131: a branch's untouched copy of SiteConfig stops shadowing it.

Receipt Settings edits to address/phone never reached a receipt because 0113
had copied those fields onto the default branch, and receipt_identity() prefers
a non-blank branch value.
"""
import importlib

import pytest
from django.apps import apps as django_apps

from managementsys.models import Branch, SiteConfig
from managementsys.services.branches import receipt_identity

unshadow = importlib.import_module(
    'managementsys.migrations.0131_unshadow_receipt_settings'
).unshadow


@pytest.fixture
def cfg(db):
    c = SiteConfig.get_solo()
    c.clinic_name = 'Klinik Medya'
    c.address_line1 = 'Jl. Lama 1'
    c.address_line2 = ''
    c.phone_fax = '021-111'
    c.save()
    return c


def _branch(code, **fields):
    return Branch.objects.create(code=code, name=code, **fields)


@pytest.mark.django_db
def test_seeded_copy_is_cleared_and_settings_edits_then_print(cfg):
    seeded = _branch('PUSAT', address_line1='Jl. Lama 1', phone_fax='021-111', is_default=True)
    before = receipt_identity(seeded, cfg)

    unshadow(django_apps, None)
    seeded.refresh_from_db()

    assert (seeded.address_line1, seeded.phone_fax) == ('', '')
    # Same receipt the moment it runs...
    assert receipt_identity(seeded, cfg) == before
    # ...and a Receipt Settings edit now reaches it.
    cfg.address_line1 = 'Jl. Baru 2'
    cfg.save()
    assert receipt_identity(seeded, cfg)['address_line1'] == 'Jl. Baru 2'


@pytest.mark.django_db
def test_a_real_branch_override_is_kept(cfg):
    other = _branch('CAB2', address_line1='Jl. Cabang 9', phone_fax='021-111')

    unshadow(django_apps, None)
    other.refresh_from_db()

    assert other.address_line1 == 'Jl. Cabang 9'   # deliberate, differs → kept
    assert other.phone_fax == ''                    # copy of SiteConfig → cleared


@pytest.mark.django_db
def test_blank_settings_field_matches_nothing(cfg):
    # SiteConfig.address_line2 is blank; a blank branch field must not be
    # "matched" and nothing else should change either.
    b = _branch('CAB3', address_line2='Gedung B')

    unshadow(django_apps, None)
    b.refresh_from_db()

    assert b.address_line2 == 'Gedung B'

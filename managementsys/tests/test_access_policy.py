"""Route-level access control (managementsys/access_policy.py).

Found 2026-12-17: ~48 endpoints answered without a login (invoices, CRM,
WhatsApp settings and blasts, HR), and /api/admin + /api/accounting checked only
that *someone* was logged in — a beautician could PATCH their own role to
superuser. These tests keep that from coming back.
"""
import re

import pytest
from django.urls import URLPattern, URLResolver, get_resolver
from rest_framework.test import APIClient

from managementsys.access_policy import DEFAULT, RULES, role_allowed, rule_for
from managementsys.models import AppUser, WhatsAppSettings

from .factories import AppUserFactory

# Views that authenticate the token themselves, plus the liveness probe the
# server manager polls before anyone can log in.
PUBLIC_VIEWS = {
    'UserListView', 'LoginView', 'LogoutView', 'ProfileUpdateView',
    'ThemeUpdateView', 'SystemHealthView',
}


def _api_routes():
    def walk(resolver, prefix=''):
        for p in resolver.url_patterns:
            if isinstance(p, URLResolver):
                yield from walk(p, prefix + str(p.pattern))
            elif isinstance(p, URLPattern):
                yield prefix + str(p.pattern), p
    return [(r, p) for r, p in walk(get_resolver()) if r.startswith('api/')]


def _view_class(pattern):
    return getattr(pattern.callback, 'cls', None) or getattr(pattern.callback, 'view_class', None)


def _fill(route):
    return '/' + re.sub(r'<(?:(\w+):)?(\w+)>', lambda m: (
        '00000000-0000-0000-0000-000000000000' if m.group(1) == 'uuid' else '1'), route)


def _client(user=None):
    client = APIClient()
    if user is not None:
        user.generate_token()
        client.credentials(HTTP_AUTHORIZATION=f'Bearer {user.auth_token}')
    return client


# ── The table cannot be bypassed ────────────────────────────────────────────

def test_no_view_sets_its_own_permission_classes():
    offenders = sorted({
        cls.__name__ for _, p in _api_routes()
        if (cls := _view_class(p)) is not None
        and 'permission_classes' in vars(cls)
        and cls.__name__ not in PUBLIC_VIEWS
    })
    assert offenders == [], (
        'These views set permission_classes, which bypasses access_policy.RULES: '
        f'{offenders}')


def test_no_view_switches_authentication_off():
    # authentication_classes = [] makes a valid token invisible: the policy then
    # sees an anonymous caller (billing and HR did this, and billing's audit rows
    # never recorded who closed the visit).
    offenders = sorted({
        cls.__name__ for _, p in _api_routes()
        if (cls := _view_class(p)) is not None
        and 'authentication_classes' in vars(cls)
        and cls.__name__ not in PUBLIC_VIEWS
    })
    assert offenders == []


def test_every_rule_matches_a_real_route():
    routes = [r for r, _ in _api_routes()]
    dead = [rule.pattern for rule in RULES
            if not any(re.search(rule.pattern, r) for r in routes)]
    assert dead == [], f'Rules that match no route (typo?): {dead}'


@pytest.mark.django_db
@pytest.mark.parametrize('method', ['get', 'post', 'delete'])
def test_anonymous_is_refused_everywhere_but_the_public_views(method):
    client = APIClient()
    open_routes = []
    for route, pattern in _api_routes():
        cls = _view_class(pattern)
        if cls is not None and cls.__name__ in PUBLIC_VIEWS:
            continue
        resp = getattr(client, method)(_fill(route))
        if resp.status_code not in (401, 403):
            open_routes.append((route, resp.status_code))
    assert open_routes == []


# ── The policy table itself ─────────────────────────────────────────────────

@pytest.mark.parametrize('role, method, route, allowed', [
    # admin + accounting are manager-only …
    ('beautician', 'PATCH', 'api/admin/users/<int:pk>/', False),
    ('doctor', 'GET', 'api/admin/users/', False),
    ('cashier', 'GET', 'api/accounting/journal/entries/', False),
    ('manager', 'GET', 'api/accounting/journal/entries/', True),
    ('beautician', 'GET', 'api/accounting/reports/profit-loss/', False),
    # … except the catalogs shared pages and the tills read
    ('beautician', 'GET', 'api/admin/payment-methods/', True),
    ('beautician', 'POST', 'api/admin/payment-methods/', False),
    ('cashier', 'GET', 'api/admin/accounts/<int:pk>/ledger/', True),
    ('cashier', 'POST', 'api/admin/accounts/', False),
    ('beautician', 'GET', 'api/accounting/cash-accounts/', True),
    ('doctor', 'PUT', 'api/admin/patients/<str:patient_no>/', True),
    ('doctor', 'DELETE', 'api/admin/patients/<str:patient_no>/', False),
    ('manager', 'DELETE', 'api/admin/patients/<str:patient_no>/', True),
    # CRM / WhatsApp
    ('doctor', 'GET', 'api/crm/dashboard/', True),
    ('beautician', 'GET', 'api/crm/dashboard/', False),
    ('doctor', 'GET', 'api/whatsapp/status/', True),
    ('doctor', 'PUT', 'api/whatsapp/settings/', False),
    ('doctor', 'PATCH', 'api/patients/<str:patient_no>/wa-opt-in/', True),
    ('beautician', 'PATCH', 'api/patients/<str:patient_no>/wa-opt-in/', False),
    # Till
    ('cashier', 'POST', 'api/invoices/create/', True),
    ('beautician', 'POST', 'api/invoices/create/', False),
    ('doctor', 'GET', 'api/invoices/', True),
    ('doctor', 'GET', 'api/invoices/export/', False),
    ('beautician', 'GET', 'api/billing/', False),
    # Inventory: catalogue readable, stock moves superuser-only
    ('cashier', 'GET', 'api/inventory/items/', True),
    ('cashier', 'GET', 'api/inventory/sync/items/', True),
    ('manager', 'POST', 'api/inventory/stock-in/', False),
    ('manager', 'GET', 'api/inventory/snapshots/', True),
    ('superuser', 'POST', 'api/inventory/stock-in/', True),
    # Clinical flow stays open to every role
    ('beautician', 'POST', 'api/treatment-session/', True),
    ('doctor', 'GET', 'api/soap-templates/', True),
    ('doctor', 'POST', 'api/soap-templates/', False),
    ('superuser', 'POST', 'api/admin/vercel-sync/', True),
    ('manager', 'POST', 'api/admin/vercel-sync/', False),
])
def test_role_matrix(role, method, route, allowed):
    assert role_allowed(role, method, route) is allowed


def test_unlisted_routes_fall_back_to_any_logged_in_user():
    assert rule_for('api/treatment-session/') is DEFAULT


# ── End to end, the two holes that were proven open ─────────────────────────

@pytest.mark.django_db
def test_beautician_cannot_promote_themselves():
    b = AppUserFactory(role='beautician')
    resp = _client(b).patch(f'/api/admin/users/{b.pk}/', {'role': 'superuser'}, format='json')
    assert resp.status_code == 403
    b.refresh_from_db()
    assert b.role == 'beautician'


@pytest.mark.django_db
def test_anonymous_cannot_repoint_the_whatsapp_gateway():
    before = WhatsAppSettings.get_solo().base_url
    resp = APIClient().put('/api/whatsapp/settings/', {'base_url': 'http://evil.example'},
                           format='json')
    assert resp.status_code == 401
    assert WhatsAppSettings.get_solo().base_url == before


# ── Managers run user admin, but cannot mint a superuser ────────────────────

@pytest.mark.django_db
def test_manager_cannot_promote_to_superuser():
    m = AppUserFactory(role='manager')
    resp = _client(m).patch(f'/api/admin/users/{m.pk}/', {'role': 'superuser'}, format='json')
    assert resp.status_code == 403
    m.refresh_from_db()
    assert m.role == 'manager'


@pytest.mark.django_db
def test_manager_cannot_edit_or_delete_a_superuser():
    m = AppUserFactory(role='manager')
    s = AppUserFactory(role='superuser')
    client = _client(m)
    assert client.patch(f'/api/admin/users/{s.pk}/', {'pin': '111111'},
                        format='json').status_code == 403
    assert client.delete(f'/api/admin/users/{s.pk}/').status_code == 403
    assert AppUser.objects.filter(pk=s.pk).exists()


@pytest.mark.django_db
def test_manager_still_manages_other_staff():
    m = AppUserFactory(role='manager')
    resp = _client(m).post('/api/admin/users/', {
        'display_name': 'New Beautician', 'role': 'beautician', 'pin': '123456',
    }, format='json')
    assert resp.status_code == 201, resp.content
    assert AppUser.objects.get(display_name='New Beautician').role == 'beautician'


@pytest.mark.django_db
def test_superuser_can_grant_superuser():
    s = AppUserFactory(role='superuser')
    m = AppUserFactory(role='manager')
    resp = _client(s).patch(f'/api/admin/users/{m.pk}/', {'role': 'superuser'}, format='json')
    assert resp.status_code == 200
    m.refresh_from_db()
    assert m.role == 'superuser'


@pytest.mark.django_db
def test_a_deactivated_users_token_stops_working():
    s = AppUserFactory(role='superuser')
    client = _client(s)
    assert client.get('/api/admin/users/').status_code == 200
    s.is_active = False
    s.save(update_fields=['is_active'])
    assert client.get('/api/admin/users/').status_code in (401, 403)

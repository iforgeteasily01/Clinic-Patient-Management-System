"""Who may call which API route — one table, enforced on every DRF view.

``RoutePolicy`` is ``DEFAULT_PERMISSION_CLASSES``. A view must not set its own
``permission_classes``: doing so bypasses this table (that is how ~48 endpoints
ended up answering without a login, and how a beautician could PATCH their own
role to ``superuser``). ``tests/test_access_policy.py`` fails if a view does,
apart from the self-authenticating views in ``PUBLIC_VIEWS``.

How a request is judged:

- **No user, or an inactive one** → refused (401 when no credentials were sent).
- **superuser** → always allowed. The role checks inside individual views
  (renumber, medical-record amendment, kartu stok, …) still apply on top.
- Otherwise the **first rule whose pattern matches the route** decides, using
  ``read`` for GET/HEAD/OPTIONS, ``delete`` for DELETE (falls back to
  ``write``), and ``write`` for everything else.
- No rule matches → any logged-in user (``DEFAULT``). That covers the clinical
  flow — queue, medical records, treatment, photos, notes, tickets — which every
  role and the Medya mobile app use.

The roles mirror the web app's ``RoleRoute`` guards (``CPMS-Webapp/src/App.tsx``)
— the page a role can open is the data it can read. Catalogs that shared pages
and the tills read (payment methods, doctors, treatments, items, palettes, site
config) stay readable by everyone signed in; only their writes are restricted.

Patterns are regexes matched against the URL *route* (``api/admin/users/<int:pk>/``),
not the path, so a patient number or id in the URL can never change which rule
applies.
"""
import re
from dataclasses import dataclass

from rest_framework.permissions import SAFE_METHODS, BasePermission

from .models import AppUser

ANY = frozenset({'*'})

MANAGER = frozenset({'manager'})
CASHIER = frozenset({'cashier', 'manager'})           # the till + its manager
CLINICAL_CRM = frozenset({'manager', 'doctor'})        # /patients, /crm
BEAUTICIAN_PETTY = frozenset({'beautician', 'cashier', 'manager'})
SUPERUSER_ONLY = frozenset()                           # superuser always passes


@dataclass(frozen=True)
class Rule:
    pattern: str
    read: frozenset
    write: frozenset
    delete: frozenset | None = None

    def roles_for(self, method):
        if method in SAFE_METHODS:
            return self.read
        if method == 'DELETE' and self.delete is not None:
            return self.delete
        return self.write


# First match wins: specific routes before the prefix that contains them.
RULES = [
    # ── Admin module + settings ─────────────────────────────────────────────
    # Chart of accounts: the cashier-facing /admin/accounts list and the
    # ledger page (cashier, manager); Medya-Cashier reads it too.
    Rule(r'^api/admin/accounts/', read=CASHIER, write=MANAGER),
    # Catalogs read by shared pages and the tills.
    Rule(r'^api/admin/payment-methods/', read=ANY, write=MANAGER),
    Rule(r'^api/admin/doctors/', read=ANY, write=MANAGER),
    Rule(r'^api/admin/treatments/', read=ANY, write=MANAGER),
    Rule(r'^api/admin/treatment-packages/', read=ANY, write=MANAGER),
    Rule(r'^api/admin/treatment-categories/', read=ANY, write=MANAGER),
    Rule(r'^api/admin/beauticians/', read=ANY, write=MANAGER),
    Rule(r'^api/admin/color-palettes/', read=ANY, write=MANAGER),
    Rule(r'^api/admin/site-config/', read=ANY, write=MANAGER),
    # Patients: POS / invoice edit search them (cashier); the edit page is
    # manager + doctor; deleting a chart is manager only. Renumbering is
    # superuser-only inside its view.
    Rule(r'^api/admin/patients/', read=ANY, write=CLINICAL_CRM, delete=MANAGER),
    Rule(r'^api/admin/tiers/', read=CLINICAL_CRM, write=MANAGER),
    Rule(r'^api/admin/vercel-sync/', read=SUPERUSER_ONLY, write=SUPERUSER_ONLY),
    # users, branches, dashboard, operations, quick expenses, expense aliases,
    # report settings, activity log …
    Rule(r'^api/admin/', read=MANAGER, write=MANAGER),

    # ── Accounting ──────────────────────────────────────────────────────────
    # The beautician petty-cash form picks the cash account it was paid from.
    Rule(r'^api/accounting/cash-accounts/', read=BEAUTICIAN_PETTY, write=MANAGER),
    Rule(r'^api/accounting/', read=MANAGER, write=MANAGER),

    # ── Reports ─────────────────────────────────────────────────────────────
    Rule(r'^api/reports/patient-activity/', read=CLINICAL_CRM, write=CLINICAL_CRM),
    Rule(r'^api/reports/', read=MANAGER, write=MANAGER),
    Rule(r'^api/system/status/', read=MANAGER, write=MANAGER),

    # ── CRM, WhatsApp, HR ───────────────────────────────────────────────────
    Rule(r'^api/crm/', read=CLINICAL_CRM, write=CLINICAL_CRM),
    Rule(r'^api/whatsapp/status/', read=CLINICAL_CRM, write=MANAGER),
    Rule(r'^api/whatsapp/', read=MANAGER, write=MANAGER),
    Rule(r'^api/patients/[^/]+/wa-opt-in/', read=CLINICAL_CRM, write=CLINICAL_CRM),
    Rule(r'^api/hr/', read=MANAGER, write=MANAGER),

    # ── Till: sales, billing, returns ───────────────────────────────────────
    Rule(r'^api/invoices/(export|import)/', read=CASHIER, write=CASHIER),
    # A doctor's patient profile lists the patient's invoices.
    Rule(r'^api/invoices/', read=CASHIER | {'doctor'}, write=CASHIER),
    Rule(r'^api/billing/', read=CASHIER, write=CASHIER),
    Rule(r'^api/returns/', read=CASHIER, write=CASHIER),
    Rule(r'^api/problem-transactions/', read=CASHIER, write=CASHIER),
    Rule(r'^api/pos/', read=CASHIER, write=CASHIER),
    Rule(r'^api/promotions/validate/', read=CASHIER, write=CASHIER),
    Rule(r'^api/promotions/', read=CASHIER, write=MANAGER),

    # ── Inventory (the web pages are superuser-only; snapshots are manager) ──
    # The item catalogue and warehouses are read by the tills, purchasing and
    # invoice edit.
    Rule(r'^api/inventory/(items/|items/<int:pk>/|warehouses/|stock/|sync/items/)$',
         read=ANY, write=SUPERUSER_ONLY),
    Rule(r'^api/inventory/(snapshots|stock-as-of)/', read=MANAGER, write=MANAGER),
    Rule(r'^api/inventory/', read=MANAGER, write=SUPERUSER_ONLY),
    Rule(r'^api/stock-opname/', read=MANAGER, write=SUPERUSER_ONLY),

    # ── Clinical master data: everyone reads, manager maintains ──────────────
    Rule(r'^api/soap-templates/', read=ANY, write=MANAGER),
    Rule(r'^api/assessment-codes/', read=ANY, write=MANAGER),

    # ── Beautician petty cash ───────────────────────────────────────────────
    Rule(r'^api/beautician/', read=BEAUTICIAN_PETTY, write=BEAUTICIAN_PETTY),
]

DEFAULT = Rule(r'', read=ANY, write=ANY)

_COMPILED = [(re.compile(r.pattern), r) for r in RULES]


def rule_for(route):
    for regex, rule in _COMPILED:
        if regex.search(route):
            return rule
    return DEFAULT


def route_of(request):
    match = getattr(request, 'resolver_match', None)
    if match is not None and match.route:
        return match.route
    return request.path.lstrip('/')


def role_allowed(role, method, route):
    if role == 'superuser':
        return True
    roles = rule_for(route).roles_for(method)
    return '*' in roles or role in roles


class RoutePolicy(BasePermission):
    message = 'Peran Anda tidak memiliki akses ke fitur ini.'

    def has_permission(self, request, view):
        user = request.user
        if not isinstance(user, AppUser) or not user.is_active:
            return False
        return role_allowed(user.role, request.method, route_of(request))

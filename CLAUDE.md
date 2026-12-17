# Clinic-Patient-Management-System — Agent Onboarding Guide

## Overview

Django 5.2 + DRF REST API backend for the CPMS clinic management system.
Serves the React web frontend (CPMS-Webapp) and the C# WPF cashier app (Medya-Cashier).

## Running

```bash
pip install -r requirements.txt
python manage.py migrate
python manage.py runserver   # http://127.0.0.1:8000
```

Requires a `.env` file in the project root. `.env.example` is the committed
template (every key, no secret values) — copy it to `.env` and fill it in:
```
DB_NAME=cpms
DB_USER=postgres
DB_PASSWORD=...
DB_HOST=localhost
DB_PORT=5432
# Legacy iPos external DB (inventory sync)
EXTERNAL_DB_NAME=ipos
EXTERNAL_DB_USER=...
EXTERNAL_DB_PASSWORD=...
EXTERNAL_DB_HOST=...
EXTERNAL_DB_PORT=...
# Vercel dashboard push + online reservation pull (optional)
CPMS_VERCEL_URL=https://cpms-dashboard-api.vercel.app
CPMS_INGEST_SECRET=...
# Length of an imported online booking. Keep equal to slot_minutes on the
# Vercel admin page or the schedule shows gaps and overlaps that do not exist.
CPMS_RESERVATION_DURATION_MINUTES=30
# Branch an online booking is filed under. Unset = null (visible everywhere).
CPMS_RESERVATION_BRANCH_ID=
```

## Tech Stack

| | |
|---|---|
| Framework | Django 5.2.7 |
| API | Django REST Framework 3.16.1 |
| Database | PostgreSQL (psycopg2-binary) |
| Auth | Custom token-based (Bearer) |
| Excel I/O | openpyxl 3.1.5 |
| Images | Pillow 12.2.0 |
| Env vars | environs / python-dotenv |

---

## Project Structure

```
Clinic-Patient-Management-System/
├── CPMS/
│   ├── settings.py          # Core config, dual-DB, CORS, DRF auth
│   ├── urls.py              # Root router → delegates to managementsys/urls.py
│   ├── wsgi.py / asgi.py
├── managementsys/
│   ├── models.py            # All 30+ models in one file
│   ├── activity_log.py      # Middleware: one AuditLog row per mutating API call
│   ├── urls.py              # 143 API routes
│   ├── auth_backend.py      # Custom token auth
│   ├── signals.py           # Post-save hooks → Vercel dashboard push
│   ├── vercel_push.py       # HTTP client for Vercel push
│   ├── apps.py              # Registers signals in ready()
│   ├── api/
│   │   └── serializers.py   # 50+ serializers
│   ├── views/               # 25 view files, one per feature area
│   └── migrations/          # 45 migrations
├── manage.py
└── requirements.txt
```

---

## Authentication

**All endpoints require authentication** except `GET /api/auth/users/`, `POST /api/auth/login/`
and `GET /api/system/health/`.

### Role per route (`managementsys/access_policy.py`)
`RoutePolicy` is `DEFAULT_PERMISSION_CLASSES`. One table (`RULES`) maps a route
pattern to the roles that may **read** it (GET/HEAD/OPTIONS) and **write** it
(optional separate `delete`); first match wins; superuser always passes; an
unlisted route is open to any logged-in user (the clinical flow and the mobile
app live there). Roles mirror the web app's `RoleRoute` guards. Shared catalogs
(payment methods, doctors, treatments, items, palettes, site config) are
readable by everyone and written by a manager.

- **A view must not set `permission_classes` or `authentication_classes`.**
  Either bypasses the table. Until 2026-12-17 ~48 views did (`AllowAny`), so
  invoices, CRM, HR and WhatsApp settings answered without a login, and
  `/api/admin` + `/api/accounting` let any role in (a beautician could PATCH their
  own role to superuser). Billing and HR also set `authentication_classes = []`,
  which hid the token, so billing's audit rows never recorded who closed a visit.
  Only the self-authenticating auth views and the health probe are exempt
  (`PUBLIC_VIEWS` in the test).
- **Only a superuser creates, edits, deletes or grants a superuser** —
  `_guard_superuser_accounts` in `admin_views.py`. A manager runs user admin
  otherwise.
- **An inactive user's token is refused**, not just their login.
- Every export is downloaded through `apiFetch` as a blob; none is reachable as
  a bare link any more.

Covered by `tests/test_access_policy.py`: no view overrides the classes, every
rule matches a real route, an anonymous GET/POST/DELETE is refused on every
non-public route, and a role matrix. Test fixtures: `auth_api` is a **superuser**;
use `cashier_api` (or set `auth_user.role`) to test a refusal.

### How it works
- `AppUserAuthentication` reads `Authorization: Bearer <token>` from request headers
- Looks up `AppUser` by `auth_token` field
- Returns `(AppUser, token)` on success, `None` if no token (fails open — unauthenticated requests proceed but hit permission check)
- `IsAppAuthenticated` permission class rejects any non-`AppUser` request

### Token lifecycle
1. Client POSTs `{ user_id, pin }` to `/api/auth/login/`
2. Server validates PIN against bcrypt hash in `AppUser.pin_hash`
3. `AppUser.generate_token()` creates a 64-char hex token, saved to `AppUser.auth_token`
4. Token returned to client; included in all subsequent requests
5. Logout: `AppUser.clear_token()` sets `auth_token = ''`

### User Roles
| Role | Access |
|---|---|
| `superuser` | Full access to all endpoints |
| `doctor` | Clinical workflows (appointments, medical records) |
| `beautician` | Treatment queue, treatment sessions |
| `cashier` | Billing, invoices, POS |
| `manager` | CRM, HR, admin CRUD, reports |

---

## All Models (`managementsys/models.py`)

All models are in a single file. Search carefully.

### Core Clinical

| Model | Key Fields | Notes |
|---|---|---|
| `Patient` | `patient_no` (PK, e.g. J000001), `name`, `phone_number`, `NIK`, `updated_at` | patient_no auto-generated from first-name initial + counter |
| `ActivePatient` | `patient_no` (FK), `guest_name`, `status` (int), `consult_status` (bool), `visit_time`, `medrec` (OneToOne) | Tracks today's queue. Supports registered patients + walk-in guests |
| `MedRec` | `medrec_id` (PK, e.g. MR-J000001-20260601-1), `doctor_id` (FK), `patient_no` (FK), `subjective`, `objective`, `assessment`, `assessment_codes` (JSONField), `plan`, regimen fields (8 product fields) | SOAP record. medrec_id auto-generated |
| `Doctors` | `doctor_name` | Simple registry |
| `Beauticians` | `beautician_name`, `bphone_number`, `available` | Tracks availability |

### Treatment & Services

| Model | Key Fields | Notes |
|---|---|---|
| `Treatment` | `code` (unique), `name`, `category` (FK→TreatmentCategory), `price`, `active`, `catalog_item` (OneToOne→InventoryItem) | Auto-creates a mirror InventoryItem (is_service=True) on save. Custom queryset cascades delete to catalog_item |
| `TreatmentCategory` | `name`, `revenue_account` (OneToOne→COA), `cogs_account` (OneToOne→COA) | Auto-creates GL accounts on creation |
| `TreatmentSession` | `active_patient` (FK), `patient_no` (FK), `beautician` (FK), `treatments` (M2M), `session_time` | One record per beautician-led session |
| `TreatmentPackage` | `code`, `name`, `price`, `catalog_item` (OneToOne→InventoryItem) | Bundle of multiple treatments sold upfront |
| `TreatmentPackageItem` | `package` (FK), `treatment` (FK), `sessions` (int) | Which treatments and how many sessions each |

### Inventory & Stock

| Model | Key Fields | Notes |
|---|---|---|
| `InventoryItem` | `code` (unique), `name`, `selling_price`, `unit_small/medium/large`, `is_service`, `is_active`, `min_stock`, `item_category` (FK→TreatmentCategory) | Unified catalog: physical items + service mirrors |
| `Warehouse` | `code`, `name`, `is_active` | Physical or logical stock location |
| `InventoryBatch` | `item` (FK), `warehouse` (FK), `input_date`, `quantity_initial`, `quantity_remaining`, `value` | FIFO batch tracking. quantity_remaining decremented on stock-out |
| `StockOpnameSession` | `date`, `status` (draft/completed), `conducted_by`, `notes` | Physical inventory count session |
| `StockOpnameItem` | `session` (FK), `item` (FK), `warehouse` (FK), `shelf1_qty`, `shelf2_qty`, `system_qty`, `is_loss` | Line item for physical count vs. system quantity |

### Billing & Financial

| Model | Key Fields | Notes |
|---|---|---|
| `Invoice` | `invoice_number` (unique, auto INV-YYYYMMDD-N), `patient_no` (FK), `payment_method` (FK→COA asset), `discount`, `tax`, `additional_charges`, `grand_total`, `cashier` (FK), `warehouse` (FK), `promotion` (FK) | invoice_number auto-generated |
| `InvoiceItem` | `invoice` (FK cascade), `item` (FK), `item_name`, `quantity`, `price`, `discount_pct` | item_name allows null (custom items) |
| `InvoicePayment` | `invoice` (FK cascade, `related_name='payments'`), `payment_method` (FK), `payment_account` (FK→COA asset), `amount`, `sort_order` | Split payments only — one row per tender, must sum to `grand_total`. Empty for a single-method invoice, which is still described by `Invoice.payment_method`/`payment_account` alone. POST/PATCH `/api/invoices/` accept it as `payments: [{payment_method_id, amount}]` |
| `PatientPackage` | `patient` (FK), `package` (FK), `purchased_invoice` (FK), `status` (active/exhausted) | Purchase record for a treatment package. Methods: `remaining_for(treatment_id)`, `total_remaining()`, `refresh_status()` |
| `PatientPackageRedemption` | `patient_package` (FK cascade), `treatment` (FK), `invoice` (FK), `redeemed_at` | One per session that uses a package |
| `ChartOfAccounts` | `account_number` (unique), `name`, `account_type` (choice), `balance`, `is_head`, `parent` (self-FK) | GL accounts. Types: asset/liability/equity/revenue/cogs/expense/other_income/other_expense |

### CRM & Promotions

| Model | Key Fields | Notes |
|---|---|---|
| `PatientTier` | `name`, `min_visit_count`, `min_total_spend`, `color_hex`, `sort_order` | Loyalty tiers (Bronze, Silver, Gold…) |
| `PatientCRMProfile` | `patient_no` (OneToOne→Patient), `tier` (FK), `total_spend`, `total_visits`, `last_visit_date` | Customer lifetime value data |
| `Promotion` | `code` (unique), `discount_type` (percent/fixed), `discount_value`, `scope` (all/category/item), `min_tier` (FK), `is_auto`, `is_active`, `valid_from`, `valid_until` | `is_auto` = applies automatically. scope determines what items are eligible |
| `PromotionUsage` | `promotion` (FK protect), `patient_no` (FK), `invoice` (OneToOne), `discount_applied` | Audit trail per invoice |

### Staff & HR

| Model | Key Fields | Notes |
|---|---|---|
| `AppUser` | `display_name`, `pin_hash`, `role`, `avatar_color`, `auth_token`, `base_salary`, `profile_picture`, theme color fields | Methods: `set_pin()`, `check_pin()`, `generate_token()`, `clear_token()` |
| `WorkShift` | `name`, `expected_start`, `expected_end`, `color_hex` | |
| `StaffSchedule` | `staff` (FK), `date`, `shift` (FK) | Unique(staff, date) |
| `AttendanceRecord` | `staff` (FK), `date`, `clock_in`, `clock_out`, `status` (present/late/absent/half_day/day_off) | Properties: `total_hours`, `late_minutes` |

### Documentation & Config

| Model | Key Fields | Notes |
|---|---|---|
| `SoapTemplate` | `field` (subjective/objective/assessment/plan), `title`, `body`, `sort_order` | Snippet library for SOAP entries |
| `PatientNote` | `patient_no` (FK), `date`, `content`, `author` | Free-form notes |
| `PatientPhoto` | `patient_no` (FK), `photo_date`, `body_area`, `image` | Upload path: `patient_photos/YYYY/mm/dd/` |
| `AssessmentCode` | `code` (unique), `description`, `active`, `category` (1=Common, 2=Uncommon) | ICD-10 codes |
| `AuditLog` | `performed_by` (FK), `action`, `entity_type`, `entity_id`, `description`, `source`, `method`, `path`, `status_code`, `duration_ms`, `ip_address`, `metadata` | `source='app'` = explicit call from a view/service; `source='http'` = written automatically by `activity_log.ActivityLogMiddleware` for every mutating `/api/` request. HTTP columns are blank on `app` rows. Read via `/api/admin/activity-log/` (superuser/manager only, no write endpoint) |
| `SiteConfig` | `clinic_name`, `address_line1/2`, `phone_fax`, `receipt_footer` | Singleton. Use `SiteConfig.get_solo()` |
| `IssueTicket` | `ticket_no` (auto TKT-YYYYMMDD-NNNN), `submitted_by` (FK), `category`, `title`, `status` | Statuses: open/in_progress/resolved/closed |

---

## API Routes (143 total)

### Authentication — `/api/auth/`
| Method | Path | View | Notes |
|---|---|---|---|
| GET | `/api/auth/users/` | UserListView | No auth needed — login screen |
| POST | `/api/auth/login/` | LoginView | Body: `{ user_id, pin }` → `{ token, user }` |
| POST | `/api/auth/logout/` | LogoutView | Clears token |
| GET/PATCH | `/api/auth/profile/` | ProfileUpdateView | Current user |
| PATCH | `/api/auth/profile/theme/` | ThemeUpdateView | Save theme colors |

### Patients — `/api/patients/` & `/api/activepatients/`
| Method | Path | Purpose |
|---|---|---|
| GET/POST | `/api/patients/` (legacy) | Patient list/create |
| GET/POST | `/api/admin/patients/<no>/renumber/` | Preview / change the patient number (the PK) — see below |
| POST | `/api/patients/new/` | Create patient + auto-checkin |
| GET | `/api/patients/search/` | Fuzzy search `?search=` |
| GET | `/api/patients/count/` | Total patient count |
| GET | `/api/patients/sync/` | Export for mobile sync |
| GET/POST | `/activepatient/` | Today's queue |
| PATCH | `/api/activepatients/update-status/` | Update patient status in queue |
| DELETE | `/api/activepatients/clear/` | Bulk clear queue |
| GET | `/api/patients/<patient_no>/packages/` | Active/exhausted packages |

### Appointments & Treatment Workflow
| Method | Path | Purpose |
|---|---|---|
| POST | `/api/appointments/add/` | Add registered patient to queue |
| POST | `/api/appointments/general/` | Add walk-in guest to queue |
| GET | `/api/treatments/` | All active treatments |
| GET | `/api/activepatients/treatment/` | Treatment queue (status=3) |
| POST | `/api/treatment-session/` | Create treatment session |
| POST | `/api/treatment-session/complete/` | Mark treatment complete (→ status 5) |
| GET/POST | `/api/activepatients/<pk>/beautician/` | Current beautician + hand-over history / hand a status-4 visit to another beautician (`{beautician, reason?}`) — see below |
| GET | `/beauticians/` | Beauticians (`?available=true`) |

### Online Reservations
| Method | Path | Purpose |
|---|---|---|
| GET | `/api/reservations/inbox/` | Worklist (`?filter=attention\|unmatched\|all`) + summary counts |
| POST | `/api/reservations/sync-now/` | Collect one batch on demand. 503 when the link to Vercel is down |
| POST | `/api/reservations/<pk>/link-patient/` | Attach the patient the phone could not resolve to |
| POST | `/api/reservations/<pk>/acknowledge/` | "Seen" — moves the row out of the default filter |

### Medical Records
| Method | Path | Purpose |
|---|---|---|
| GET/POST | `/medicalrecord/` | Create SOAP record |
| GET | `/api/medicalrecords/<patient_no>/` | All records for patient |
| GET | `/api/medical-records/history/` | The archive, **paged**. Filters `patient_name`/`patient_no`/`medrec_id`/`date`/`include_drafts`, ordering `sort`+`dir` (default `visit_date` desc), paging `page`+`page_size` (cap 500). Always returns the `{results, count, page, page_size, total_pages, sort, dir}` envelope, never a bare list |
| GET | `/api/medical-records/history/<medrec_id>/` | Single record detail |
| PATCH | `/api/medical-records/history/<medrec_id>/` | **Amend a finalized record.** `superuser`/`doctor` only; clinical fields only; every changed field logged with its previous value |
| POST | `/api/photos/upload/` | Upload patient photo |
| GET | `/api/photos/` | List photos `?patient_no=` |

### Billing & Invoices
| Method | Path | Purpose |
|---|---|---|
| GET | `/api/billing/` | Patients ready for checkout (status=5) |
| POST | `/api/billing/<id>/complete/` | Generate invoice + mark paid |
| POST | `/api/activepatients/<id>/mark-paid/` | Close a visit as paid from **any** status (superuser/manager/cashier). `exclude_from_journal: true` → invoice dated at arrival with `posting_status='excluded'` — see below |
| GET/POST | `/api/invoices/` | Invoice list / create |
| POST | `/api/invoices/create/` | Create with line items |
| GET | `/api/invoices/<id>/` | Invoice detail |
| GET | `/api/invoices/export/` | Download as Excel |
| POST | `/api/invoices/import/` | Bulk import from Excel |

### Inventory
| Method | Path | Purpose |
|---|---|---|
| GET/POST | `/api/inventory/items/` | Items (`?search=`, `?stock_only=true`) |
| GET | `/api/inventory/items/template/` | Download import template |
| POST | `/api/inventory/items/import/preview/` | Preview bulk import |
| POST | `/api/inventory/items/import/` | Confirm bulk import |
| GET/PUT | `/api/inventory/items/<id>/` | Item detail |
| GET | `/api/inventory/items/<id>/movements/` | Kartu stok — every movement from source documents, with status + running balance. `warehouse_id`, `date_from`, `date_to`, `kind`, `page`, `page_size` (≤500). superuser/manager. See `services/stock_card.py` |
| GET/POST | `/api/inventory/warehouses/` | Warehouse CRUD |
| GET | `/api/inventory/stock/` | Current stock levels |
| GET | `/api/inventory/batches/` | All FIFO batches |
| GET | `/api/inventory/dashboard/` | Low-stock counts + alert rows for the module hub |
| GET/POST | `/api/inventory/snapshots/` | Stock snapshots: list (`date_from`/`date_to`) / take one now (`{notes}`). superuser/manager. See "Stock snapshots" below |
| GET/DELETE | `/api/inventory/snapshots/<pk>/` | Item rows (`warehouse_id`, `q`, `compare_to`, `in_stock=true`). Delete is superuser only |
| GET | `/api/inventory/snapshots/<pk>/export/` | `.xlsx` (Ringkasan / Per Item / Per Gudang), same params as detail |
| GET | `/api/inventory/stock-as-of/` | **Backdated** stock at 00:00 WIB of `date` (`warehouse_id`), reconstructed, rows flagged. superuser/manager |
| GET | `/api/inventory/stock-as-of/export/` | `.xlsx` of the same, with a *Catatan* column |
| POST | `/api/inventory/stock-in/` | Receive stock — **always zero-value**, ignores any `value` sent |
| POST | `/api/inventory/stock-out/` | Issue stock (FIFO); `reason` picks the GL account |
| GET | `/api/inventory/stock-out/reasons/` | Reason → account catalog, with live COA names |
| GET | `/api/inventory/sync/items/` | Paginated export for mobile |
| GET/POST | `/api/stock-opname/` | Physical count sessions |
| GET/PUT | `/api/stock-opname/<id>/` | Session detail |
| POST | `/api/stock-opname/<id>/complete/` | Finalize count |

### SOAP Templates
| Method | Path | Purpose |
|---|---|---|
| GET/POST | `/api/soap-templates/` | List/create (`?field=subjective\|objective\|assessment\|plan`) |
| GET | `/api/soap-templates/sample/` | Download blank import template |
| POST | `/api/soap-templates/import/` | Bulk import from Excel |
| GET | `/api/soap-templates/export/` | Download all as Excel |
| GET/PUT/DELETE | `/api/soap-templates/<id>/` | Detail |

### Assessment Codes (ICD-10)
| Method | Path | Purpose |
|---|---|---|
| GET/POST | `/api/assessment-codes/` | List/create (`?search=`) |
| POST | `/api/assessment-codes/import/preview/` | Preview Excel import |
| POST | `/api/assessment-codes/import/confirm/` | Confirm import |
| GET/PUT/DELETE | `/api/assessment-codes/<id>/` | Detail |

### Promotions
| Method | Path | Purpose |
|---|---|---|
| GET/POST | `/api/promotions/` | List/create |
| POST | `/api/promotions/validate/` | Check promo eligibility |
| GET/PUT/DELETE | `/api/promotions/<id>/` | Detail |

### CRM
Two things behind one prefix. `crm_page.py` is the **patient directory** (the
`/patients` page); `crm_dashboard.py` is the **relationship view** (the `/crm`
page). Both read the same `PatientCRMProfile`, so visit counts can't disagree.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/crm/patients/` | Patient CRM list (`?q=`, `?tier=`, `?page=`) |
| GET | `/api/crm/patients/<patient_no>/` | CRM detail |
| GET | `/api/crm/dashboard/` | 30-day summary + deltas, activity buckets, demographics, top treatments/products, upcoming birthdays, and the recent-visitor list. `?recent_days=` (1-90, default 7) widens **only** that list — the 30-day summary window is fixed so the headline figures stay comparable. Each recent row carries `days_ago`, computed in Jakarta, which drives the recency colours on `/crm/activity` |
| GET | `/api/crm/patients/<patient_no>/profile/` | Relationship profile — visits collapsed to treatments + products, favourites, birthday, message context |
| GET/POST | `/api/crm/message-templates/` | WhatsApp template CRUD (+ `placeholders` legend) |
| GET/PUT/DELETE | `/api/crm/message-templates/<id>/` | Template detail |
| POST | `/api/crm/message-templates/<id>/render/` | Fill `{placeholder}` tokens for one patient |
| GET/POST | `/api/admin/tiers/` | Tier CRUD |
| GET/PUT/DELETE | `/api/admin/tiers/<id>/` | Tier detail |

Three constraints in `crm_dashboard.py` worth reading before editing it:
- **Days are cut in `Asia/Jakarta`**, not `timezone.now().date()` — this is
  clinic-facing, so a 22:30 WIB checkout belongs to that day.
- **A visit is a non-voided invoice.** Patients still in the queue have none
  yet, so today's list unions in open `ActivePatient` rows flagged `in_clinic`.
- **`/api/crm/dashboard/` must stay declared before `/api/crm/patients/<str:patient_no>/`**
  in `urls.py` or 'dashboard' is read as a patient number.

A template is text with `{token}` placeholders substituted by
`services/message_templates.py`; an unknown token is left intact rather than
blanked, so a typo is visible in the preview instead of silently deleting a word.
Copying a rendered template by hand needs no consent flag — only the **blast**
path below does.

### WhatsApp (OpenWA gateway)

The gateway is **a separate Node service**, not part of Django: OpenWA
(github.com/rmyndharis/OpenWA), default port 2785, `X-API-Key` auth. Django
holds the key, decides who gets a message, and records what was sent. It never
speaks to WhatsApp itself. `services/whatsapp_gateway.py` carries the full route
map and is dependency-free `urllib`, so a gateway that is down or misconfigured
can never break `manage.py migrate`.

| Method | Path | Purpose |
|---|---|---|
| GET/PUT | `/api/whatsapp/settings/` | Gateway URL, key, pacing, guard rails. The key is **never** returned — only `api_key_set`/`api_key_hint` |
| GET | `/api/whatsapp/status/` | Gateway health + session state. Never raises; unreachable is a normal pre-setup state |
| POST | `/api/whatsapp/session/<action>/` | `create` \| `start` \| `stop` \| `logout` \| `qr` |
| POST | `/api/whatsapp/test-message/` | One message to a typed number. Skips opt-in by design — it is not a patient |
| GET | `/api/whatsapp/segments/` | Audience catalog with live eligible counts |
| POST | `/api/whatsapp/blasts/preview/` | Resolve audience + render a sample. Writes nothing |
| GET/POST | `/api/whatsapp/blasts/` | History / send |
| GET | `/api/whatsapp/blasts/<id>/` | **Syncs from the gateway, then returns** — see below |
| POST | `/api/whatsapp/blasts/<id>/cancel/` | Stop the remaining messages |
| PATCH | `/api/patients/<no>/wa-opt-in/` | Consent toggle. Audit-logged |

**A blast has no background worker.** OpenWA's `send-bulk` is asynchronous — it
takes ≤100 messages, returns a `batchId`, and delivers them with a delay. So
POSTing a blast writes every recipient row and dispatches the first chunk; the
**detail endpoint is what advances it**, reconciling the current batch and
dispatching the next chunk when it drains. The page polls, so a blast survives a
Django restart: all state is in the two tables plus the gateway. Do not add
Celery for this.

**Four guard rails, all server-side and none overridable from the UI:**
- `Patient.wa_opt_in` — False for everyone by default, and deliberately *not*
  backfilled. Consent the patient never gave is not consent.
- a usable Indonesian mobile (`normalize_phone`); a landline or typo is dropped,
  never guessed at
- `per_patient_cooldown_days` — overlapping segments are normal, two messages in
  one day is how a number gets reported
- `daily_send_cap` and Jakarta-local quiet hours

`services/wa_audience.py` owns the segments and reports the whole funnel
(`matched → opted_in → unusable_number → in_cooldown → eligible`) so the UI can
explain why a 1.115-patient segment sends 6 messages.

⚠️ OpenWA is an **unofficial** gateway built on reverse-engineered clients. Its
own README states it is not approved for regulated-compliance use (healthcare
included) and carries a non-zero risk of WhatsApp restricting the account. The
conservative pacing defaults exist because of that.

### HR
| Method | Path | Purpose |
|---|---|---|
| POST | `/api/hr/attendance/clock-in/` | Clock in |
| POST | `/api/hr/attendance/clock-out/` | Clock out |
| GET | `/api/hr/attendance/` | Records (`?staff_id=`, `?date_from=`, `?date_to=`, `?status=`) |
| GET | `/api/hr/attendance/summary/` | Summary (`?staff_id=`, `?month=`) |
| GET/POST | `/api/hr/shifts/` | Shift CRUD |
| GET/POST | `/api/hr/schedules/` | Staff schedule |
| GET | `/api/hr/performance/` | Aggregated performance |
| GET | `/api/hr/performance/daily/` | Per-day breakdown |
| GET | `/api/reports/dashboard/` | Dashboard analytics |

### Admin CRUD
All under `/api/admin/` — require `superuser` or `manager` role:
`doctors/`, `patients/`, `treatments/`, `treatment-packages/`, `beauticians/`, `users/`, `treatment-categories/`, `accounts/`, `site-config/`

### Tickets
| Method | Path | Purpose |
|---|---|---|
| GET/POST | `/api/tickets/` | List/create (`?status=`) |
| GET/PUT/DELETE | `/api/tickets/<id>/` | Detail |
| POST | `/api/tickets/<id>/images/` | Attach image |

---

## View Files (`managementsys/views/`)

| File | Endpoints contained |
|---|---|
| `auth_views.py` | Login, logout, user list, profile, theme |
| `activity_log_page.py` | Activity log read API + filter metadata |
| `system_status_page.py` | `/api/system/health/` and `/api/system/status/` |
| `patient_page.py` | Search, create+checkin, queue, appointment add, treatment session, status update, sync |
| `medical_record_page.py` | MedRec by patient |
| `medical_record_history.py` | Archive list (paged + sorted), detail, and the amend path |
| `photo_page.py` | Photo upload + list |
| `billing_page.py` | Billing queue, complete billing |
| `invoice_page.py` | Invoice CRUD, export, import |
| `inventory_page.py` | Item CRUD, warehouse, stock-in/out, batches, sync, import |
| `stock_opname_page.py` | Physical count sessions |
| `soap_templates_page.py` | Template CRUD, import, export |
| `patient_notes_page.py` | Notes CRUD |
| `assessment_codes_page.py` | ICD-10 CRUD, two-phase import |
| `promotion_page.py` | Promotion CRUD, validation |
| `crm_page.py` | CRM list/detail, tier CRUD |
| `hr_attendance_page.py` | Clock-in/out, records, summary, shifts, schedules |
| `hr_performance_page.py` | Performance + daily |
| `package_page.py` | Patient packages |
| `reports_page.py` | Dashboard |
| `tickets_page.py` | Tickets + images |
| `admin_views.py` | Admin CRUD for all entities |
| `reservations_inbox.py` | Online reservation worklist, patient linking, manual sync |

---

## Serializers (`managementsys/api/serializers.py`)

50+ serializers in one file. Key patterns:
- `SerializerMethodField` extensively used for computed properties (names, URLs, totals)
- `request.build_absolute_uri()` used for all image/file URL fields — requires `context={'request': request}`
- Nested serializers for related objects (e.g., TreatmentPackageItem inside TreatmentPackage)
- Two-tier serializers: `*ListSerializer` (lighter, for lists) + `*DetailSerializer` (full data)
- `InvoiceCreateSerializer` validates at least one line item is provided
- `AppUserAdminSerializer` exposes write-only `pin` field, validates 6 digits exactly
- `ChartOfAccountsSerializer` validates account_number falls in correct range per account_type

---

## Key Business Logic

### Patient Flow (ActivePatient status codes)
| Status | Meaning |
|---|---|
| 1 | Waiting / Checked in |
| 2 | With doctor (consult) |
| 3 | Treatment queue (ready for beautician) |
| 4 | In treatment |
| 5 | Ready for billing |

### Changing beautician mid-treatment (`BeauticianAssignment`)

A visit at status 4 can be handed to another beautician. `BeauticianAssignment`
(migration 0120) holds one row per hand-over; the open row (`ended_at IS NULL`)
is the beautician the queue shows, closed rows are the history. All rules live in
`services/beautician_assignment.py`.

- **`TreatmentSession.beautician` is never rewritten.** A session belongs to
  whoever started it and HR performance credits from it; overwriting it would
  hand the outgoing beautician's work to the incoming one. Treatments added after
  a hand-over are new sessions under the new beautician.
- **Busy/free comes from open assignments** on status-4 visits. Visits with no
  assignment rows (predating 0120, which backfilled live ones) fall back to their
  sessions. `_release_beauticians` delegates to `release()`, which also closes
  the open row — keep every visit-ending path calling it.
- `patient_no`/`guest_name` are copied onto the row because `ActivePatient` is
  deleted when the visit closes; the history must outlive it.

Covered by `tests/test_beautician_reassign.py`.

### Invoices kept out of the journal (`posting_status='excluded'`)
Carried-over visits were often paid days earlier and already booked into the GL
by manual journal. `mark-paid` with `exclude_from_journal: true` records the sale
(sales history, CRM, the patient's record) without posting it twice:

- The sweep selects only `'unposted'`, so an excluded invoice is never journaled.
- Void/edit write memo entries only for `'posted'`, so they write none here.
- `sales_returns.validate_invoice` **refuses** a return against one — it would
  reverse revenue CPMS never booked. Refund by hand, like the sale.
- A visit with no treatments gets no Rp 0 invoice; it is closed with a
  `PatientNote` instead.

The value exists on `Invoice` only (`INVOICE_POSTING_STATUS_CHOICES`, migration
0119, a SQL no-op). The shared `POSTING_STATUS_CHOICES` is unchanged.

**iPos history uses the same state.** `IPOS-*` invoices were kept out of the GL
by policy only — they sat `'unposted'`, so the sweep (which never checks the
prefix) would journal them and draw CPMS stock, and the admin dashboard counted
~25k as *Faktur Tertunda*. `manage.py exclude_ipos_invoices [--apply]` flips the
unposted ones with no ledger rows to `'excluded'` (posted or inconsistent ones
are listed, never touched); `import_ipos_data` now creates them excluded. The
sales report labels them *Impor iPos* rather than *Dicatat manual*. A draft
preview staged before the flip is refused at commit by
`journal_preview.ExcludedDocumentError` — the freshness fingerprint does not read
`posting_status`. Covered by `tests/test_exclude_ipos_invoices.py`.

### POS invoice lines on the wrong item (migrations 0124–0127)
Until Medya-Cashier 1.0.29.0 the POS sent a line's local SQLite rowid as `item_id` for items
picked from its **local** list, so the server booked some POS lines (from about
2026-10-17) against **another item**: same price, quantity and total, wrong item. Lines
picked from the POS's **online** search were sent with the server id and are correct.

**Do not build a repair from the cashier's Excel export.** Before the fix in the POS's
`GetInvoiceLines`, the export read a line's code and name by joining
`items.id = invoice_items.item_id`, so every online pick came out as whichever local item
owned that rowid. That looks exactly like the bug, but the server is right and the export
is wrong. The ground truth is `invoice_items.item_code` in the cashier's raw `cashier.db`.

That is what happened here. `0124` (commit 39d09a4) re-pointed 1,249 lines from such an
export, and production ran it on 2026-12-02. About 340 of those lines had been correct, as
a price check shows (Cefixime Rp 5,600 became Collagen Volume Rp 3,500,000). 0124 is now a
**no-op**. `0125_undo_pos_item_id_repair` restores every line it changed, read from 0124's
own `AuditLog` rows (`metadata.repair = 'pos_item_id_repair_20261202'`, kept as evidence).
It only touches lines that still carry 0124's item on unposted invoices, and writes
`..._undo` audit rows. On a database that never ran 0124 it does nothing. Covered by
`tests/test_pos_item_id_repair.py`.

The real repair comes from the cashier's database export
(`cashier-db_LAPTOP-KJC23VS1_20261202_192617.zip`, cashier 1.0.32.0 → *Export Database*):
**0126** fixes 2026-12-02 (21 lines) and **0127** fixes everything before it (1,896 lines on
1,075 invoices, 2026-10-17 → 12-01). Both pair lines by the cashier's `invoices.server_id` and
then by position. A line is repaired only when the server line carries exactly the cashier's
local rowid, which is the bug's signature. The correct item is the stored `item_code`,
resolved against the server's `InventoryItem.code`, never the cashier's stale `api_id`. 0127's
rows are in `data_fixes/pos_item_ids_cashierdb_before_20261202.json`. Both re-check every row
(the line still wrong, the invoice unposted, the code still resolving to the same item), write
one tagged `AuditLog` per invoice, and reverse cleanly. Tests:
`tests/test_pos_item_id_repair_0127.py`.

Still open (not the rowid bug, deliberately left out of 0127):
- 49 *treatment* lines whose server item differs from the POS code (Botox/BOTOX,
  Skinbooster variants, …);
- one posted invoice, INV/05102026/016;
- 4 `Isotret` lines whose code no longer exists on the server.

### POS item repair from the cashier database (0126 / 0127)
0124 was built from a cashier *Excel export* whose item column was itself wrong for
online-picked lines, so it was withdrawn and undone (0125). The real repair reads the
cashier's `cashier.db` (Medya-Cashier *Export Database*): each sent cashier invoice carries
the server `Invoice.id` (`invoices.server_id`); lines pair by position, checked on qty and
price; the truth is the cashier's stored `invoice_items.item_code`, resolved against
**prod** `InventoryItem.code` (exact, then unique case-insensitive) — never the cashier's
`items.api_id` (that till last synced items on 2026-10-16).

- `0126_fix_pos_item_ids_from_cashierdb_20261202` — **2026-12-02 only**: 21 of 77 item
  lines on 11 invoices (all 30 paired, 0 mismatches). Rows embedded in the migration.
- `0127_…_before_20261202` — earlier dates, local-pick lines (built by another session on
  0126's shape; data in `data_fixes/`).

Both apply a row only while the line still carries the wrong item, its invoice is not
posted, and the code still resolves to the recorded item; one `AuditLog` per invoice
(`metadata.repair` = the migration's tag, `lines` = `[{line_id, from_item_id, to_item_id,
from_code, to_code}]`); reversing restores from those rows. Dry-run on a restored copy of
the 2026-12-02 19:14 prod dump: 21 repaired, rerun no-op, reverse + re-apply clean, and an
independent re-pair found 77/77 lines matching. Covered by
`tests/test_pos_item_id_repair_0126.py` (guards via synthetic rows).

### Transaksi Bermasalah (`ProblemTransaction`, migration 0133)
`services/problem_transactions.py` (rules) + `views/problem_transactions_page.py` (role gate,
branch scope, JSON). Medya-Cashier uploads a sale it cannot send. It is stored verbatim
(`payload` = header + lines with code/name + tenders, `till_problems` = the till's
diagnosis) and is **not a sale** until resolved: no ledger, stock, CRM or dashboard.
`(till_machine, till_invoice_number)` is unique. Re-upload refreshes an open entry. A
settled entry is returned unchanged, so the till can mark it handed over either way.

| Method | Path | Purpose |
|---|---|---|
| GET/POST | `/api/problem-transactions/` | List (`status` open/resolved/rejected/all, `q`, `page`, + `counts`) / upload |
| GET | `/api/problem-transactions/status/` | Till read-back: `machine` + comma-separated `numbers` |
| GET | `/api/problem-transactions/<pk>/` | Entry + `diagnose()` (draft with codes resolved, problems) + duplicate candidates |
| POST | `.../<pk>/resolve/` | `{invoice, confirm_not_duplicate, note}` → `create_invoice` |
| POST | `.../<pk>/link/` \| `.../<pk>/reject/` | Already on the server (`invoice_id`) / not a sale (`reason` required) |

Roles: `superuser`, `manager`, `cashier` (`UPLOAD_ROLES`).

- **Resolve uses the create path itself.** `InvoiceCreateView.post` is now a thin
  wrapper over `invoice_page.create_invoice(request, payload, branch=…)`. Resolve calls
  it inside one transaction with the entry `FOR UPDATE`, so two people cannot both book
  it. It forces `datetime` = the sale's moment, `till_invoice_number`, the till's cashier
  and the entry's branch, and drops `active_patient_ids`. A line with neither `item_id`
  nor `treatment_id` is refused. Otherwise the create endpoint would accept it as free
  text.
- **Duplicates** (`duplicate_candidates`, `DUPLICATE_WINDOW` = 5 min). A candidate is a
  non-voided invoice with the same `Invoice.till_invoice_number`, **or** one within the
  window with the same patient (case-insensitive) or grand total. Same number **and**
  within the window means `same_sale`: 409 even when confirmed, and the entry must be
  linked. Any other candidate returns 409 `needs_confirmation` until
  `confirm_not_duplicate`. Time alone is deliberately not a match (on 2026-12-15, 648 of
  757 sales had a neighbour within 5 min). Two tills number their days independently, so
  the number alone is not proof either.
- `Invoice.till_invoice_number` (indexed, not unique) is set by `create_invoice` from
  the payload. Medya-Cashier sends it from 1.0.35. Link stamps it on the linked invoice
  if blank.

Tests: `tests/test_problem_transactions.py`.

### Till item lookup (`GET /api/pos/items/`)
`views/pos_items_page.py`. `?warehouse_id=&code=` (exact, case-insensitive) | `&search=`
(code/name, ≤50, exact code first) | neither (whole active catalogue). Active items only.
**Ranking is case-sensitive exact → case-insensitive exact → the rest.** Codes differ by
case alone (`BOTOX` Rp 1.500.000 / `Botox` Rp 750.000, `MICRO BOTOX` / `Micro Botox`,
`LHALA PEEL` / `Lhala Peel`), and tills ≤ 1.0.35 take the first row matching ignoring
case. With the old tie, billing `BOTOX` moved Botox's price onto the till (2026-12-17).
Each row: catalogue fields + `available_quantity` (null for a service) + `sellable`
(a service always; a physical item only with a warehouse and free quantity > 0).
The quantity is `free_quantities()` — the bulk form of `stock_reconciliation.free_quantity`,
the sale guard's own figure — so "sellable" here and "accepted" at invoice create cannot
disagree (`tests/test_pos_item_lookup.py` takes an item to exactly 0 and checks both).
Used by the Medya-Cashier till and the web `/pos`. Unknown or inactive warehouse → 400.

### Auto-Generated IDs
- `patient_no`: `{initial}{6-digit-counter}` e.g. J000001
- `medrec_id`: `MR-{patient_no}-{YYYYMMDD}-{N}` e.g. MR-J000001-20260601-1
- `invoice_number`: `INV-{YYYYMMDD}-{N}` e.g. INV-20260601-3. `N` is the day's **highest**
  suffix + 1 (not a count — a count reissues a number after any gap), and `Invoice.save`
  retries with the next number, each attempt in its own savepoint, when the insert hits
  the unique constraint on `invoice_number` (concurrent creates). Any other
  `IntegrityError` still raises. Covered by `tests/test_invoice_numbering.py`.
- `ticket_no`: `TKT-{YYYYMMDD}-{NNNN}`

### Treatment ↔ InventoryItem Mirror
When a `Treatment` or `TreatmentPackage` is saved, a mirror `InventoryItem` (is_service=True) is auto-created/updated via `save()`. Use `TreatmentQuerySet.delete()` to ensure cascade deletion.

### Inventory ↔ GL boundary
Only **one door** puts value into inventory: `PurchaseInvoice`. It creates batches
directly (`views/accounting_page.py`), sets `value`, stamps `purchase_invoice`, and
posts Dr Persediaan / Kr Hutang-vendor.

`StockInView` is the other way in and it is **quantity-only** — it ignores any
`value` in the payload and writes `value=0`. It posts no journal, so a value here
would inflate the balance sheet with no credit and then surface later as FIFO COGS
on the way out. A zero-value batch costs nothing to issue, which is correct: the
clinic never recorded paying for it.

`StockOutView` captures the FIFO cost at deduction time (it cannot be recomputed —
the batches have moved on) and stores the operator's `reason`.
`StockOutLog.REASON_ACCOUNTS` maps reason → account; `_stock_out_posting_status`
marks a row `posted` up front when it has nothing to journal (a transfer, or a
zero-cost draw) so the sweep stops reconsidering it every run.

`InventoryDashboardView` classifies stock **per item across warehouses**, not per
warehouse row — `min_stock` belongs to the item. `LOW_STOCK_WARN_RATIO = 1.2`
defines the amber band and is mirrored in the frontend's `inventoryTypes.ts`.

Covered by `tests/test_inventory_module.py`.

### Stock snapshots

`StockSnapshot` + `StockSnapshotLine` (migration 0122), driven by
`services/stock_snapshot.py`. A snapshot freezes every physical item's quantity
and value per warehouse — plus a copy of its master fields (code, name, category,
price, min stock) — and the ledger balance of the inventory account 1300000, in
one transaction (REPEATABLE READ when it owns the transaction).

- **A snapshot is stored, never reconstructed** — it is the exact batch state at
  one instant. Unattended daily capture is `manage.py take_stock_snapshot
  --once-per-day` from a scheduled task (no background worker exists). For a day
  nobody snapshotted, use the backdated view below.
- **The GL comparison explains the timing gaps and nothing else.** Purchases
  and returns put stock on the shelf before the run debits 1300000
  (`unposted_purchase_value` includes unposted returns' `cogs_reversed`);
  stock-outs and sales take it off before the run credits it
  (`unposted_stock_out_value` includes unposted moved sales' `InvoiceItem.cogs`).
  `unexplained_difference` = batch value − (GL + in − out) is computed on read,
  not stored.
- Value uses `inventory_page._batch_value_expr` — the same rule as
  `StockLevelView` — and the GL figure is summed from `LedgerEntry`, not
  `ChartOfAccounts.balance`.
- **An item flagged `is_service` is included whenever it holds a batch**
  (`stocked_items_q`). One did on 2026-11-30 — Rp 3.15M that both views had
  silently dropped.

**Backdated view** — `services/stock_as_of.py`, `GET /api/inventory/stock-as-of/`.
Stock at 00:00 WIB of any day, *reconstructed* rather than read back:

- **Quantity is anchored on today:** batches on hand now minus every `applied`
  kartu-stok movement dated that day or later. Not summed forward from the first
  record — on real data ~1 item in 6 has a kartu stok that does not add up to its
  batches, and a forward sum would carry that error onto every date. Anchored,
  the error sits before the item's oldest movement; the item is flagged with
  `history_gap`. As of tomorrow the result equals the batches exactly.
- **Value is the newest units** of the batches dated before the day, each at its
  own unit cost. FIFO issues oldest-first and restock refills newest-first, so
  what remains is always the newest units — no per-movement cost is needed. On
  2026-11-30 this reproduced the actual value of all 336 item×warehouse groups to
  the rupiah. `uncovered_quantity` (more units than those batches could hold)
  and negative quantities only occur on `history_gap` items.
- **Dates are document dates**, as on the kartu stok and the ledger. Only a legacy sale
  (saved before 0130, not journalled) has not moved the batches; it is reported
  as `pending_quantity`, not deducted. A production ingredient drawn "from any
  warehouse" is attributed to the item's oldest batch's warehouse.
- Before the first batch (`first_batch_date`) CPMS held no stock and the figures
  are only the gaps; the response says so (`before_first_batch`).
- It rebuilds every stocked item's kartu stok: ~8 s for 612 items.

Covered by `tests/test_stock_snapshot.py` and `tests/test_stock_as_of.py`.

### Merged warehouses (`Warehouse.merged_into`, migrations 0128/0129)
0129 folded Farmasi into Utama: every FK to the source warehouse, found from the
model registry (not a list), is re-pointed — except `StockSnapshotLine` and
**unposted `IPOS-*` invoices** (they would count as pending sales against Utama
and the till would refuse items; prod had not run `exclude_ipos_invoices` as of
2026-12-02). Farmasi's stocked items are placed in Utama's opname template section
`EKS GUDANG FARMASI`. A sale path that receives a warehouse id must call
`.resolve()` / `Warehouse.resolve_id()` so a stale client (Medya-Cashier's
`DefaultWarehouseId`) is redirected rather than refused; today that is
`pos_items_page` and invoice create/update. `WarehouseSerializer` makes
`merged_into` read-only and refuses `is_active=True` on a merged warehouse.
Reversible from its `AuditLog` row. Dry-run on the 2026-11-27 prod copy: 25,581
rows moved, 142 items in the new section (9 from other sections), reverse exact.
Covered by `tests/test_warehouse_merge.py`.

### Real-time sale stock (migration 0130)
A sale moves stock **when it is saved**, not when it is journalled — the journal
runs monthly, opname daily. `services/sale_stock.py`:

- `apply_invoice_stock(invoice)` draws FIFO for each physical line and stores
  `InvoiceItem.cogs` + `stock_shortfall`, then stamps `Invoice.stock_moved_at`.
  Called from invoice create and import, billing complete and mark-paid. It
  skips voided and `excluded` invoices.
- `Invoice.stock_is_out` = moved **or** posted (a legacy sale drew at posting).
  Edit and void restock only when it is true. An edit redraws only when the
  `(item, qty)` signature or the warehouse changed — otherwise the stored cost is
  carried to the re-created lines (`_carry_line_costs`), so a re-sent PATCH moves
  nothing. A redraw on a **posted** invoice writes the FIFO-restock / COGS memo
  legs from the stored cost.
- Returns: `apply_return_stock` restocks on save when the sale's stock is out
  and stores `cogs_reversed`; `take_back_return_stock` reverses it on void,
  posted or not.
- `build_invoice_legs` / `build_sales_return_legs` book the **stored** cost when
  `stock_moved_at` is set (not an estimate). A legacy document still draws at
  commit and is stamped there. The preview fingerprint includes the stored line
  costs, so an edit between preview and commit is caught.
- Backlog: `manage.py apply_pending_sale_stock [--apply] [--show N]` moves
  legacy unposted sales and returns, oldest first, in one transaction (dry run
  rolls back). It skips unposted `IPOS-*` (run `exclude_ipos_invoices --apply`
  first), `excluded`, and physical sales with no warehouse; writes one
  `AuditLog` (`metadata.repair='apply_pending_sale_stock'`).

Tests: `tests/test_realtime_sale_stock.py`; legacy behaviour is pinned through
the `_as_pre_0130` helper in `tests/test_journal_preview.py`.

The backlog body now lives in `services/legacy_backlog.py`
(`exclude_ipos_targets` / `exclude_ipos` / `apply_pending_backlog`), which the two
commands and the 0134 baseline share.

### Stock opname differences (`StockReconciliation`, migration 0134)
`services/stock_reconciliation.py`. `create_cases(session, actor, book=None)` runs on
completion. It makes one case per differing row and **applies it immediately**
(`_apply`):
- **Shortage:** `_fifo_deduct`. A shortfall is noted on the case.
- **Surplus:** an `InventoryBatch` at `latest_purchase_unit_cost`, dated the case's day.
- **Status:** `resolved` at once, with `treatment = DEFAULT_TREATMENT` (correction →
  5000900).
- **Dates:** `adjustment_date` = the session date, capped at today in Jakarta.
- **Posting:** `posting_status` is `unposted` when value > 0, else `posted`.

`set_treatment` switches cogs ↔ correction until posted. A posted case is refused, so
use a correction journal. A legacy `open` case is applied on its first switch.
`supersede_open_cases` closes open cases when a newer count of the warehouse replaces
them (`superseded`, never journalled). `is_loss` on `StockOpnameItem` no longer does
anything. The kartu stok lists a ticked row only for sessions with no case
(pre-0123).

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/inventory/reconciliation/` | `status=pending` (default: open, or resolved + unposted) \| `open` \| `resolved` \| `superseded` \| `all`; `q`. Returns `pending_count`, `treatments` |
| POST | `/api/inventory/reconciliation/resolve/` | `{ids, treatment, notes?}`. Sets the account and moves no stock. Per-id `errors` |

**EVA baseline (0134).** `services/opname_baseline.py` and the `manage.py opname_baseline
[--apply] [--export x.xlsx]` command. Inputs:
- the rows: `data_fixes/eva_opname_20261211.json`
- the builder, with every manual mapping: `data_fixes/build_eva_opname_20261211.py`

It runs in one transaction:
1. Exclude unposted `IPOS-*`, then apply the pending sale backlog.
2. Plan the count:
   - book at 10:30 = on hand now − applied movements after `counted_at`
   - unlisted Utama items → 0
   - `GR-` items and `protect` rows are skipped
3. Create and complete a session through `create_cases(book=…)`.
4. Self-check against the expected stock now.
5. Write one AuditLog row (`eva_opname_baseline_20261211`).

The migration calls `apply()` inside a savepoint. It catches every error, so a
failure is logged and does not block `migrate`. It cannot be reversed: restore the
backup. On the 12-02 prod copy:
- 220 differences: shortage Rp 40.9M, surplus Rp 13.2M
- 0 mismatches and 0 pending units after the run
- about 20 s

### FIFO Inventory
`InventoryBatch` tracks stock by batch. Stock-out deducts from oldest batch first (ordered by `input_date`).
Restock (`_fifo_restock`) refills **newest-first**, so reversing and re-posting the same line can shift COGS
between batches when an item has batches at differing unit costs. Exact reversal would need per-line batch tracking.

### Invoice Edit = Reverse + Re-post
`PUT/PATCH /api/invoices/<pk>/` replaces line items wholesale (any `item_id`, quantity, price, discount_pct).
It reverses everything the original posting did — payment, revenue, FIFO stock, COGS, treatment materials,
package sales/redemptions — then re-applies it for the new lines. Stock moves at once whether or not the
invoice is posted (see "Real-time sale stock"). Reversals are written as opposite-side
`LedgerEntry` rows, so both the original and the correction stay in the journal.
`DELETE` (void) reverses without re-posting.

`notes` (the till's *Keterangan*, ≤500 chars, trimmed) is accepted on edit too: absent leaves it
alone, blank clears it, and it has no accounting effect — a notes-only PATCH rebuilds no lines and
moves no stock. Until 2026-12-10 the update serializer had no `notes` field, so a note corrected on
the till was silently dropped. `GET /api/invoices/?q=` also matches `notes`.
Covered by `tests/test_invoice_notes.py`.

Two constraints worth knowing:
- An edit is **refused** (400) when a treatment package sold by the invoice has been redeemed on a *different*
  invoice — reversing the sale would cascade-delete that redemption.
- `_post_accounting` and `_reverse_accounting_instances` must stay mirror images. If you add a side effect to
  one, add it to the other, or edits and voids will silently corrupt balances.
  Covered by `tests/test_invoice_edit.py` (create → edit → void must return every balance and batch to baseline).

### Renumbering a patient

`Patient.patient_no` is the primary key, so changing it is **not** a field edit.
`PatientSerializer.update` refuses a changed `patient_no` and
`services/patient_renumber.py` is the only way in.

**Why the refusal matters.** Assigning a new pk and calling `save()` does not
rename anything: Django's `UPDATE ... WHERE pk = <new>` matches no row, falls
through to an `INSERT`, and the clinic ends up with a duplicate chart plus an
orphaned history. That path was open until this was added.

**Why it exists.** The clinic reconciles against an external system. When that
system is the authority on a patient's number, the local copy has to be
corrected rather than a second chart created.

Three things make the rename safe:

- **One transaction.** Django creates every FK to `Patient` as
  `DEFERRABLE INITIALLY DEFERRED`, so the parent key can move before the
  children and the constraints are checked once, at commit.
- **`SELECT … FOR UPDATE` on the patient row first.** PostgreSQL takes a
  `FOR KEY SHARE` lock on a parent row when inserting a child that references
  it, and `FOR UPDATE` conflicts with that. Without the lock, a check-in
  happening *during* the rename could be written against the old number after
  the sweep had passed that table, and be left dangling.
- **The tables are discovered, not listed** — `Patient._meta.related_objects` at
  call time. An FK added next year moves with it. A many-to-many to `Patient`
  (there is none today) raises rather than being silently skipped.

**`medrec_id` is rewritten too.** It embeds the patient number
(`MR-J000001-20260601-1`), so leaving it would show a stranger's number on the
chart. The old→new mapping is stored in the `AuditLog` row's `metadata`, because
a record number already printed on paper stops resolving. Collisions (the target
number belonged to a chart renamed away earlier) are detected and reported as a
validation error rather than left to blow up as a unique-constraint violation.
The date parsers (`crm_dashboard._medrec_date`, the med-rec serializers) scan for
the 8-digit part rather than splitting positionally, so the rewrite does not
disturb them.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/admin/patients/<no>/renumber/` | Preview: how many rows in which tables would move. Writes nothing |
| POST | `/api/admin/patients/<no>/renumber/` | Body `{new_patient_no}`. Performs it, returns a per-table summary |

**Admin (superuser) only** — deliberately narrower than the rest of the patient
edit page (`/patients/:patientNo/edit`), which every manager and doctor uses. Covered by `tests/test_patient_renumber.py`, whose
load-bearing test walks the model metadata to assert **no row anywhere** still
points at the old number.

### Amending a finalized medical record

A finalized `MedRec` is a signed clinical document, so
`PATCH /api/medical-records/history/<medrec_id>/` is deliberately narrower than
the drafting endpoint next to it:

- **Two roles only** — `superuser` and `doctor` (`EDITOR_ROLES`). A manager runs
  the clinic; they do not sign the note.
- **Clinical content only.** `EDITABLE_FIELDS` is the SOAP block, the regimen and
  the treatment text. `patient_no`, `doctor_id`, `medrec_id` and `status` are not
  in it, so an amendment can never move a note onto another patient's chart or
  quietly return a finalized record to draft.
- **Every changed field is logged with its previous value.** One `AuditLog` row
  per amendment, `source='app'`, carrying `field: before -> after` for each
  change (values abbreviated to 80 chars so the row stays readable). A later
  reader relies on the clinical content, so "who changed what" has to survive the
  edit. A PATCH that changes nothing writes **no** row — an audit trail full of
  non-edits makes the real ones harder to find.

Sorting the list by visit date cannot use `medrec_id`: it starts with the patient
number (`MR-<patient_no>-<YYYYMMDD>-<n>`), so it orders by patient first.
`_with_date_key` annotates the embedded `YYYYMMDD` instead, which sorts
chronologically as a zero-padded string.

Covered by `tests/test_medrec_history.py`.

### Excel Import Pattern (two-phase)
1. POST file to `import/preview/` → returns rows for user review
2. POST confirmed rows to `import/confirm/` → writes to database
Used by: assessment codes, inventory items, SOAP templates.

### Vercel Dashboard Push
`vercel_push.py` POSTs events to `cpms-dashboard-api`, which feeds the web
dashboard and the Medya mobile app's Dashboard/Transactions screens:
- `ActivePatient` created → `checkin`
- `TreatmentSession` created → `in_treatment`
- `Invoice` created **or edited** → `invoice_completed` (same `invoice_number`; the dashboard keeps the newest)
- `Invoice` voided → `invoice_voided` (the dashboard drops the sale)
- `ActivePatient` deleted → `visit_closed` (`close:ap:<id>`, with `reason`), from the
  `VisitClosure` row the `post_delete` signal writes — see root CLAUDE.md, "Shared bills
  and visit closures". `checkin` / `in_treatment` carry `active_patient_id` so the
  dashboard can match the close to the visit; `invoice_completed` carries `patient_nos`
  (payer + shared-bill patients).

Config is `CPMS_VERCEL_URL` + `CPMS_INGEST_SECRET` — the same pair tickets and the
reservation poller use. (`VERCEL_INGEST_SECRET` is still read as a fallback; until
2026-12-01 it was the *only* name read, so a `.env` with just the documented key
pushed nothing.) Check the link with `manage.py test_vercel_push [--send]`.

**Invoice events are built on commit, from the committed rows.** Every create path
inserts the `Invoice` and only then `bulk_create`s its lines and split tenders, so
the signal calls `schedule_invoice_push` (`transaction.on_commit`). A create path
must therefore insert its lines **inside the same atomic block** — outside one,
`on_commit` fires immediately and the lines are missing (`_create_visit_invoice`
is atomic for this reason). The payload carries `items` and `payments` (one entry
per tender). `IPOS-*` imports and invoices older than `DASHBOARD_RETENTION_DAYS`
(40, equal to the dashboard's retention) are not pushed. A push never fails a
request. Covered by `tests/test_vercel_push.py`.

**Every event carries `payload.source_key`** — `ap:<ActivePatient id>`, `ts:<TreatmentSession
id>`, `inv:<number>`, `void:<number>` — and the dashboard replaces an event with the same type
and key (`cpms-dashboard-api/lib/events.js`). That is what makes re-sending a day safe.

**Re-sending a day:** `/settings/vercel-sync` (superuser) → `GET/POST /api/admin/vercel-sync/`
(`{date}`, default today in Jakarta, at most 40 days back), driven by
`services/vercel_sync.py`. It rebuilds the day's invoices, voids (dated that day, or of a sale
dated that day), treatment starts and visit closures, sends them in chunks of 25 to `/api/sync`,
and shows the clinic's figures beside the dashboard's. Check-ins of closed visits are rebuilt
from their `VisitClosure`; only visits closed **before migration 0132** left nothing to rebuild
from, and the page says so.
Every POST writes an `AuditLog` row (`action='SYNC'`). Covered by `tests/test_vercel_sync.py`.

---

## Online Reservations

> **Paused 2026-12-15.** The Vercel side (`reserve.html`, `admin.html` and the
> `reservations`, `reservation-sync`, `form-token`, `services`, `settings`,
> `closed-periods` functions) was removed to stay under the Hobby plan's
> 12-function limit; restore it from `cpms-dashboard-api` git history. Its tables
> are kept. `start-servers.bat` no longer opens the poller window. Everything on
> this side — models, the `/reservations` inbox, `poll_reservations` — is
> untouched; *Sync now* will report the link as down until it returns.

Bookings made on the public web form (`cpms-dashboard-api/public/reserve.html`)
become ordinary `Appointment` rows in the clinic's own database.

### The clinic collects; Vercel never pushes

The dashboard push in `vercel_push.py` works because Vercel is on the public
internet. The reverse is not true — this backend sits on a clinic LAN with no
public address — so reservations travel by **poll**:

```
manage.py poll_reservations --loop --interval 60
    GET  /api/reservation-sync    every row with pulled_at IS NULL
    write Appointment + ReservationRequest, per row, in its own transaction
    POST /api/reservation-sync    ack only what committed
```

**A row is acked only after its write commits.** Vercel keeps re-delivering
anything unacked, so a crash mid-batch costs a redelivery, never a booking —
and `ReservationRequest.external_id` is unique, which is what makes a
redelivery harmless. One malformed row is skipped and left unacked rather than
stranding the rest of the batch behind it.

The poller is a **separate window** in `start-servers.bat`, not a thread in
`apps.ready()`: closing it loses nothing, and one pass is idempotent, so
running the one-shot form by hand is the fastest way to test the link.

### The appointment is created on arrival, not on approval

The public form already enforces opening hours, slot capacity, the booking
window and its own rate limits before it accepts anything. By the time a row
reaches here **the slot is taken** — the clinic promised it. Holding bookings in
a pending tray would let reception double-book a time a patient already has, so
`/reservations` is a *worklist*, not a gate.

Imported appointments carry `source='online'` (read-only in the serializer — a
staff booking must not be able to pose as a web one) and `contact_phone`. The
schedule page paints them with `--accent-online` and an "Online" badge; origin
takes the left edge from status because status is readable from the badge on
the right and origin is not readable anywhere else.

**Check-in is not duplicated.** An online booking enters the queue through
`AppointmentCheckInView` like every other appointment — one door, one code path.

### Phone matching refuses to guess

`Patient.phone_number` is free text (`08123456789`, `0812-3456-789`,
`+628123456789` all appear), so no SQL predicate matches all of it. Both sides
are normalised through `whatsapp_gateway.normalize_phone` in Python, over a scan
of two small columns — a few milliseconds once a minute, and exact where a LIKE
would be a guess. Four outcomes, and only the first is automatic:

| `match_status` | Meaning | What happens |
|---|---|---|
| `matched` | Exactly one patient | Appointment is filed against that chart |
| `unmatched` | No patient has that number | Booked as a guest, phone kept on the appointment |
| `ambiguous` | Two or more patients | **Never resolved** — candidates handed to reception |
| `invalid_phone` | Not a readable Indonesian mobile | Guest, flagged for a human |

Two hits are never collapsed into one, for the same reason the bank reconciler
refuses an ambiguous match: a wrong link writes a stranger's visit into
somebody's medical record. `ReservationLinkPatientView` is how a human resolves
it, and it is **refused once the booking is checked in** — `ActivePatient` and
anything hanging off it were created against whoever the row said it was, and
re-pointing the appointment afterwards leaves the queue and the schedule
disagreeing about who is in the building.

### Vercel side

`api/reservation-sync.js` (staff secret, no origin allowlist — the caller is a
server with no `Origin` header). `reservations.pulled_at` / `clinic_ref` track
collection; the ack is idempotent via `WHERE pulled_at IS NULL`.

Covered by `tests/test_online_reservations.py`.

---

## Sales Returns

A return is a **separate document**, never an edit of the invoice. Using
`PUT /api/invoices/<pk>/` for a return would rewrite what the books said
happened on the sale date, erase the fact that goods came back at all, and leave
the CRM believing the patient simply bought less. `Invoice.is_voided` stays
False: the sale happened.

`SalesReturn` + `SalesReturnItem`, driven by `services/sales_returns.py`.

### Lifecycle — identical to an invoice

Created `unposted` with **zero ledger rows**, but the stock moves at once:
`apply_return_stock` restocks each restocked line on save and stores
`cogs_reversed`, which the journal run later books. The exception is a return
against a legacy sale that has not drawn yet (saved before 0130): it waits and
restocks at posting, like the sale. Registered as
the `'sales_return'` kind in `journal_sweep._gather_events`,
`journal_preview` (fingerprint / `build_legs_for` / `SOURCE_TYPE_BY_KIND` /
`MODEL_BY_KIND` / `document_label`) and `accounting_page._RUN_POSTERS`.

### The entry — the invoice's mirror

```
Dr  revenue per line     gross (price x qty, via _line_revenue_account)
Dr  Tax Payable          apportioned
Dr  Additional Charges   apportioned
    Cr  refund account   total_refund
    Cr  Sales Discount   the plug — discount being un-granted
```
plus, per restocked physical line: `Dr Inventory / Cr COGS` at the FIFO cost.

Revenue routes through the invoice's own `_line_revenue_account`, so a return
credits back exactly the account the sale debited.

### The refund is computed, never typed

`compute_refund` apportions the invoice-level discount, tax and charges **once,
against the returned subset as a whole**, in proportion to *net* line value (not
gross — two lines of equal list price where one carried a 50% line discount did
not contribute equally). A restocking fee or partial goodwill refund is a
separate expense/other-income entry; folding it into the total would misstate
revenue.

### Rules worth knowing

- **No edit.** Void and re-enter. A return is a physical event; amending one
  means the clinic is unsure what came through the door.
- **Voiding a return** takes the restocked units out again, posted or not; a
  posted one also gets a reversal memo via `reverse_legset(legset_from_entry(...))` — never by rebuilding the
  legs, which would re-run FIFO against today's batches.
- **A redeemed treatment package blocks the line** (`_package_block_reason`),
  mirroring the same refusal in the invoice-edit path.
- **A service is never restocked**, whatever the client sends.
- **Branch comes from the invoice**, not the request header: a refund booked
  into a different branch than the revenue it reverses leaves both wrong.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/invoices/<pk>/returnable/` | Per-line open quantities + block reasons |
| POST | `/api/returns/preview/` | What a proposed return would refund. Writes nothing |
| GET/POST | `/api/returns/` | List / create |
| GET/DELETE | `/api/returns/<pk>/` | Detail / void |

Covered by `tests/test_sales_returns.py` — the load-bearing test is that a full
return of an entire invoice returns every balance and every batch to baseline.

---

## Bank Reconciliation

`BankReconciliation` + `BankStatementLine`, driven by
`services/bank_reconciliation.py` and `services/statement_import.py`.

**Nothing here writes to the ledger.** A reconciliation is an assertion *about*
the books, never a change to them: a bank charge nobody recorded is fixed by
entering an expense, not by the reconciler inventing a journal line. If that
rule bends, reconciliation stops being evidence and becomes a second, unreviewed
posting path.

### Signs are normalised once, at the edge

A `LedgerEntry` on an asset account is a debit (in) or credit (out); a statement
is two columns whose names differ per bank. Both become one signed number —
**positive in, negative out** — via `signed_amount` and the import. Every
comparison downstream is plain arithmetic.

### Auto-matching refuses ambiguity

Two passes: same-date-same-amount, then amount within `AUTO_MATCH_WINDOW_DAYS`
(5). A line with more than one candidate is **left unmatched**, and a candidate
claimed earlier in the run is off the table. A wrong match balances the period
and hides a real discrepancy; an unmatched line is visible and gets dealt with.

The rule is deliberately **asymmetric**. One statement line with two candidate
book rows is refused — those rows are distinct records ("Setoran A" vs "Setoran
B") and picking one misattributes the clearing. Two identical statement lines
with one book row is *not* the same case: the lines carry no information that
distinguishes them, so one is matched and the other left over, which states the
discrepancy ("one Rp 500.000 deposit is missing from the books") in one line
instead of three loose ends.
`match_line` lets an operator force what the matcher refused, including a
different amount (a netted bank fee is real) — the summary surfaces the gap
rather than hiding it.

### Two different numbers, reported separately

- `difference` — ledger balance at period end minus the statement's closing
  balance. **The headline.** Explained by the two enumerable lists: statement
  lines with no book entry, and book entries with no statement line.
- `statement_drift` — whether the *imported lines* add up from the stated
  opening balance to the stated closing balance. Non-zero means the import is
  incomplete, and chasing `difference` before fixing it is wasted effort.

### Completing clears

`complete()` is refused unless `difference == 0` **and** nothing is unmatched on
either side — a closed reconciliation that does not balance looks finished, so
nobody returns to it. It stamps `LedgerEntry.reconciliation`, which is what
makes the next period correct: a cleared transaction is never offered again.
`reopen()` releases the stamps but keeps the matches.

Overlapping periods on one account+branch are refused at create time, for the
same reason.

**A completed reconciliation is evidence, so it holds the ledger down.**
Deleting an `AccountTransfer` hard-deletes its ledger rows (it has no void-memo
path), which would make a cleared row vanish from a closed period and silently
un-match a statement line. `AccountTransferDetailView.delete` therefore refuses
while any of its rows sit in a completed reconciliation — reopen it first. Any
new code path that *deletes* rather than reverses ledger rows needs the same
guard.

### Statement import

Two-phase like every other import here. `statement_import.parse` finds the
header row by name (statements carry preamble rows), accepts separate
debit/credit columns, a signed amount column, or an amount plus a direction
column, and handles both `1.234.567,89` and `1,234,567.89`. **An unsigned amount
column with no direction is rejected, not guessed** — guessing reverses half a
statement. `'K'` is likewise rejected: kredit in some exports, keluar in others.

| Method | Path | Purpose |
|---|---|---|
| GET/POST | `/api/accounting/reconciliations/` | List / start a period |
| GET/PATCH/DELETE | `/api/accounting/reconciliations/<pk>/` | Only the statement figures and notes are editable |
| GET | `.../<pk>/workspace/` | Lines + book entries + summary, in one round trip |
| POST | `.../<pk>/import/preview/` \| `.../import/confirm/` | Two-phase import (confirm also auto-matches) |
| POST | `.../<pk>/auto-match/` | Re-run the matcher |
| POST | `.../<pk>/lines/<line_pk>/<match\|unmatch\|ignore>/` | Returns the line **and** the recomputed summary |
| POST | `.../<pk>/complete/` \| `.../reopen/` | Close / undo |

Covered by `tests/test_bank_reconciliation.py`.

---

## Multi-Branch

One database, one chart of accounts, one patient registry — and a `Branch` row
per physical clinic that every operational document is stamped with.

### The two questions, answered separately

`managementsys/services/branches.py` is the only module that decides branch
access, and it answers two different questions with two different functions:

| Function | Answers | Used by |
|---|---|---|
| `write_branch(request, locked=)` | Which branch a **new document** is stamped with | Every create path |
| `read_branch_ids(request, locked=)` | Which branches a **query** may span (`None` = all) | Every list/report |
| `filter_by_branch(qs, request, ...)` | Applies the above to a queryset | List views |

`locked=True` is for POS, the patient queue, treatment sessions, beautician
petty cash and medical records. Those callers **ignore the client's branch
entirely** and use the user's `home_branch`. A cashier cannot book a sale into
another clinic's books by editing a request header, and neither can a manager.

`locked=False` is accounting and admin: the client's selection wins, subject to
`CROSS_BRANCH_ROLES` (`superuser`, `manager`). Everyone else silently collapses
to their home branch — a stale browser tab must never be able to 400 the app.

### The client states, the server decides

The browser sends `X-Branch-Id: <id>|all` on every request (`lib/apiFetch.ts`,
fed by `lib/branchStorage.ts`). `?branch=` is accepted as a fallback so a link
can carry it. **It is a preference, not a grant** — the role check happens
server-side on every request.

### `null` branch is a value, not a gap

`filter_by_branch` and `scope_to_branches` keep null-branch rows when a specific
branch is selected. That is deliberate: genuinely group-wide overhead and every
row posted before migration 0113 carry no branch, and excluding them would
produce branch P&Ls that quietly fail to reconcile with the group P&L. Pass
`include_null=False` only for operational lists (the queue, POS) where null is
legacy noise rather than shared cost. `read_branch_ids` returning `None` ("all
branches") is **not** the same as listing every branch id, for the same reason.

### Branch on the ledger is derived, never passed

`journal_engine.write_legs` denormalises `branch` onto both `JournalEntry` and
every `LedgerEntry`, taken from `document_branch_id(document, reverses,
corrects)` — the source document, never the request. A journal run sweeps
yesterday's invoices from a session that may have any branch selected; a
request-derived branch would stamp every one of them wrong. Reversals and
corrections inherit from the entry they act on, so a correction can never land
in a different branch's books than the mistake it fixes.

The one exception is a **manual journal**, which has no document — there the
operator's selection is passed as `branch_id=`, and a document always overrides
it.

### Models carrying `branch`

`ActivePatient`, `MedRec`, `TreatmentSession`, `Warehouse`, `Invoice`,
`PurchaseInvoice`, `Expense`, `AccountTransfer`, `StockOutLog`, `LedgerEntry`,
`JournalEntry`, `Appointment`, `AppointmentLocation`. Plus `AppUser.home_branch`.
All `PROTECT` and nullable; migration 0113 seeds `PUSAT` from `SiteConfig` and
backfills every pre-existing row to it.

### API

| Method | Path | Notes |
|---|---|---|
| GET | `/api/branches/` | Any authenticated user. Returns only what *they* may select, plus the resolved current selection and `allow_all` |
| GET/POST | `/api/admin/branches/` | superuser/manager CRUD |
| GET/PUT/PATCH/DELETE | `/api/admin/branches/<id>/` | Delete is refused for the default branch and for any branch with history — deactivate instead |

Covered by `tests/test_branches.py`.

---

## Settings Notes

| Setting | Current value | Note |
|---|---|---|
| `DEBUG` | `True` | Must set to `False` in production |
| `ALLOWED_HOSTS` | `["*"]` | Restrict in production |
| `CORS_ALLOW_ALL_ORIGINS` | `True` | Restrict in production |
| `SECRET_KEY` | Hardcoded insecure | Use env var in production |
| `DEFAULT_DB` | PostgreSQL via `.env` | Defaults in settings are `cpms`/`postgres`/`seesaw` |
| `TIME_ZONE` | UTC | |

## Management Commands

```bash
python manage.py create_default_admin     # Create superuser (display_name=Admin, PIN=000000)
python manage.py create_app_user <name> <pin> [--role superuser|doctor|beautician|cashier|manager]
#   --role defaults to superuser. Its choices are read from AppUser.ROLE_CHOICES:
#   the old literal `['admin']` was not a real role, and Django does not enforce
#   choices at the DB level, so those users were locked out of every role-gated screen.
python manage.py populate_data            # Load demo data
python manage.py poll_reservations        # Collect online bookings once
python manage.py poll_reservations --loop --interval 60   # what start-servers.bat runs
```

## Migrations

45 migrations. Two merge migrations (0039, 0040) resolved branching conflicts. Notable seed data in `0013_chartofaccounts_seed.py`. Always run `migrate` after pulling.

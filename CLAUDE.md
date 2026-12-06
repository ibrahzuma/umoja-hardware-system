# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

**Umoja Hardware System** — a Django 6 (Channels/ASGI) ERP for a Tanzanian hardware retailer. Covers multi-branch
inventory, procurement (purchase orders → delivery cross-check → GRN), POS/sales/quotations with an approval →
dispatch flow, vehicle & truck fleets, finance (expenses/income/taxes/supplier payments/banks), HR (employees,
leave, attendance, payroll), a standalone CRM customer register, and role-based user management.

Three front-ends share one backend:
- **Server-rendered Django templates** — the primary UI (every role works here).
- **REST API** (`/api/`) — consumed by the templates' JavaScript *and* by the mobile app.
- **Flutter app** in `mobile/` — Android field-sales companion (login, POS, stock, customers, quotations) plus a
  desktop build that just hosts the production site in a WebView (`mobile/lib/screens/desktop_webview.dart`).

## Common Commands

All commands assume the project venv is active and `.env` is configured (copy from `.env.example`; Postgres is
required — `sms_project/settings.py` has no SQLite fallback).

```powershell
# Run the dev server (ASGI — required because Channels/WebSockets are wired in)
python manage.py runserver
# Production-style local run:
daphne -b 127.0.0.1 -p 8000 sms_project.asgi:application

# Migrations
python manage.py makemigrations
python manage.py migrate

# Seed role groups + permissions (must run after first migrate AND after any role/permission edit)
python manage.py create_roles

# Open the accounting books — base currency, financial year, voucher types, chart of accounts.
# Idempotent; run after the first migrate, and it is on every deploy already.
python manage.py open_books
python manage.py open_books --year 2027       # and add next year's financial year

# Tests — pytest is configured via pytest.ini (uses --reuse-db, needs Postgres)
pytest                                       # full suite
pytest apps/crm/tests.py                     # one file
pytest apps/crm/tests.py::CrmAccessTest::test_other_roles_are_blocked   # one test
python manage.py test apps.crm               # Django test runner alternative

# Static files (needed before collectstatic in prod; WhiteNoise serves them)
python manage.py collectstatic --noinput

# API docs (DRF Spectacular)
# /api/docs/  (Swagger UI)   |   /api/schema/  (raw OpenAPI)
```

**Deploy.** `./deploy.sh` runs *on* the Linode host (`/var/www/app`): pulls main, installs deps, migrates, collects
static, restarts the `django_app` systemd unit + nginx. From a dev machine, drive it over SSH with
`python scripts/ssh_deploy.py exec "<command>"` / `put <local> <remote>` (reads `SSH_HOST`/`SSH_USER`/`SSH_PASS`
from env; needs `paramiko`). `deploy.sh` runs `migrate`, then `open_books` (idempotent — it checks and
does nothing on a system already running), then `collectstatic`. It does **not** run `create_roles` — run
that yourself after changing roles, and note the accountant's voucher permissions come from it.
See `DEPLOYMENT.md` for one-time server setup.

## Architecture

### Project layout
- `sms_project/` — Django project (settings, root URLs, ASGI/WSGI, WebSocket routing).
- `apps/` — domain apps, each a standard Django app (`models.py`, `views.py`, `serializers.py`, `urls.py`,
  `admin.py`, `templates/`, plus optional `signals.py`, `consumers.py`, `permissions.py`).
  - `core` — dashboard (role-scoped, see below), `SystemSettings` (singleton: company name/logo/TIN/VRN,
    currency=TZS, tax rate), `SystemActivity` audit feed, `Notification` inbox + `notify()` helper,
    legacy DRF permissions (`IsStoreManager`, `IsSalesManager`, `IsAdminRole`), APK download endpoint.
  - `users` — custom `AUTH_USER_MODEL = users.User` with a `role` field **and** Django auth Groups; the
    `is_*` role properties; `apps/users/permissions.py` — the current DRF role-permission classes.
  - `inventory` — `Branch`, `Category` (carries `commission_percentage`), `Product` (auto-SKU on save), `Stock`
    (per-product-per-branch, `low_stock_threshold`), `Supplier`, `Purchase`, the `PurchaseOrder` delivery flow
    (`DeliveryCheck`/`DeliveryCheckItem`, see below), `GoodsReceivedNote`, `StockTransfer`, `StockAdjustment`,
    and a fleet sub-domain (`Truck`, `Driver`, `DriverIssue`, `TruckMaintenance`, `TruckAllocation`, `TruckCost`).
  - `sales` — `Customer`, `Vehicle` (outbound delivery fleet), `Sale` (`pending → approved → dispatched`/`cancelled`)
    with `SaleItem` (commission frozen at save), `Transaction` (payments against a sale), `Quotation`/`QuotationItem`,
    plus `utils.py` (PDF rendering) and `views_report.py`.
  - `finance` — `ExpenseCategory`, `Expense` (receipt image, paid-from `BankAccount`), `Income`, `BankAccount`,
    `SupplierPayment` (hangs off the `PurchaseOrder` it settles — the supplier is derived from the order, never
    picked freely; `/api/supplier-payments/payable_orders/` is the list the form is built from, and it carries
    every order with a supplier, drafts included, minus cancelled ones and the ones already paid off; the screen
    is the **cashier's alone** — not Afisa Ugavi, who raises the order, and not the accountant —
    `can_record_supplier_payment` and `CanRecordSupplierPayment` are the one rule. **A recorded payment is a
    request:** it lands `pending` and only an Admin's `approve` makes it `paid`. `reject` is not the end of the
    line — it goes back to the cashier, who amends the entry (only `pending`/`rejected` rows are editable, see
    `is_editable`) and `resubmit`s it as pending with a reply; the Admin's `decision_note` is kept through the
    loop beside the cashier's `cashier_note`. Only
    approved money reduces a balance — `payable_orders` and `by_supplier` report the rest as `pending_amount` —
    so never total `SupplierPayment.amount` without filtering `status='paid'`. Queue:
    `/finance/supplier-payments/approvals/`),
    `TaxPayment` (VAT/PAYE/SDL/…), `PaymentReceipt` (customer payment tracking / debtors),
    plus the **Cashier desk**: `PettyCashTransaction` (the counter float — 'in' top-ups vs 'out' vouchers, balance
    derived) and `OtherPayment` (payouts that are neither a supplier invoice nor a tax). One predicate,
    `apps/finance/views.py::can_use_cashier`, gates the template views, the API and the sidebar section.
  - **Petty cash requests** — `PettyCashRequest`: *anyone* raises one for themselves (`pending`), an Admin
    approves or rejects it, and the cashier presses Done (`issue`) when the money is actually handed over.
    **Only `issue()` moves the float** — it writes the `PettyCashTransaction` and links it, so the float counts
    cash that has left the tin rather than cash somebody has been promised, and the two can never disagree.
    Issuing is refused if it would take the float negative ("top the float up first"). The queryset is private:
    a requester sees only their own; admins and cashiers see all, because they have to act on them. Screens:
    `/finance/petty-cash/requests/` (everyone), `/finance/petty-cash/approvals/` (Admin), and a "To Issue"
    section on `/finance/petty-cash/` (Cashier).
    All three registers group their rows by month via `static/js/month_group.js` — months are read off the
    `YYYY-MM-DD` string, never a parsed `Date`, so money cannot slide between months on a timezone shift.
    `/api/supplier-payments/by_supplier/` backs the **By Supplier** screen (ordered vs paid vs still owed per
    supplier; `?month=` narrows the paid side only).
    **Supplier Statements** (`/finance/supplier-statements/`, `apps/finance/supplier_statement.py`) is the
    read-only, line-by-line version for Afisa Ugavi (also admin, accountant, cashier): POs vs approved payments
    with a running balance; `from_credit` payments are listed but move no balance, pending ones are listed apart.
  - **Supplier credit** (`apps/finance/credit.py`) — overpay a 10m order by 10m and the supplier holds 10m of
    ours. Derived, never stored, like the CRM's customer credit:
    `credit = Σ per-order overpayment (approved cash only, never negative per order) − Σ approved
    from_credit payments`. Spending it is an ordinary `SupplierPayment` with `from_credit=True`: it settles the
    order it points at and draws the credit down, and it is excluded from the overpayment side so applying
    credit can never manufacture more of it. `spendable_credit()` also subtracts applications still awaiting
    approval, so two queued applications cannot both spend the same money. Afisa Ugavi sees the figure on the
    order form (`/api/purchase-orders/supplier_credit/?supplier=`), and creating an order for a supplier holding
    credit notifies the cashiers.
  - **Sales accounting** (`apps/finance/sales_ledger.py` + `signals.py`) — `SalesLedgerEntry`, one row per sale,
    mirrored from the till the way the CRM register is: linked **by invoice number**, nothing cascades. Every
    sale lands `pending` however it was settled (`settlement` = paid / part_paid / credit, derived from its
    `Transaction`s), and the accountant **posts** it (`post_entry`) or **queries** it with a note, which notifies
    the seller. A pending or queried row keeps following the sale; **a posted row freezes** — only `sale_status`
    still updates, so a sale cancelled or deleted after posting stays put, flagged for reversal, instead of
    vanishing. `python manage.py sync_sales_ledger` backfills or repairs. Access is admin + accountant via
    `apps/finance/views.py::can_use_accounting`; the API is read-only apart from its actions.
    **`post_entry` is one act**: it takes the sale into the books (and so into the P&L) *and* records the money
    as received. It requires a method (cash/bank/mobile/cheque/other) **and an attached invoice**; only
    `confirmed_amount` counts as cash. The till's transactions are a claim, never a receipt, so never read
    `amount_paid` as money in hand. `status` and `payment_status` stay separate fields — the P&L reads one, the
    cash flow the other — but nothing moves them apart. `cost_of_sales` and `commission_total` are
    frozen on the entry so a later change to a product's cost cannot move a posted profit.
  - **The three statements live in `apps/finance/statements.py`** (`profit_and_loss`, `cash_flow`,
    `balance_sheet`), each behind a read-only ViewSet and a page: `/finance/profit-loss/`, `/finance/cash-flow/`,
    `/finance/balance-sheet/`.
    - **P&L** — revenue from *posted* entries only, less cost of sales, commission, `Expense`, petty cash payouts
      and `OtherPayment`, plus `Income`, less `TaxPayment`. Cash confirmed is reported beside revenue, never
      instead of it.
    - **Cash flow** — receipts dated by `confirmed_at`, not by the sale, and `from_credit=True` supplier payments
      are excluded because no money moved. Petty cash top-ups are an internal transfer, counted in neither
      direction and reported as a note.
    - **Balance sheet** — today only, never backdated (stock has no history, so a past date would be a guess
      wearing a date). Cash is *derived* as the cumulative cash flow since the books began: without that line,
      confirming a customer payment would clear a debtor with nothing to replace it and net assets would fall.
      The system holds no capital, drawings or fixed-asset records, so the gap between net assets and retained
      earnings is shown as **unrecorded** rather than plugged into equity — do not "fix" that by balancing it.
      Creditors count **every live purchase order**, cancelled ones aside. The `draft` status is a historical
      value: those orders are placed and simply have not arrived, which is why they read **"Waiting for
      Delivery"** everywhere and why the money on them is owed. Debtors are invoices Accounts have not confirmed
      as paid, posted or not — with posting and payment one act, a sale still waiting on Accounts is exactly one
      nobody has been paid for.
  - **The books proper — vouchers and the General Ledger** (`apps/finance/vouchers.py`, spec in the
    "Accounting System – Voucher Data Entry Requirements" document). `LedgerAccount` is the chart of accounts;
    every ledger has a `kind`, and the kind decides which dropdown it sits in: `bank`/`cash` are the *money*
    kinds, everything else is *non-money*. Bank accounts, customers and suppliers are never typed in twice —
    each grows a ledger on save (`signals.py` → `ensure_ledger_for`; `sync_chart_of_accounts()` backfills and
    seeds the default ledgers, Output VAT and Input VAT among them). Six voucher types, told apart by
    `Voucher.RULES` (which kinds may sit on each side): **Sales** Dr customer/money / Cr income+tax,
    **Purchase** Dr expense/asset/tax / Cr supplier/money, **Receipt** Dr money / Cr non-money, **Payment** Dr
    non-money / Cr money, **Contra** money both sides, **Journal** anything. `post_voucher` is the only writer: it
    refuses an unbalanced voucher, a ledger on a side its type forbids, and any allocation past what is owed,
    then writes the `Voucher`, its lines and one `GeneralLedgerEntry` per line in one transaction. Numbers are
    per type (`SV-/PU-/RV-/PV-/CV-/JV-000001`). Vouchers are never edited — `cancel_voucher` removes the GL rows
    and keeps the document.
    **Sales and Purchase vouchers are invoices** (`Voucher.INVOICE_TYPES`, checked in `_clean_header`): they
    carry `invoice_number` (required, unique among posted vouchers of the type) and `efd_number` (separate
    field, unique — per supplier for purchases) so the books are searchable by either
    (`/api/vouchers/?invoice=|?efd=|?q=|?customer=|?supplier=`, `/api/general-ledger/?reference=|?efd=`,
    and `reference` is denormalised onto every GL row). **The party is read off the lines, not typed twice**:
    the customer (sales, debit side) or supplier (purchase, credit side) whose ledger sits on the party side is
    the one the invoice is on, every party ledger there must be the same party's, and a cash invoice names
    nobody. The form has no customer/supplier box for that reason; the API and the bulk upload may still send
    `customer`/`supplier` and then the ledger has to be that party's. `payment_status` is likewise *read off
    the lines*, never typed: all money ledgers on the party side is cash/bank, all party ledger is credit, a
    mix is partly paid; `vat_amount` is the tax-ledger part of the goods side, `net_amount` the rest. Neither
    form has a VAT helper box — an invoice is keyed line by line, and a VAT line is simply a line on the
    Output/Input VAT ledger. **These vouchers do not create a
    `Sale` or `PurchaseOrder`** — they are the books' own record of an invoice (back-dated work, or anything the
    till never saw); the ledger still never drives the shop floor.
    A customer credited on a Receipt (or a supplier debited on a Payment) is offered its outstanding
    invoices/bills for allocation (`/api/ledger-accounts/<id>/outstanding/`): till sales, purchase orders *and*
    posted Sales/Purchase vouchers, each row tagged with its `target` (`sale`/`purchase_order`/`voucher`) which
    is the FK the `VoucherAllocation` sets. Outstanding = total − till/approved payments − earlier posted
    allocations (for an invoice voucher: the part on the party ledger − allocations), derived, never stored.
    **Bulk upload** (`apps/finance/voucher_imports.py`): `GET /api/vouchers/import_template/` hands out a
    workbook (Vouchers sheet — one row per *line*, grouped into vouchers by `Ref`+type+date; optional Ledgers
    sheet for new ledgers / opening balances; a Ledger List sheet of the live chart), and
    `POST /api/vouchers/bulk_upload/` (multipart: `file`, `commit`, `create_parties`) runs every voucher
    through `post_voucher` inside one transaction — `commit=false` is a dry run, and with `commit=true` the
    file lands **whole or not at all**; the report names the rows to fix. "Customer"/"Supplier" in the Ledger
    column means the row's Party's own ledger; an `Against` column allocates a Receipt/Payment line to an open
    invoice by reference. UI: the Bulk Import modal on `/finance/vouchers/`.
    Both voucher forms follow the spec's entry rule: whenever
    the sides differ, the difference is written into the next empty amount field on the short side (a new line
    only when none is open) and the user picks its account; a system-written amount re-sizes as the other lines
    change until the user types over it; Post is disabled until Total Debit = Total Credit, and the server
    checks again. Screens: `/finance/vouchers/`, `/finance/vouchers/new/<type>/`, `/finance/general-ledger/`
    (one ledger's statement or the trial balance), `/finance/accounts/`. Access is the same admin + accountant
    predicate as the sales ledger. Tests: `apps/finance/tests.py`.
  - **The accounting engine** lives in six modules beside `vouchers.py`, and is where the full
    double-entry workflow sits (`/finance/accounting/`, `views_accounting.py`, `api_accounting.py`):
    - `drafts.py` — `VoucherDraftService`: saves a voucher, **derives its header from its lines**
      (currency and rate, then every line's `base_amount`; a Sales/Purchase voucher's party, payment
      status, VAT ledger and amounts; a Receipt/Payment's party), numbers it, and renumbers it if its
      date moves to another financial year. `as_date()` is the one place a date string becomes a date.
    - `posting.py` — `VoucherPostingService.post()` is the **only writer of the General Ledger**.
      It validates header, period locks, every line, the balance, the party rules and every
      allocation, then writes one GL row per line, raises the invoice-register row, and marks the
      voucher posted — all in one transaction, under a row lock so two people pressing Post cannot
      both get through. Also `VoucherCancellationService` and `VoucherReversalService`.
    - `restrictions.py` — the spec's restriction table. **Looser than the old `Voucher.RULES`**:
      Receipt/Sales may use any ledger except a supplier or payable one, Payment/Purchase any except
      a customer or receivable one, Contra money both sides, Journal anything. `Voucher.RULES` now
      only orders and preselects the dropdowns; `account_allowed()` is what is actually enforced.
      Groups and control accounts are never postable.
    - `balancing.py` — `Total Debit = Total Credit`, and `suggest_balancing_line()`, the one
      statement of the entry rule the browser and the server both run.
    - `numbering.py` — sequence-backed numbers. **The default now carries the financial year**:
      `SV-2026-000001`. Prefix per type (`VoucherType`), padding/separator/year/per-year-reset from
      `AccountingSettings`.
    - `ledger_services.py` — every balance and statement, derived from GL rows plus opening
      balances. A group or control account aggregates its descendants, which is what makes a control
      account equal the sum of its parties.
  - **A voucher has a life**: `draft --post--> posted --reverse--> reversed`, or
    `draft --cancel--> cancelled`. A draft may be unbalanced, is numbered and editable, and has
    reached no ledger; **posting never is unbalanced**. A posted voucher is never edited — it is
    *reversed*, which posts the mirror-image Journal and leaves both documents standing.
    `Voucher.LIVE_STATUSES` (`posted`, `reversed`) is whose **documents** stand — GL rows, numbers,
    invoice numbers. `Voucher.SETTLING_STATUSES` (`posted` only) is whose **allocations** count: a
    reversal has no mirror-image allocation, so a reversed receipt must release what it cleared.
    Don't collapse the two.
  - **Period locking** (`posting.check_period`) — a voucher needs a `FinancialYear` covering its
    date, not closed, and not locked up to that date; `AccountingSettings.period_lock_date` and
    `allow_backdated_entries` apply on top. The override is `finance.post_closed_period`, which
    `create_roles` gives to **Admin only, never the accountant** — closing a year is pointless if
    the person keeping the books can post into it anyway. `post_voucher`, `cancel_voucher` and
    `reverse_voucher` go to the accountant; all four route through `posting._may`, which honours
    `users.permissions.is_privileged` so an admin is never locked out.
  - **Multi-currency.** `Currency` (exactly one `is_base`) and `ExchangeRate` (per currency per
    date). The ledger is **always** kept in the base currency: `VoucherLine.amount` is what was
    keyed, `base_amount` the same at the voucher's rate, and the GL takes the base figure while
    keeping `foreign_debit`/`foreign_credit` beside it. A ledger tied to a currency can only be used
    on vouchers in it. The currency boxes stay hidden until a second currency exists, so a
    single-currency installation looks exactly as it did. Exchange differences are **not** posted —
    balances are converted at each transaction's rate and never revalued.
  - **The chart of accounts is hierarchical.** `LedgerAccount` gained `parent`, `is_group`,
    `is_customer_control`/`is_supplier_control`, `account_type` (asset/liability/equity/income/
    expense, which decides the trial balance and the statements) and `vat_kind`. `kind` still decides
    which voucher dropdown a ledger appears in; `account_type` follows `kind` unless given.
    `vouchers.open_the_books()` creates the base currency, a financial year, the six voucher types,
    the default ledgers, the **two control accounts** (`AR`/`AP`) and adopts every party sub-ledger
    under them — idempotent, so screens call it freely. Bulk upload: `account_imports.py`,
    `/finance/accounting/ledgers/import/`; a ledger with GL rows keeps its `account_type`.
  - **The invoice register** (`Invoice`, `InvoiceAllocation` via `VoucherAllocation.invoice`) — one
    row per posted Sales/Purchase voucher that names a party, plus party opening balances. It is what
    the ageing reports read. It does **not** replace the shop floor: a till `Sale` and a
    `PurchaseOrder` are still offered for allocation in their own right. To avoid counting an invoice
    twice, `outstanding_invoices`/`outstanding_bills` report a voucher-raised invoice under target
    `voucher` and only a register row *no voucher raised* under target `invoice` — and an allocation
    naming a `voucher` also stores the `invoice_id` it raised, so one row keeps both in step.
  - **The accounting screens are the Pradeep system's own, carried over.** They do **not** extend
    `core/base.html`: they extend `finance/accounting_base.html`, that system's shell — the 240px
    slate sidebar, the sticky white topbar with breadcrumbs and the New voucher dropdown — styled
    by `static/css/accounting.css`, which is its `app.css` byte for byte. `static/js/accounting_app.js`
    is its `app.js` unchanged, and `static/js/voucher_form.js` its voucher-entry script with six
    renames and nothing else. Bootstrap, the icon font and Chart.js are the bundled copies under
    `static/vendor/`, as there, so the area works with no CDN. The two systems' styles never meet.
    **Keep it that way** — when changing an accounting screen, match the original rather than the
    Umoja house style, and leave `core/base.html` out of it.
    - The templates are verbatim bar the names: URLs onto the `finance:` namespace, `perms.*` onto
      `finance`, and the field names below. Where this project's model named a field differently
      the **old name is kept as a read-only alias on the model** (`Voucher.voucher_number`,
      `.transaction_date`, `.narration`, `.efd_rct_number`, `.vat_exclusive_amount`,
      `.total_amount`, `.cancellation_reason`; `VoucherLine.line_number`, `.description`;
      `LedgerAccount.opening_balance_type`, `.description`) so the markup did not have to be
      edited. Note `narration`/`description` is *crossed*: a line's narration is that system's
      `description`, a voucher's description its `narration`.
    - `finance/context_processors.py::accounting` supplies the shell's `company` (a letterhead
      object built from `core.SystemSettings`), `company_name`, `current_financial_year`,
      `accounting_currency_code`, `user_role` and `today`. It returns `{}` outside `/finance/`.
    - A view's `page_title` and `breadcrumbs` are what the shell prints; `AccountingMixin` gives
      both a default.
    - **Customer and supplier masters** (`/finance/accounting/customers/`, `…/suppliers/`) are that
      system's screens over `sales.Customer` and `inventory.Supplier`. Those models are minimal, so
      the accounting fields come off the party's **sub-ledger** — its code is the party's code, its
      `is_active` is whether the party is open, its opening balance is theirs. There is no second
      party register.
    - Open items for allocation are posted as a single `"<target>:<pk>"` token (`voucher:12`,
      `sale:5`), because an open item here may be a till sale or a purchase order as well as an
      invoice. `AllocationForm._split` takes it apart again.
  - **Fifteen reports** (`accounting_reports.py`, `/finance/accounting/reports/`): General Ledger,
    Trial Balance, Customer/Supplier Statement, Customer/Supplier Outstanding (with 0-30/31-60/
    61-90/90+ ageing), the six voucher registers, VAT (output less input), and the Cash Book /
    Bank Book (`money_book`: every cash-kind or bank-kind ledger, or one, with receipts, payments
    and a running balance off the same GL rows as the General Ledger). One view class
    (`BaseReportView`) gives every one of them a filter bar, a print layout (`?print=1`), CSV
    (`?export=csv`) and Excel (`?export=xlsx`) off the same figures — so a new report needs only a
    `build()` and a partial under `templates/finance/reports/_<slug>.html`.
  - **The audit trail** — `AccountingAuditLog`, written by `audit.log_action` on every create, edit,
    post, cancel, reversal and allocation, with the user and the IP. Separate from
    `core.SystemActivity` (the shop floor's live feed) and read-only everywhere.
  - **Posting a sale in Sales Accounting also writes it into the books.** `post_entry` calls
    `sales_ledger.post_to_books`, which posts a Sales voucher dated on the sale: Dr cash book (cash/
    other) or bank (bank/mobile/cheque) for the confirmed amount, Dr the customer's ledger for what
    is still owed (walk-in: `Walk-in Debtors`), Cr `Sales Revenue` for the total, Cr the customer
    (walk-in: `Customer Deposits`) for any overpayment. The voucher carries `Voucher.sales_entry`;
    it raises **no** invoice-register row and is left out of `outstanding_invoices`, because the
    till sale is already offered for allocation as itself. If the books refuse it (closed period,
    duplicate invoice number) the whole Post rolls back with "The books refused this sale: …".
    Idempotent; `python manage.py post_sales_to_books [--dry-run]` backfills sales posted before
    this existed. A posted sale later cancelled or deleted at the till keeps its voucher (posting froze
    it); Accounting Home lists every such sale until Accounts answer — **Reverse** the voucher, or
    **Keep in books** (`SalesLedgerEntry.kept_in_books`, `finance:sales_entry_keep`).
  - **The statements read both records, and count each thing once.** The only voucher anything
    auto-posts is the one above, and `statements._voucher_gl()` leaves its GL rows (and its
    reversal's) out, since the sale is already counted through its `SalesLedgerEntry`. Every other
    `GeneralLedgerEntry` is from a voucher somebody keyed, disjoint from `SalesLedgerEntry`,
    `Expense`, `Income`, `TaxPayment`, `PettyCashTransaction`, `OtherPayment` and
    `SupplierPayment`. `statements.py` therefore *adds* the ledger's contribution on its own
    named "… (vouchers)" lines rather than blending it in. `StatementsAndTheLedgerTest` and
    `SalesAccountingPostsToTheBooksTest` are where any double counting will show up.
    **The P&L template looks its lines up by label, not by position** — inserting a line used to
    silently shift the figures.
  - **The ledger never gates the shop floor.** Posting, querying and confirming touch nothing on `Sale`; a sale
    is approved and dispatched on its own track whatever accounting has or has not done with it. Keep it that
    way — the ledger mirrors, it does not authorise.
  - `hr` — `Department`, `JobPosition`, `Employee` (NIDA/TIN/NSSF/NHIF, salary + allowances), `LeaveType`,
    `LeaveRequest`, `AttendanceRecord`, `PayrollPeriod`, `Payslip` (TZ statutory: NSSF, NHIF, PAYE, HESLB, WCF, SDL),
    `EmployeeDocument`, `PerformanceReview`, `DisciplinaryAction`. HR-only users are redirected to `hr:dashboard`.
  - `crm` — a **standalone** customer register (`CustomerRecord`, `CrmPayment`, `CrmCredit`) with Excel/CSV bulk
    import (`imports.py`), reportlab PDF statements (`reports.py`), pagination and per-customer drill-down.

### Dual routing — server-rendered + REST API
`sms_project/urls.py` mounts a single `DefaultRouter` at `/api/` registering **every** ViewSet across all apps.
Server-rendered template views live under per-app URL includes (`/inventory/`, `/sales/`, `/finance/`, `/hr/`,
`/crm/`, plus `apps.core.urls` and `apps.users.urls` mounted at `/`). Adding a resource typically means touching
**both** the app's `views.py` (a `ModelViewSet` for the API *and* a `TemplateView` for the UI) **and** registering
the ViewSet in `sms_project/urls.py`.

`apps/inventory/urls.py` and `apps/finance/urls.py` each keep a *second* local router under `<app>/api/`. The
central `/api/` router is the one the frontend and mobile app use — register new ViewSets there.

The Django admin path is obscured: `ADMIN_URL` env var (defaults to `admin/` only when `DEBUG=True`, else
`manage-panel/`).

### Authentication
- DRF defaults: `TokenAuthentication` + `SessionAuthentication`, `IsAuthenticated` globally. The browsable API
  renderer is enabled **only** in DEBUG (stack fingerprinting); production serves JSON only.
- Mobile app obtains a token at `POST /api-token-auth/` (wired in `apps/users/urls.py`).
- Browser sessions: `LOGIN_URL=/login/`, 20-minute rolling sessions (`SESSION_COOKIE_AGE=1200`,
  `SESSION_SAVE_EVERY_REQUEST=True`), expire on browser close. Cookies are renamed (`umoja_sid`, `umoja_csrf`),
  HttpOnly and SameSite=Lax — the CSRF token reaches JS via the `CSRF_TOKEN` global in `base.html`, not the cookie.
- `CORS_ALLOW_ALL_ORIGINS = True` is intentional (mobile clients) — don't tighten without coordinating with mobile.

### Roles & permissions (three layers — keep them in sync)
1. **`User.ROLE_CHOICES`** (`apps/users/models.py`) — admin, manager, staff, afisa_ugavi (procurement),
   stock_controller, sales_rep, store_manager, accountant, store_keeper, hr_officer, hr_manager,
   sales_credit_manager, cashier.
2. **Django auth Groups + permissions**, seeded by `python manage.py create_roles` (`ROLE_MAP` + `PERMISSIONS`
   dicts). Most ViewSets use `permissions.DjangoModelPermissions`, so these grants are what actually gates the API.
3. **Role properties** on `User` (`is_manager`, `is_sales_rep`, `is_accountant`, `is_hr`, …) that check the `role`
   field **and** group membership — this is how a user can effectively hold multiple roles.

`apps/users/permissions.py` is the current home of DRF role classes (`_RolePermission` base; `is_privileged()`
gives superusers and the `admin` role blanket access so specialists never lock admins out). Use these
(`CanApproveSales`, `CanManageFleet`, `CanHandleGRN`, `CanManagePurchaseOrders`, `CanManageVehicles`,
`CanRecordSupplierPayment`, …) for anything role-gated rather than the older `apps/core/permissions.py` trio.

The books are the one place a **custom Django permission** does the gating rather than a role class:
`finance.post_voucher`, `finance.cancel_voucher`, `finance.reverse_voucher` and
`finance.post_closed_period` (declared on `Voucher.Meta.permissions`). The accountant gets the first
three; only an Admin gets `post_closed_period`. They are checked through `posting._may`, which
honours `is_privileged`, and `apps/finance/tests.py` runs `create_roles` in `setUpTestData` on
purpose — so a role drifting from the screens it is meant to work fails a test rather than becoming
a 403 in production.

Template views gate with `UserPassesTestMixin` (`test_func`); the sidebar (`core/templates/partials/sidebar_content.html`)
gates on `perms.*` and the `user.is_*` properties. **When adding a role or screen, update all of: `ROLE_CHOICES`,
`create_roles.py` (`ROLE_MAP` + `PERMISSIONS`), the `is_*` property, the sidebar, and the view's permission class —
then re-run `create_roles` locally and on prod.** Mismatches here are the historical source of 403 bugs.

### Purchase order delivery flow (three roles, and stock waits for the Admin)
A PO can be delivered in instalments, and each round is a `DeliveryCheck` row with a `DeliveryCheckItem` per line:

```
draft/sent --confirm (Afisa Ugavi)--> awaiting_check --everything arrived--> received  (stock updated)
                                            |
                                            +--short--> discrepancy   (Afisa Ugavi comments)
                                                            |
                                                            v
                                                      awaiting_admin
                                          reject <-------+       +-------> confirm
                                     (back to discrepancy,        (delivered qty -> stock;
                                      no stock moves)              balance still owed)
                                                                          |
                                                            received <----+----> partial
                                                          (nothing owed)   (Afisa Ugavi confirms
                                                                            again when the rest
                                                                            arrives -> next round)
```

- **Nothing reaches stock on an *unexplained* short delivery until an Admin confirms it** — not even the lines
  that arrived in full. A complete delivery skips the Admin and is received immediately.
- **A declared part delivery skips the Admin too.** At confirm, Afisa Ugavi keys what arrived per line
  (`declared_quantity`) and must give a reason for any short line (`declared_note`). If the Store Manager then
  counts at least the declared amount, the round is `part_declared`: it goes straight to stock, the order goes
  to `partial`, and Afisa is notified. Counting *less* than declared is the discrepancy path above. The
  declaration and reason are copied onto the round's `DeliveryCheckItem`s. Orders in `partial` show as
  **"Stock still waiting for arrival"** (`{% awaiting_arrival %}` in `inventory/templatetags/po_tags.py`) on the
  dashboard, the PO list and the Store Manager's verify list.
- `PurchaseOrderItem.received_quantity` is the cumulative accepted quantity; `outstanding` (= `quantity −
  received_quantity`) is what the next round is checked against. Over-delivery is clamped at cross-check so the
  balance loop always terminates.
- `_receive_delivery()` in `apps/inventory/views.py` is the single place stock is credited from a delivery — call
  it once per round, inside a transaction.
- Screens: Store Manager `/inventory/deliveries/verify/` (list) → `/inventory/deliveries/verify/<pk>/` (one order,
  checked item by item); Admin `/inventory/deliveries/approvals/`; Afisa Ugavi acts from the PO list.
- The flow is covered end-to-end in `apps/inventory/tests.py`.

### Role-scoped dashboards
`apps/core/views.py::DashboardView` branches on role: accountant, procurement (Afisa Ugavi), sales rep, stock
controller and store keeper each get a self-contained dashboard that **returns early**; admins/managers get the full
operations dashboard. Each has its own partial under `core/templates/partials/dashboard_*.html`. HR-only users are
redirected to the HR dashboard.

### Realtime (Channels) and notifications
- `ASGI_APPLICATION = sms_project.asgi.application`; WebSocket routes in `sms_project/routing.py`
  (`ws/stock/`, `ws/inventory/`), both served by `apps/inventory/consumers.py::StockConsumer` (group `stock_updates`).
- `apps/inventory/signals.py` broadcasts `stock_update` + `low_stock_alert` on every `Stock.save()`.
- `apps/sales/signals.py` pushes `sales_notification` on sale create/update to the same group.
- `apps/core/signals.py` writes `SystemActivity` rows (sales, stock adjustments, transfers, expenses) and broadcasts
  `activity_update` for the live activity feed.
- **Persistent inbox:** `apps.core.notify.notify(user, title, message, url=, level=)` creates a `Notification`
  (e.g. PO delivery discrepancy → notifies the Afisa Ugavi who raised it). Exposed at `/api/notifications/`.
- Channel layer is `InMemoryChannelLayer` (single-process). A `channels_redis` config is commented out in settings
  for scaling out — switching requires a running Redis.

### Documents: PDF & Excel
- **Invoices, delivery notes, quotations, purchase orders** → `apps/sales/utils.py::render_to_pdf` (xhtml2pdf over a
  Django template; `link_callback` resolves `{% static %}`/media URIs so the logo and approval stamp embed).
  Templates: `sales/pdf_document.html`, `sales/pdf_invoice.html`, `sales/pdf_delivery_note.html`.
  `apps/inventory/views.py` imports this same helper for PO PDFs.
- **Tabular reports** (expense report, purchase report, CRM statements) → **reportlab**, built inline in
  `apps/finance/views.py::_export_pdf`, `apps/inventory/views.py` and `apps/crm/reports.py`.
- **Excel exports/imports** → **openpyxl**, imported lazily inside the view functions.

### History / audit
`django-simple-history` is installed and `HistoricalRecords()` is attached to `Product`, `Stock`, `Purchase`, and
`Sale`. `HistoryRequestMiddleware` is in `MIDDLEWARE`, so historical rows record the acting user automatically —
preserve this when adding new tracked models.

### Frontend conventions
- Every page extends `apps/core/templates/base.html`, which defines the `CSRF_TOKEN` JS global and loads
  `static/js/loading_overlay.js`, `socket_service.js`, `notification_handler.js`. Blocks: `title`, `extra_css`,
  `page_header`, `content`, `extra_js`.
- `static/js/api_service.js` wraps `fetch` against `/api` with the CSRF header and unwraps DRF error payloads
  (`error` / `detail`). Page JS talks to the REST API rather than posting forms, in most screens.
- Bootstrap 5 (CDN) + Bootstrap Icons; money is rendered in whole TZS with thousands separators.
- **Any table can export itself.** `static/js/table_export.js` (loaded from `base.html` beside the pager) adds
  an Export CSV / Print bar to any `<table data-export="Name">`. It writes what the filters left behind —
  *including* rows paging has scrolled past, since somebody exporting wants the whole filtered set — with a
  UTF-8 BOM and CRLF so Excel opens it cleanly. Client-side on purpose: these screens already hold every row
  they show, so there is no endpoint to keep in step with the filters. Currently on the cash desk's four
  screens (petty cash, supplier payments' two tables, other payments, by supplier); add the attribute to
  offer it anywhere else.
- **Every long table pages itself.** `static/js/table_pager.js` is loaded from `base.html` for all pages and
  works at the DOM level — it watches each `<tbody>` and, after whatever drew the rows (a fetch, a Django loop,
  a keystroke re-render), shows one page and draws 10/25/50/100 controls. Nothing per-page is needed. A table
  with 10 rows or fewer is left exactly as it was, a placeholder row ("Loading…", "No data found") is never
  paged, tables inside a `.modal` are skipped, and `data-no-paginate` on a `<table>` opts out — used where every
  row must be on screen at once (a cart being built, the items of one order being cross-checked, a payslip) or
  where the screen already paginates server-side (CRM, the stock movement report).
- **Template namespacing is inconsistent:** `apps/core/templates/` holds *unnamespaced* templates
  (`dashboard.html`, `product_list.html`, `inventory_*.html`, `settings.html`, …) while every other app namespaces
  under `templates/<app>/`. Follow the namespaced pattern for new templates.

### Docs & screenshots
`docs/` holds the generated training/user guide (`Umoja_Training_Guide.{md,html,pdf}`, `Umoja_User_Guide.pptx`) and
`docs/screens/*.png`. The `scripts/capture_*.py` scripts drive **Playwright against the live production site** to
re-capture screenshots; `scripts/build_user_guide.py` / `build_guide_pdf.py` rebuild the documents from them. These
are untracked, ad-hoc tooling — they hardcode prod URLs and credentials, so don't wire them into anything automatic.

## Conventions and gotchas

- **Postgres-only by config.** `DATABASES` reads `DB_*` env vars and uses `django.db.backends.postgresql`. There is
  no SQLite fallback — local dev and pytest both need Postgres running (see `.env.example`).
- **Two fleet models exist.** `inventory.Truck`/`Driver` (procurement/inbound, with `TruckCost` transport
  accounting) and `sales.Vehicle` (outbound dispatch). Deliberately separate — don't merge them.
- **CRM mirrors sales, but is never upstream of them.** Every POS sale syncs into the register automatically
  (`apps/crm/signals.py` -> `apps/crm/sync.py`), carrying its payment state: paid / part paid / on credit.
  Recording a payment anywhere on the sales side updates the same CRM row, and cancelling or deleting a sale
  takes its row back out. The link is **by invoice number, not a FK** (`CustomerRecord.source_invoice`), so
  nothing cascades: rows leave the register because `sync.drop_sale()` decided they should. That is what lets
  a row somebody has filed — a hand-entered payment, an EFD receipt number, a TIN — outlive the sale, while a
  sale deleted as a mistake takes its row with it.
  - Idempotency: mirrored payments carry `CrmPayment.source_transaction` (the sales `Transaction` id).
    Payments typed in by hand leave it null and the sync never touches them.
  - Fields people maintain (`tin`, `efd_receipt_number`, `receipt_number`) are written once on create and
    never overwritten; `date`, `customer_name` and `sales_amount` follow the sale.
  - Editing a CRM row never writes back to a sale. `python manage.py sync_crm_from_sales` backfills or repairs.
  - Access is admin + accountant only — one predicate, `apps/crm/views.py::can_use_crm`, is used by the
    template view, the API and the sidebar.
- **CRM balances are derived, never stored.** `amount_paid`/`balance`/`payment_status` come from the payments table;
  list views annotate `paid_total` so a page costs one query. Customer credit = credits in − `CrmPayment`s with
  `from_credit=True` (`crm/models.py::credit_balances`).
- **Units and vehicle loads.** `Product.unit` is the measuring unit (Nos, Kgs, Pcs, Boxes, Tons, Bags, Rolls, Bundles, Tins) and
  every sales document prints it (`sales/views.py::_uom`) — never a hardcoded PCS. `Product.weight` is the weight
  of **one unit** in kg; read it through `Product.unit_weight`, which returns 1 for Kgs, 1000 for Tons, the
  Weight field otherwise, and **None when that is 0** — unknown, not weightless. `sales.models.load_of(items)`
  is the one load calculation (dispatch screen, delivery note, `total_weight`/`unweighed_items` on the sale API):
  it returns the known kg plus the products it could not weigh, services left out, so the dispatch screen says
  "at least …" and never "Loads within capacity" on a partly weighed order. Vehicle capacity is kg
  (`sales.Vehicle.capacity`); the inbound `inventory.Truck.capacity` is free text and not checked.
- **`SaleItem` commission is frozen at save time.** `SaleItem.save()` only computes `commission_amount` when it's
  `0`, so historical sales keep their commission if `Category.commission_percentage` later changes. Preserve this.
- **Stock is deducted at dispatch, not at sale creation** (`SaleViewSet.dispatch_order`), and restored in
  `perform_destroy` only for dispatched sales. **Back-orders are not allowed** (they used to be): since
  2026-09-07 `SaleSerializer.validate` refuses any sale the branch cannot fill, via
  `apps/sales/stock_guard.py`. Because stock only leaves at dispatch, "available" is
  `Stock.quantity − quantities already on pending/approved sales at that branch` — otherwise three reps
  could each sell the same last five bags and the shortfall would only surface in front of a customer.
  Services (`product_type='service'`) are never stock-limited, on the sale *or* at dispatch. The guard
  lives on the serializer, not in a screen, so it holds for the web POS, the Android app and any other
  client; both POS screens also check it up front so nobody keys a whole order first.
  **The trial run switches all of that off:** `SystemSettings.allow_negative_stock` (Admin only, on
  `/settings/`) makes `check_lines` pass everything and lets dispatch take `Stock.quantity` below zero
  (creating the row if there is none). Dispatch checks every line before it moves any stock, inside one
  transaction, so a refused dispatch leaves the shelves as they were. The Android app still checks stock
  on the phone and does not read the switch.
- **Godowns: stock is counted per godown, not per branch.** `inventory.Godown` is a place inside a branch
  where stock is kept — a godown (store) or a shop (`kind`). `Stock` is one row per product per **godown**
  (`unique_stock_per_godown`); its `branch` is copied from the godown on save, so every branch-level filter
  and sum still works unchanged. Each branch has exactly one `is_default` godown (the first one made; making
  another the default moves it), and `Godown.default_for(branch)` makes a "Main Store" when a branch has none.
  **Write stock only through `apps/inventory/stock.py`** — `resolve_godown(branch, godown)` (the godown
  named, else the branch's default; refuses a godown from another branch), `stock_row()` and `add_stock()`.
  A bare `Stock.objects.get_or_create(product=, branch=)` is a bug now: it misses the godown.
  - Sales name their godown (`Sale.godown`, picked at the POS); the stock guard counts that godown, and a
    sale naming none counts and dispatches from the default. Dispatch, and restoring stock when a
    dispatched sale is deleted, use the same godown.
  - Staff can be tied to one godown (`User.godown`, Users → Edit) inside their branch:
    `users.permissions.home_godown` locks the POS to it and the serializer refuses any other.
  - Transfers go godown to godown (`from_godown`/`to_godown`), inside a branch or across, and never move
    more than the source holds unless the trial run is on. POs carry a "Deliver to" `godown` that
    `_receive_delivery` and GRN lines credit; adjustments name a godown; opening stock and imports go to
    the first branch's default godown. The Android app sends no godown, so its sales use the default.
  - Screens: Inventory → **Branches & Godowns** (`/inventory/branches/`) sets them up; the API is
    `/api/godowns/` (a godown holding stock cannot be deleted, the default cannot be switched off).
- **Several shops (`inventory.Branch`).**Stock, sales, POs/GRNs, expenses, income and petty cash all carry
  their shop. Three things make shops separate rather than just labelled:
  - **Staff are tied to their shop** by `users.permissions.home_branch(user)`: anyone with `User.branch` set
    who is not admin/manager/accountant/Sales & Credit Manager. For them the POS opens on that shop with the
    dropdown locked, `SaleSerializer.validate` refuses a sale for any other shop, and the Sale, Quotation and
    Transaction querysets are narrowed to it. A user with no shop set is not restricted.
  - **Each shop has its own cash book** (`LedgerAccount.branch`), made by
    `vouchers.ensure_branch_cash_books()` — on a new `Branch` (finance signal) and when the money accounts
    are listed. The first time, the oldest shop *adopts* the existing Main Cash Book instead of getting a
    copy. `money_accounts` offers a shop its own cash book plus every company-wide one (banks, Petty Cash) and
    never another shop's; the POS and the payment screens preselect it, and `post_to_books` falls back to the
    sale's shop cash book before the Main Cash Book.
  - **A P&L per shop.** `Voucher.branch` (the "Shop" box on both voucher screens; blank = company-wide; copied
    onto a reversal; set from the sale on the Sales Accounting voucher). `profit_and_loss(..., branch=)` and
    `/api/profit-loss/?branch=` narrow every source to the shop and count a voucher only if it names it.
    Taxes paid name no shop, so a shop's P&L leaves them out and says so (`branch_note`). The cash flow and
    balance sheet are still company-wide only.
- **The price on a POS line is the seller's.** `price_at_sale` is sent per line (list price by default,
  editable in the cart, flagged but allowed below cost); the serializer only refuses a negative one.
- **"Received into".** Every till payment can name the cash book or bank ledger the money went into —
  `Transaction.deposit_to`, limited to live cash/bank ledgers (`sales/serializers.py::money_account`), listed
  for any signed-in user at `/api/transactions/money_accounts/` and filled by `static/js/money_accounts.js`
  on the POS, Credit Sales, Debtors and Sales Accounting screens. `post_entry` takes `account`, defaulting to
  the seller's choice (`sales_ledger.till_account`), stores it as `SalesLedgerEntry.confirmed_account`, and
  `post_to_books` debits it; only when neither names one does it fall back to the Main Cash Book / default bank.
- **Credit sales take an optional deposit** in the POS (`apps/sales/templates/sales/pos.html`), recorded as a
  `Transaction`; the "credit" filter on `/api/sales/?status=credit` annotates paid totals and returns underpaid sales.
- **`Sale.total_amount` is declared twice in the model** (`apps/sales/models.py`). Known quirk — the second
  declaration wins; don't "fix" it as a no-op cleanup without checking migration history.
- **`SystemSettings` is a singleton.** Its `save()` blocks creation of a second row. Read it via
  `SystemSettings.objects.first()`.
- **The live POS is `apps/sales/templates/sales/pos.html`** (`POSView.template_name`). A dead
  `core/templates/sales_pos.html` stub used to shadow it in searches; it has been deleted.
- **Test coverage is thin and uneven.** `apps/crm/tests.py` (~840 lines) and `apps/inventory/tests.py` (the PO
  delivery flow) are the real suites and the model to copy. The other apps' `tests.py` are empty stubs, and
  `tests/test_sales_flow.py` is a smoke test.
- **`annotate()` with an aggregate silently drops `Meta.ordering`.** The resulting queryset has *no* ORDER BY,
  so paginating it returns rows in an arbitrary order per page — duplicates on one page, omissions on the next.
  This bit the CRM list for real. Always `.order_by(...)` with a unique tiebreaker (id) after annotating
  anything you intend to paginate; see `apps/crm/views.py::_with_payments`.
- **Stock In vs Out exports per item as well as whole.** `?product=<id>` on
  `inventory:stock_movement_export` narrows the workbook to one item while every other filter still applies,
  and the filename picks up the item's name so a folder of them stays readable. The report puts an Export
  button on each item's card; `_movement_filters` reads the parameter and `_movement_products` applies it.
- **One-off scripts live in `scripts/`.** Mostly `verify_*.py` / `reproduce_*.py` debugging aids, server
  provisioning/hardening shell scripts, seeders, and the docs capture tooling — not part of the runtime.
  Don't import from them.
- **Security scan artifacts live in `reports/security/`** (Bandit, Safety). Treat as outputs; regenerate rather
  than hand-edit.

# AGENTS.md

## Purpose and authority

This file is the authoritative current architecture and product contract for
Qota. It applies to every human and agent changing this tree. The code,
fixtures, and patches are the evidence. When this file and the code disagree,
trust the code and update this file in the same change.

A checkout may add local workflow in `AGENTS.local.md`. That file cannot
weaken this contract, and a published clone does not require it.

Do not describe unimplemented behavior as current law.

## Secrets and Credentials Handling

This policy applies permanently to all AI agents operating on this repository,
regardless of model, provider, tool, or reasoning level. It covers all
development, auditing, testing, migration, diagnostic, version-control,
publishing, integration, and reporting work, including credentials for external
services accessed from this environment.

**Core principle:** local processes may use credentials for authorized
operations, but sensitive values must never enter the LLM context. This policy
is a behavioral contract for agents, not a technical access barrier; effective
enforcement depends on operating-system permissions, isolation, and environment
controls.

- **Scope across all media:** Protect passwords, tokens, keys, session data,
  embedded authentication URLs, and other secrets regardless of storage format,
  location, or mechanism—including files, environment variables, configurations,
  databases, containers, external services, secret stores, execution logs, and
  tool responses. Excluding a resource from version control does not make it
  safe to read.
- **No direct exposure:** Never read, print, copy, or incorporate sensitive
  values into prompts, tool outputs, user responses, reports, documentation,
  commits, screenshots, or command-line arguments where they may leak into logs
  or process listings.
- **Safe inspection and local filtering:** When configuration discovery is
  needed, inspect only variable names, non-sensitive metadata, or availability
  status (configured vs. missing) without exposing values, fragments, or
  lengths. Filter or strip sensitive data locally before any output reaches the
  model; never rely solely on provider-side redaction.
- **Authorized local authentication:** Local authentication mechanisms, runtime
  secret retrieval, and environment-backed credentials remain allowed for
  authorized operations without exposing values to the agent. Do not execute
  untrusted configuration files directly as shell code, and do not persist or
  alter authentication settings without authorization.
- **Safe searches, diagnostics, and temporary state:** Constrain searches and
  diagnostic commands so they avoid credential stores, unfiltered configuration
  or environment dumps, and verbose tracing modes that emit secrets. Keep
  auxiliary temporary files strictly minimal, avoid storing literal secrets in
  them, apply restrictive permissions, keep them out of version control, and
  delete them immediately after use.
- **Exceptional authorization:** If an operation unavoidably requires viewing
  or displaying a sensitive value, stop, explain why access appears necessary,
  propose non-exposing alternatives, and wait for explicit user authorization.
  Authorization to run an operation never implies authorization to expose its
  credentials.
- **Accidental exposure:** If a secret is exposed unexpectedly, stop the
  action, do not repeat or record the value anywhere, notify the user of the
  affected credential category and context, and recommend rotation or
  revocation when appropriate. Do not claim compromise without evidence and do
  not revoke or modify credentials without user authorization.

## Product identity

Qota is a Frappe app for service providers. It administers contracted
services, records incidents, bills service, keeps the debt ledger, records
payments, coordinates service suspension and reconnection, and governs
optional cash custody and treasury foundations.

The app name is `qota`. The version constant is `__version__` in
`qota/__init__.py`. Frappe owns the framework. This repository contains the
Qota app. Select field values and DocType names stay English. Spanish translations
are managed exclusively via GNU gettext in `qota/locale/main.pot` and
`qota/locale/es.po` (`qota/translations/es.csv` is retired).

Qota owns the business, administrative and operational domain of service
providers. It runs with Frappe alone and declares `required_apps = []`. Its
installation and migration hooks manage its own roles, catalogs and navigation.

### Frontera de integración empresarial

Las aplicaciones complementarias se adaptan a las operaciones públicas de Qota
y gestionan sus propias identidades técnicas y permisos. En Qota no se
registran procesos, canales, conversaciones, notificaciones ni automatizaciones
externas. Las operaciones de facturación y cobranza permanecen en los
controladores, ledgers y reportes empresariales nativos.

`qota.service_management.institutional` conserva `validate_configuration`,
`local_datetime` y los validadores de semana, excepciones y ubicaciones que
utiliza Institutional Settings. Cada consumidor es responsable de sus
proyecciones de lectura.

`Service Incident Report` pertenece a `Service Management` y admite cualquier
tipo de servicio. La operación Python de servidor `create_service_incident_report`
requiere un actor System Manager y valida que el Contract Service pertenezca
al Service Contract indicado. El servidor asigna la fecha y hora del reporte
y el estado inicial Pending. El permiso nativo de System Manager permite
lectura y reconocimiento, sin creación manual, cambio de nombre ni
eliminación. El controlador comprueba el origen del alta incluso en
`db_insert`, protege la descripción, las referencias y la fecha original, y
serializa el reconocimiento Pending → Seen. El primer reconocimiento registra
el actor y la fecha del servidor. Los guardados posteriores preservan esos
valores.

`Archived Water Issue Report` belongs to Service Management. System Managers
have read access to the immutable archive, including original report references,
acknowledgment and attached files. The ordinary service incident controller
applies to live reports.

## Modules

`qota/modules.txt` lists four modules, in this order:

- `Service Management` holds subscribers, premises, contracts (`Service Contract`,
  `Service Contract Log`), service catalog (`Service Type`,
  `Service Category` (with `Service Category Member`), `Service Type Policy Revision`, `Weekday`,
  `Service Policy Weekday`), contracted services (`Contract Service`,
  `Contract Service History`), service suspension and reconnection lifecycle
  (`Service Status Cycle`, `Service Status Cycle Obligation`, operationally
  replacing `Service Suspension` and `Service Reconnection`), `Service Charge Type`,
  contractual `Benefit Discount` assignments, service incident reports, and institutional settings.
- `Billing` holds `Billing Settings`,
  `Billing Year`, `Billing Cycle`, `Service Rate`,
  `Service Charge Rate`, `Meter Reading`, `Discount Rule`,
  `Monthly Bill`, `Billing Regularization` (with `Billing Regularization Item`),
  `Connection Bill`, and `Service Charge` (operationally replacing
  `Service Fine`).
- `Collections` is registered in `qota/modules.txt` (`qota/collections/`) as
  the third domain module and owns `Collections Settings`, `Debt Ledger Entry`,
  `Advance Ledger Entry`, `Advance Operation` (and `Advance Operation Allocation`),
  `Payment Receipt` (and its child tables, including `Payment Receipt Payment`),
  `Payment Verification`, `Payment Receipt Adjustment`,
  `Debt Refinancing` (and `Refinancing Settled Debt`, `Refinancing Projected Surcharge`,
  `Amortization Schedule Item`, `Debt Refinancing Revision`), and the Collections
  reports (`Aging Report`, `Daily Collection`, `Customer Statement`,
  `Advance Payments`, `Advances and Surpluses`).
- `Treasury` (`qota/treasury/`, replacing the former `Expenditures` module) is
  the fourth domain module and owns `Treasury Settings`, `Treasury Enablement Cycle`,
  `Currency Denomination`, `Collection User`, `Collection Point` (with
  `Collection Point Assignment`), `Treasury Account`, `Treasury Opening Balance`,
  `Cash Session` (with `Cash Count Denomination` and its `Cash Session Opening`
  and `Cash Session Closing` print formats), `Cash Session Exceptional Closure`,
  `Treasury Ledger Entry`, `Treasury Beneficiary`, `Income Category`,
  `Income Receipt`, `Expense Receipt`, `Treasury Transfer`, `Fund Advance`,
  `Fund Settlement` (with `Fund Settlement Expense`), `Treasury Reconciliation Item`,
  `Treasury Reconciliation Operation` (with `Treasury Reconciliation Allocation`),
  `Treasury Account Reconciliation` (with `Treasury Account Reconciliation Item`
  and `Cash Count Denomination`), and `Treasury Period Lock`. Treasury owns its
  monitor, eight reports, the relocated `Expense Category`, and the historical
  `Expense Voucher` records and print format retained for read-only use.

A DocType stays in the module that owns its files under
`qota/<module>/doctype/`. Menu changes do not move DocTypes between modules:
technical ownership and visual placement in Desk sidebars are independent
(for example, `Service Rate`, `Service Charge Rate`, `Discount Rule`, and
`Meter Reading` are owned by `Billing` while surfaced operationally under
`Service Management`). Shared cross-module primitives live in `qota/common/`
(`money.py`, `dates.py`, `events.py`) outside `qota/modules.txt`; module-level
helper modules remain internal to their owning module, and cross-module
collaboration runs through DocType controllers and their public operations
without direct circular dependencies.

## Framework-first architecture and responsibility boundaries

Use Frappe as the application framework and implement only the functionality
that belongs to Qota's business domain. Do not rebuild capabilities that Frappe
already provides adequately.

Prioritize native Frappe mechanisms:

- Native document lifecycle (`insert`, `save`, `submit`, `cancel`, `delete`).
- Native `Role` and `DocPerm` authorization in each DocType JSON, managed via
  Role Permission Manager, allowing administrators to define custom roles.
- Field-level restrictions via `permlevel`.
- Record-level restrictions via native `User Permission` (for example,
  restricting users to specific `Treasury Account` or `Collection Point`
  records).
- Multi-step approvals via native Frappe `Workflow`.
- Native naming (`autoname` / `NamingSeries`), reserving custom atomic counter
  helpers strictly for concurrent transactional series where MariaDB
  `REPEATABLE-READ` gap locks on missing `tabSeries` keys would otherwise cause
  deadlocks.
- Native database transactions and row-locking APIs (`frappe.get_doc(..., for_update=True)`
  when child rows also require locking, and `frappe.db.get_value` /
  `frappe.db.get_values(..., for_update=True, wait=...)` or parameterized
  locking reads when only header rows should be locked).
- Document validations in controllers and native Desk forms, lists, dialogs,
  and actions.

Do not maintain parallel permission engines, per-account capability tables,
custom permission types, or hardcoded role-name checks in Python controllers
when native `DocPerm` / `User Permission` authorization applies. Preserve native
authorization across all entry points (Desk, RPC `@frappe.whitelist()`, API,
and internal operations) and never use `ignore_permissions` to bypass end-user
authorization. Business invariants (such as field immutability, restricted
collection point assignment, valid current-day open cash session, sufficient
available funds, immutability of confirmed records, and blocks from pending
verifications) reside in the owning controllers and apply regardless of user
role.

Distribute code responsibilities strictly:

- Operations belonging to a DocType reside in its controller.
- Operations genuinely shared across DocTypes within one module reside in that
  module.
- Genuinely cross-module primitives reside in `qota/common/` (or `qota/roles.py`
  for default role provisioning coordinated by `qota/setup.py`).
- Do not introduce generic service layers, wrappers, coordinators, or mandatory
  snapshot frameworks without demonstrable technical or business necessity.
- Where an operation must detect concurrent changes between preparation and
  confirmation (such as `Payment Receipt`), use a DocType-specific,
  server-generated persistent JSON snapshot validated under transactional locks
  at confirmation without silently refreshing stale state or holding locks
  across user editing.

## Desk navigation

Frappe 16.50 and later splits navigation into three steps:

1. Desktop shows one icon per app. Qota is registered in
   `add_to_apps_screen` in `qota/hooks.py`. The `name` must be the app name
   `qota`. A display title such as `Qota` does not attach the dock.
2. The dock is the narrow column of sidebar icons. The shipped dock is
   `qota/dock/qota/qota.json`, in this order: Collection, Billing,
   Service Management, Treasury. Opening the app lands on Collection.
3. A module keeps the sidebar titled with its name, because that is the
   sidebar the desk uses for the module. A module may also own extra
   sidebars. Each sidebar has its own desk URL, so a refresh stays on that
   sidebar. DocTypes stay in their modules.

Each of the four operational sidebars begins with a native `Home` workspace
link, translated as `Inicio`, using Frappe's `house` icon. The Dock opens
that workspace by default. Home uses Frappe's page title, indicators and
Refresh action. Its sections use native Desk colors and typography and adapt
to the available width. The projections use native document, field and record
permissions and identify the visible scope. Incomplete evidence for a derived
indicator makes that indicator unavailable. Home provides links into the
operational lists and permitted reports.

The apps screen hides the dock. The dock appears after the app icon is
opened. `Desktop Settings` → `Desktop Page` = `Apps` is the new home. `Desktop
Icons` is the old grid.

The four operational sidebars use the icons in `qota/public/icons/icons.svg`.
The drawings are Qota's Soft Duotone vector symbols (`viewBox="0 0 24 24"`, pure
SVG path geometry compatible with hidden sprite containers): `currentColor`
strokes, a 10% `soft-body` fill and a 50% `soft-accent` detail through Frappe's
`soft-icon` classes, so a tile's ink carries hover, active and dark mode. Hover
microanimations run through `--icon-motion-opacity` and respect
`prefers-reduced-motion`. The app mark remains the teal drop in `logo.svg` and
`favicon.svg`.

- `Collection` (Cobranza), module Collections, icon `collections-wallet-duotone`.
  The glyph is a rounded horizontal wallet with a lateral clasp, an accent snap
  button, and a visible banknote tucked into the top opening that rises slightly
  on hover. Home opens at `/desk/collection`. The other root links are
  Payment Receipt, Payment Verification, Debt Refinancing, Debt Ledger Entry,
  Payment Receipt Adjustment.
  Advances has Advance Operation and Advance Ledger Entry. Reports has
  Daily Collection, Customer Statement, Aging Report, Advance Payments, and
  Advances and Surpluses. Settings has Collections Settings. File:
  `qota/collections/sidebar/collection/collection.json`.
- `Service Management` (Gestión de servicios), module Service Management, icon
  `service-management-portfolio-duotone`. The glyph is a horizontal
  administrative portfolio with a split opening seam, a central accent clasp,
  and a centered top handle that lifts slightly on hover. Home opens at
  `/desk/service-management`. The other root links are Subscriber, Premises and
  Service Contract. Operations has Service
  Status Cycle, Service Incident Report and Meter Reading. Services has Service Type,
  Service Category, Service Rate, Service Charge Type and Service Charge Rate.
  Benefits has Discount Rule and Benefit Discount. Reports has Delinquent
  Subscribers and Service Suspensions. Settings has Institutional Settings. File:
  `qota/service_management/sidebar/service_management/service_management.json`.
- `Billing` (Facturación), module Billing, icon `billing-invoice-duotone`. The
  glyph is a vertical sawtooth-bottom invoice with interior lines and an
  overlapping accent coin bearing a vector dollar sign that rises on hover.
  Home opens at `/desk/billing`. The other root links are Monthly Bill, Billing Regularization,
  Connection Bill and Service Charge. Reports has Billing and Collections,
  Billing Regularizations. Billing Continuity loads separately inside Home and
  uses the common contract-period resolver. Its paginated detail accepts
  contract and date filters and retains the existing authorized issuance action.
  Native read permissions scope the contracts, billing years and cycles. Settings has
  Billing Year, Billing Cycle and Billing Settings. File:
  `qota/billing/sidebar/billing/billing.json`.
- `Treasury` (Tesorería), module Treasury, icon `treasury-safe-duotone`. The
  glyph is a rounded safe with an interior door seam, lateral hinges, bottom
  supports, a three-spoke accent dial that rotates on hover, and a corner
  accent coin bearing a vector dollar sign that rises slightly on hover. Home
  opens at `/desk/treasury` and uses the Treasury Monitor. The other root
  links are Cash Session, Collection Point, Treasury Account, Income Receipt
  and Expense Receipt. Operations has Treasury Opening Balance,
  Cash Session Exceptional Closure, Treasury Ledger Entry, Treasury Enablement
  Cycle, Treasury Transfer, Fund Advance and Fund Settlement. Reconciliation
  has Treasury Reconciliation Item, Treasury Reconciliation Operation, Treasury
  Account Reconciliation and Treasury Period Lock. Reports has Treasury Account
  Statement, Collection Point Statement, Cash Session Summary, Income and Expenses, Treasury Fund Status,
  Pending Fund Advances, Treasury Reconciliation Status and Treasury Transfer
  History. Settings has Collection User, Treasury Beneficiary, Currency
  Denomination, Income Category, Expense Category and Treasury Settings. The
  sidebar is `qota/treasury/sidebar/treasury/treasury.json`.

Contract Service is accessible from Home and from links on Service Contract and
related forms. The symbols `governance-house-duotone` and `expenditures-coin-duotone`
remain in the sprite and are unused.

Sidebar item labels and dock titles are stored in English. The desk
translates sidebar labels. `qota/public/js/dock_labels.js` translates the
dock titles when drawing. Do not save the translated words back onto the
Dock Item.

The app mark and favicon are the flat drop in `qota/public/logo.svg` and
`qota/public/favicon.svg`. These files are served from the app `public/`
tree. A browser can keep the previous SVG for hours. A hard reload picks up
a new sprite. `bench build` is not required for these files.

The legacy `qota/workspace_sidebar/` format was removed; Frappe 16.50 sidebars
live in `<module>/sidebar/<name>/<name>.json`.

A pinned dock stays visible. A floating dock stays off-screen until the
pointer touches the left edge.

## Billing

Consolidated monthly billing (`qota/billing/engine.py`) evaluates all active/suspended
`Contract Service`s of a `Service Contract` in `Decimal` (`ROUND_HALF_UP`, Largest
Remainder reconciliation across sub-segments), using the same currency precision as Collections:
- `Billing Settings.cycle_start_day` (`1..28`) is locked once cycles exist and may be
  changed only via `change_cycle_start_day`, creating a contiguous transition `Billing Cycle`
  whose fixed component prorates against ordinary reference durations even under `Full Charge`.
- Every `Billing Cycle` snapshots `reading_window_days_applied`, `reading_window_start`,
  `reading_window_end`, and `earliest_billing_date`; both cycle submission and `Monthly Bill`
  submission enforce `earliest_billing_date`. `reading_window_days == 0` is blocked whenever
  active/suspended or pending `Metered` services exist.
- `Meter Reading` tracks `contract_service`, `billing_cycle`, `reading_type` (`Periodic` and
  operational/replacement types), `recorded_at`, `is_late_reading`, `is_rollover`, and
  `exception_reason` (supporting late unbilled `Periodic` readings with reason and rollover
  formula `(meter_max_reading - prev) + curr`). With a positive modulus every
  reading must satisfy `0 <= reading < meter_max_reading`.
- `Service Rate` (`Standard` | `Individual`, `Individual > Standard`) supports historical
  lookup independent of current `status`. Standard pricing uses category,
  service type and billing basis. New standard rates require current membership,
  while prior rates remain valid for assigned services after catalog changes.
  Individual pricing uses contract and service type, optionally binding one
  specific Contract Service. Particular services outside their assignment
  category require individual pricing. Pricing supports `Flat Rate` + `Metered` coexistence (`Progressive Tiered`
  | `Block Reached`), strictly ascending ordinary `effective_from`, explicit confirmation of a validity date affecting submitted bills,
  and controlled `end_individual_rate`. `cistern_fee` and `additional_fees` are retired from
  engine calculation.
- `Discount Rule` (`General` | `Service` × `Percentage` | `Fixed Amount`) follows the seven-step
  pipeline: service percentages are additive and each fixed rule applies once per
  eligible contracted service across its sub-segments (with `allow_discounts == 1`), `General Percentage`
  applies to eligible net subtotal, and `General Fixed Amount` applies to remaining invoice net
  independent of `allow_discounts` without distributing general discounts across child items.
  Multi-contract competition under `max_discounts_per_subscriber` evaluates all contracts of a
  subscriber simultaneously under canonical row locks (`contract_discount_selection_priority`,
  `benefit_selection_priority`), leaving competing contracts `Pending` when a sibling lacks a reading.
- `reprocess_cycle_bills`, `reset_status`, and `update_dle_totals` are retired. Unbilled contracts
  in submitted `Pending` cycles are resolved incrementally via `process_pending_bills`.
  Earlier required readings and accrued cycles take precedence during late capture and billing.

`Service Charge` (`SCH-.YY.-.#####`) unifies non-recurring `Fine` and `Surcharge` charges
against a non-terminated `Contract Service`, resolving historical rates from
`Service Charge Type` and `Service Charge Rate` (`Service Category > Service Type > General`,
where `0` is valid and missing rates raise `MissingServiceChargeRate`), respecting the
four independent modification flags in `Billing Settings` (`allow_connection_charge_modification`,
`allow_reconnection_charge_modification`, `allow_fine_modification`,
`allow_surcharge_modification`), and creating a `Debt Ledger Entry` (`Service Fine` or
`Surcharge`) on submit without creating a suspension implicitly. Automatic late payment
surcharges on overdue `Monthly Bill` obligations are configured per `Service Type` /
`Service Type Policy Revision` and `Service Charge Rate` (`Daily Fixed Amount` or
`Daily Percentage`), attributed internally per contracted service on the consolidated bill
using Largest Remainder reconciliation without fragmenting the bill into multiple ledger entries.
`Connection Bill` is bound to `Contract Service` and resolved from the native `Connection` rate.
`Billing Settings` retains billing due-date parameters (`days_until_due`, `connection_debt_deadline_days`)
and keeps `apply_late_fee` retired.

`Billing Regularization` (`BREG-.YY.-.#####`) owns period exclusions, bill
replacements, economic adjustments and debt waivers. The child records identify
each contract, historical bill or obligation, the authorized distribution and
execution outcome. A tariff confirmation prepares a draft. Economic execution
requires a reviewed submission and revalidation against the contract's current
financial state. Adjustments use the original net plus effective signed price
changes as their base. A waiver affects settlement. It preserves the invoice price.
A closed contract is excluded. An open contract can receive a current economic
adjustment to a bill from a closed year. Formalized refinancing agreements
retain their schedules and interest. A pending proposal requires review after
changes to its captured bill or related obligations.

Every positive regularized period generates its own independent
`Debt Ledger Entry` (`Regularization Adjustment`) carrying its own amount,
outstanding balance, due date, settlement components, `billing_period`,
`monthly_bill`, `is_independent_charge` flag, and idempotent
`regularization_charge_key`. `Billing Settings.regularization_charge_mode`
(`Per Period` | `Consolidated`, default `Per Period`) stays exclusively in
`Billing Settings` and controls only how independent regularization charges are
presented and selected in `Payment Receipt`, never altering existing ledger
entries or their economic independence. Open monthly bill adjustments
(`is_independent_charge = 0`) remain grouped onto their bill's monthly line with
the original due date while keeping late surcharges on a separate line.
Independent charges (`is_independent_charge = 1`) use the authorized due date:
`Per Period` presents each period individually, whereas `Consolidated` groups
the contract's pending independent charges from the same `Billing Regularization`
into one operational receipt line whose balance is the dynamic sum of its
individual ledger entries, distributing applied payments or credit strictly by
origin-period seniority (`billing_period` oldest first, deterministic tie-break).
Subsequent corrections, waivers, aging, arrears, surcharges, refinancing, and
reversals operate directly on each individual `Debt Ledger Entry`. The original
invoice and its receipts retain their amounts.

An authorized decrease first reduces outstanding obligations. Previously
settled eligible amounts in excess of that reduction generate available
credit, including refinanced principal. Historical waivers do not generate
credit. An overpaid late surcharge is valued using its recorded days, balances
and rates. A paid invoice's tariff increase creates an independent charge.

The billing engine, manual invoice sequence, gap monitor and contract closure
read the same contract-period evidence. An executed exclusion resolves the
period until its authorized reversal. Confirmed advances or receipts, fictitious
suspensions and artificial bills have no role in representing an exclusion.

## Collections

Collections Home summarizes new tender by effective payment date, issued
outstanding obligations by due date, active refinanced principal and
available advances and credit under the reader's permissions. The native
Payment Receipt list retains the daily operating dashboard and cash session actions.

The native Payment Receipt list shows institutional daily collection and receipt
counts, the operator's cash session when Treasury is enabled, and quick filters
that combine with the native filter dialog. Daily confirmed funds
use the effective payment date and the tender breakdown shared with Daily
Collection. The pending verification amount is the new non-cash amount of
authorized pending receipts. The daily receipt count and Today filter use the
record's creation date. Native read and record permissions constrain each
population before aggregation.

`Collections Settings` (Single with `Payments` and `Refinancing` tabs) governs partial cash payment authorization (`allow_partial_payments`, default `0`),
optional cash change calculation on submit (`enable_change_calculation`, default `0`),
optional non-cash payment verification (`enable_payment_verification`, default `0`, effectively forced on whenever `Treasury Settings.enable_treasury == 1`),
and refinancing policies (`installment_due_days`,
down payment requirement/minimum percentage/validity days, and interest/capitalization policies).
`allow_partial_payments` restricts cash partial payments only and never blocks
partial application of `Available Credit` without cash on eligible obligations.
When `allow_partial_payments` is disabled and any cash is applied toward
obligations, every selected operational unit (including individual obligations,
open monthly bill groups, and `Consolidated` regularization groups) must be
settled in full.

Charges are `Debt Ledger Entry` documents in `Collections`, carrying explicit
settlement decomposition (`paid_amount`, `advance_applied_amount`,
`refinanced_amount`, `waived_amount`, `adjustment_credit_amount`), mandatory
origin references (`reference_doctype`, `reference_name`), uniform `Period` (`MM-YYYY`
stored in `billing_period`), scheduled refinancing installment metadata
(`scheduled_date`, `scheduled_period`, `refinancing_installment_id`, `installment_number`,
`principal_component`, `interest_component`), temporary reservation state
(`is_reserved`, `reservation_type`, `reserved_by_doctype`, `reserved_by_name`,
`reserved_by_refinancing`, `reserved_until`), and payment status
derived from the ledger. Each new obligation matches the contract and amount
of a submitted source. Settlement components are nonnegative and their sum cannot exceed the charge.
Operational orders retain their `Executed` status.

`Advance Ledger Entry` (`ALE-.YY.-.######`, append-only) is the single FIFO source of truth
for contractual monthly advances and available credit (`Credit` and `Debit` movements, `remaining_amount >= 0`,
`pool_balance_after >= 0`, `authorized_destination`, eligible concepts, and origin receipt
traceability). New ordinary deposits require a consecutive selection of eligible future
monthly periods, with an amount equal to the server estimates. The estimates never freeze
tariffs, reserve funds for specific months, or create future invoices or obligations.
Upon issuance, an eligible Monthly Bill consumes available FIFO advances against its actual
ledger balance, including partial coverage independently of ordinary payment settings.
Chronological settlement, the active-service exception, and reservations apply.
Automatic application is exclusive to Monthly Bill. Overdue settlement materializes any
applicable independent surcharge. Payment Receipt settles issued obligations using money, available credit, or both.
In automatic mode the receipt uses available credit first. Manual mode accepts an
explicit amount up to the available balance and the selected obligations. An entirely credit-funded settlement records zero cash.
`Advance Operation` (`ADV-.YY.-.#####`) converts monthly advances into available
credit, transfers authorized balances as available credit at the destination,
refunds money or records voluntary renunciation. When `Treasury` is enabled,
`Refund` requires an authorized origin container (`Collection Point` with a
valid open `Cash Session` or `Treasury Account` accessible under native
permissions) with sufficient available funds, atomically recording the `Advance
Ledger Entry` debit and `Treasury Ledger Entry` outflow (never creating an
`Expense Receipt`), while `Conversion`, `Transfer`, and `Renunciation` generate
zero `Treasury Ledger Entry` movements. The institution explicitly
enables transfers, recipient classes and partial transfers. Historical manual
applications remain available for audit.

`Payment Receipt` supports five closed native payment methods (`Cash`,
`Bank Transfer`, `Bank Deposit`, `Card`, `Check`) plus authorized custodial
re-application on single or combined payments (`Payment Receipt Payment`),
distinguishing the backed effective payment date (`payment_date`, used for late
surcharge evaluation) from registration (`registered_at`) and verification
(`verified_at`). With `Treasury` enabled, every new `Payment Receipt`—including
100% non-cash and combined receipts—requires an authorized `Collection Point`
and a valid current-day `Open` `Cash Session` to create, save or submit the
receipt. When the operator lacks a valid session, Desk shows an informational
message in the receipt list and directs a direct new-form visit back to that
list. The operator opens a session or closes a prior-day session using the
corresponding list action. A current session permits immediate access to the
form. With Treasury disabled, Desk allows the normal add flow and hides the
cash-session banner. The controller validates the session requirement
transactionally on each draft write and submission. Non-cash
components never increase physical cash in the session count. Cash change validation checks
available cash plus cash tendered ($A_{\text{CP}} + \text{received} \ge \text{change}$)
and records only `net_cash_retained` in `Treasury Ledger Entry` alongside
`cash_received` and `change_returned`.

When verification applies (`enable_treasury == 1` or
`enable_payment_verification == 1`) and a receipt includes any non-cash
component, submission places the indivisible receipt in `Pending Verification`
and creates `Payment Verification` (`PVER-.YY.-.#####`, `Pending` → `Approved` |
`Rejected`) via `doc_events` in the same transaction:
- While `Pending`, obligations are reserved (`reservation_type = 'Payment Verification'`),
  committed `Available Credit` is held, combined physical cash is encumbered in
  the `Collection Point` as `verification_reserve_delta` ($R^{\text{verif}}$),
  and the `Service Contract` (not other contracts of the same subscriber) is
  blocked under canonical locks from any new `Payment Receipt`, any suspension
  or fine (`Service Status Cycle`, `Service Charge`), and any modification to
  existing obligations (`Monthly Bill` / `Connection Bill` / `Service Charge`
  cancellation, `Debt Refinancing`, `Billing Regularization`, `Advance Operation`,
  `Payment Receipt Adjustment`), while ordinary monthly billing and read queries
  continue normally.
- Approving `Payment Verification` validates native permissions and `User Permission`
  access on the destination `Treasury Account`. A unique server-managed key on
  `Payment Receipt Payment` arbitrates concurrent claims of the same normalized
  `(account, method, reference)`. Authorized cancellation releases that claim
  in the same transaction. Approval credits non-cash funds directly
  to the `Treasury Account`, releases $R^{\text{verif}} \to A$ in the
  `Collection Point` without a second physical cash entry, settles the receipt
  at its effective `payment_date`, and never alters historical closed sessions.
- Rejecting `Payment Verification` (mandatory reason) atomically cancels the
  `Payment Receipt` (`docstatus = 2`), releases reserved obligations and held
  credit, leaves the rejected non-cash component unapplied, and converts any net
  cash actually retained by the institution into free `Available Credit`
  (`Advance Ledger Entry`) on the original `Service Contract` (releasing
  $R^{\text{verif}} \to A$ in `Treasury Ledger Entry` without fictitious refunds
  or double income counting).

`Payment Receipt` enforces chronological order per concept, with the exception
that newer `Monthly Fee` bills covering `Active` services may be paid even when older
`Monthly Fee` bills are captured in an open executed `Service Status Cycle` of another
service on the same contract. It supports configurable partial payments, cash change on eligible submissions when enabled,
and refinancing operations (down payment formalization, early installments, extraordinary
principal payments, and early settlement). It derives `current_debt` and `total_pending`
server-side as informational snapshots and blocks cancellation when downstream financial
or operational dependencies exist. When `Treasury` is enabled, cancelling a
confirmed `Paid` receipt (including receipts from prior closed sessions or
periods) never mutates historical sessions, counts, or original ledger entries;
instead it executes in the current effective date under either `Effective Refund`
(outflow from an authorized container with sufficient available funds) or
`Retain in Custody` (retaining $R^{\text{cust}}$ and `custodial_remaining_amount`
for traced re-application or refund without automatic `Advance Ledger Entry`
credit). `Payment Receipt Adjustment` (`PRA-.YY.-.#####`) records
verified subscriber cash-delivery differences (`Underpayment` creating a `Payment Difference`
obligation; `Overpayment` crediting `Advance Ledger Entry`) only while the
originating `Cash Session` is not closed, without mutating the original
receipt or shifting cashier shortages onto the subscriber.

A pending verification commits its custodial reapplication amounts on the
cancelled source receipts under the same row locks used for refunds and
reapplications. Rejection releases the commitment. Approval releases it and
consumes the source balance and ledger reserve in the same transaction. A
custodial refund uses an operation UUID established before confirmation. Its
unique immutable `Treasury Ledger Entry` records the request and the balance
after the refund. The locked source receipt links the UUID to that entry in
the same transaction. Replaying the same UUID with matching parameters returns
the original result. A separate refund requires a new UUID.

`Daily Collection` applies native document and report restrictions before it
aggregates. Its rows separate net physical cash, non-cash tender, reapplications
of custody, prior advances and available credit, change, and total settlement.
New receipts store physical cash net of change in `net_cash_retained`. The
report interprets older receipts using their recorded tender breakdown or
historical payment mode.

Verification detail and decisions require native access to the verification,
receipt, and every involved collection point, treasury account and custody
source. Restricted verification snapshots are excluded from standard
read permissions. Operators can obtain authorized payment lines through the
verification detail operation.

The receipt uses one native Desk form. Choosing the contract loads subscriber and
premises information, available advances and the full outstanding amount of each
eligible obligation, including any valid down payment from Debt Refinancing.
The Payment Items child grid stays visible when empty. Removing or editing a
row changes the draft selection and is validated against the same settlement
rules as confirmation. Refreshing a draft preserves its selections.
Actions prepare monthly advances, early installment payments, principal payments and
refinancing settlement. Refinancing payments are separate from advances.
Monthly advances, the down payment and prepared refinancing operations appear
in the same grid. On native Submit, enabled cash receipts with a positive
amount due prompt for money tendered and calculate the change to return at
institutional currency precision. Submission recalculates the required amount
against the locked financial state and rejects stale or insufficient confirmation.
Only the required net amount is recorded as income. New advance credits require
an explicit operation. Historical free deposits, surplus credits, receipt-based advance applications and
receipt fields remain available for reporting, printing, authorized reversals and
historical reconciliation. Treasury owns future
funds, cash sessions, denominations, and cash movements.
The monthly advance dialog selects a consecutive prefix of
eligible future periods in open billing years and displays each estimate and
the total. The receipt records that amount and uses existing balances for information. Missing services or
billing information can prevent a reliable estimate.
The principal payment dialog previews the remaining principal, number and
amount of future installments, and final due date using the agreement's
recalculation rules.
The summary separates selected obligations, applicable charges, advances, total
payment, the net amount due, and remaining debt. Receipt previews and draft edits leave
financial records untouched. Confirmation validates and records the complete
operation in one transaction. Cancellation requires a reason and preserves
the reason, actor and timestamp in the cancelled receipt.

`Debt Refinancing` (`REF-.YY.-.#####`) scopes strictly to one `Service Contract` (at most one
`Active` agreement) with explicit obligation selection. Agreements requiring a down payment
enter `Pending Down Payment` and reserve selected obligations (`is_reserved = 1`) for the
configured institutional calendar-day validity window without duplicating debt in the ledger;
expiration is enforced both synchronously under locks and by scheduled task. Three interest
modalities are supported (`No Interest`, `Flat Interest`, `Reducing Balance`) with independent
progressive installment generation, early installment anticipation, extraordinary principal
payments (term or installment reduction), early settlement with proportional daily interest
accrual over actual month lengths, and atomic restructuring (`Restructured` on the prior
agreement, preserving paid installments, with configurable capitalization, separate
non-capitalized interest, and a stale-proposal guard). `Debt Refinancing` excludes
`Reconnection Fee` obligations.

Do not reintroduce Refinancing Credit ledger entries. Debt Refinancing is
recorded by `qota.patches.v16_10_0_record_refinanced_debts`.

Delinquent Subscribers evaluates monthly arrears and refinancing arrears
policies per `Contract Service` from `Service Type Policy Revision` (with legacy fallback
only for unmigrated contracts without `Contract Service` rows), using outstanding
ledger balances for thresholds and capture. Available contract advances are shown separately from outstanding debt.
Collections and Service Management reports read reservation validity without expiring proposals.
Customer Statement requires an explicit `Service Contract` selection (rejecting
direct server execution without a contract and holding the Desk report view in a
clean pending-selection state without residual data when opened or cleared),
shows the valid pending down payment as an informational amount, and separates
accrued interest from the rest of scheduled interest.

In Spanish UI translations (`qota/locale/es.po`), `Premises` renders as `Inmueble`
and `Period` renders as `Período`.

## Treasury

`Treasury` is optional and starts disabled (`Treasury Settings.enable_treasury = 0`)
on clean installations and updated sites. While disabled, `Service Management`,
`Billing`, and `Collections` operate without requiring collection points, cash
sessions, or treasury accounts, while Treasury configuration and historical
records remain readable according to native role and `User Permission` rules. `Treasury`
reuses the single institutional currency (`qota/common/money.py`, validating
coherence between System Defaults and `Billing Settings.default_currency`) and
snapshots `currency` and `currency_precision` onto every cycle and financial
record. Native currency changes and cycle activation share a native row-lock
transition coordinator on the `Treasury Enablement Cycle` `DocType` record
without writing auxiliary rows to `tabSeries`. Receipt confirmation,
cancellation and payment verification take a shared transition lock before
their financial decision and read the current enablement setting. Activation
and deactivation take the exclusive transition lock before their catalog and
cycle locks. Cash session opening and closure maintain the point of the open
session on the locked Collection User. Receipt submission resolves the point
from that row and validates the authoritative session under its point and
session locks. Later precision changes apply to new cycles. A cycle already in
progress keeps its frozen currency and precision for counts and reprints.
DocType controllers under `qota/treasury/` have zero imports into
`Service Management`, `Billing`, or `Collections`.

Each continuous activation period is tracked as an immutable-history
`Treasury Enablement Cycle` (`TCYC-.####`, `Active` → `Closed`). Enabling
`Treasury` (`0 → 1`) requires at least one operational unit ready (an enabled
`Treasury Account` accessible to an enabled user or an enabled `Collection Point` with
an enabled authorized `Collection User`, plus active `Currency Denomination`
records when `cash_count_mode == "By Denomination"`) and opens a new `Active`
cycle. Administrative deactivation (`1 → 0`) is permitted even when containers
hold positive balances provided zero `Cash Session` records are `Open`, zero
`Treasury Reconciliation Item` records have pending balances, zero
`Payment Verification` records are `Pending`, zero `Treasury Transfer` records
are `Pending Receipt`, zero `Fund Advance` records have a positive pending
balance, and zero active ledger reserves exist. Deactivation closes the current
cycle and preserves historical records and closing balances. Reactivating `Treasury` (`0 → 1`)
opens a new cycle without carrying prior cycle balances forward, without
requiring prior account reconciliation, and without generating fictitious
movements, shortages, surpluses, incomes, or expenses for inter-cycle balance
differences; every container used in the new cycle requires its own confirmed
`Treasury Opening Balance` for that cycle before ordinary operations are allowed.

`Collection User` (`CUSR-.####`) enrolls native Frappe `User` accounts as cash
operators without duplicating user profile fields or depending on HR modules.
`Collection Point` (`CPNT-.####`) models physical cash custody directly without
creating a mirror `Treasury Account`; `point_name` and `location` are immutable
from the first persisted save in both Desk and server, preserving historical
identity while supporting `Open Access` and `Restricted Access` (via
`Collection Point Assignment` to `Collection User`, enforcing at most one
`Restricted Access` point per operator under `FOR UPDATE` locks and blocking
disablement or access removal while a `Cash Session` is `Open`). `Treasury Account`
(`TACC-.####`) supports `Main Cash` and `Bank` accounts only. `account_type` is
immutable from the first persisted save, including before any financial
movement. `Main Cash` holds cash directly under Treasury custody. `Bank` holds
funds in an institutional bank account. Each collection point holds its own
cash independently of Treasury accounts. Correcting a classification requires
creating a separate account. Authorization across Treasury and Collections uses
native Frappe `DocPerm` (including `if_owner`), `permlevel`, `User Permission`
(enforced via explicit `treasury_account` and `collection_point` `Link` fields
and server `has_permission` checks), and `Workflow`, without parallel
capability tables or hardcoded role checks. `Auditor` holds read-only
visibility with zero mutation privileges.

`Currency Denomination` (`CDEN-.####`, `Bill` | `Coin`) defines configurable
denominations validated as exact positive multiples of the institutional
currency quantum without hardcoded local values, becoming immutable once
referenced in `Cash Count Denomination`. `Treasury Opening Balance`
(`TOB-.YY.-.####`, Submittable, non-cancellable) initializes `>= 0.00` funds
uniquely per `(target_type, target_name, enablement_cycle)` in `Total Amount`
or `By Denomination` mode (`Bank` always `Total Amount`) and never constitutes
income or expense. Authorized users may prepare drafts with Treasury disabled.
The server assigns the cycle and preserves it once saved. A draft prepared
without a cycle may be confirmed in the active cycle after the server
rechecks its container and actor. A draft linked to a closed cycle cannot
be confirmed. Opening balances count denominations in Decimal at the
applicable precision and verify any explicit total against the count.

`Treasury Ledger Entry` (`TLE-.YY.-.######`, `in_create = 1`, append-only
immutable) is the sole source of truth for container balances per enablement
cycle. Each container references its latest immutable movement for current
reads under the container lock. The reader verifies the head's container
identity and accumulated components before using it for the requested
cycle. Cash differences allow one movement and one
matched reconciliation item per session stage. The writer verifies
idempotency keys against the economic effect and computes exact `Decimal`
separation between
physical balance ($P \ge 0$), nominal encumbered reserves ($E \ge 0$),
physically backed effective reserve ($R^{\text{eff}} = \min(P, E)$), impaired
reserve ($D^{\text{reserve}} = \max(0, E - P)$), and available balance
($A = \max(0, P - E) \in [0, P]$). `Treasury Reconciliation Item`
(`TRI-.YY.-.#####`, `in_create = 1`) records each `Cash Shortage` and
`Cash Surplus` individually without automatic netting, compensation, or
cross-session duplication; cash surpluses remain encumbered outside available
funds, and subsequent shortages that erode cash associated with prior pending
surpluses reflect true physical cash $P$ and reserve impairment $D^{\text{reserve}}$
while keeping $A \in [0, P]$ and preserving original pool items intact.

`Cash Session` (`CSES-.YY.-.#####`, Submittable, non-cancellable, `Open` →
`Closed`, generated exclusively through authorized opening and closing
procedures rather than manual form creation) enforces at most one `Open`
session per `Collection Point`, at most one `Open` session per `Collection User`,
and institutional daily validity (`America/Tegucigalpa`: an `Open` session from
a previous institutional calendar day blocks new payments until closed with a
real count, differences, and justification and followed by a new opening, with
zero automatic midnight closures and allowing legitimate close-and-reopen on
the same day). Ordinary opening and closing use the dedicated actions in the
`Payment Receipt` list view. Supervisory closure when the
original custodian is unavailable is recorded through the independent
Submittable DocType `Cash Session Exceptional Closure` (`CSEC-.YY.-.#####`,
non-cancellable, governed by native `DocPerm`), which invokes the shared
session-closing business logic, preserves the original `collection_user`,
records `closed_by_user`, mandatory reason, count, differences, and financial
references, and frees the `Collection Point` for subsequent opening. Both
stages freeze immutable JSON snapshots rendered by the standard
`Cash Session Opening` and `Cash Session Closing` Jinja print formats.
Concurrent operations serialize deterministically under canonical header-level
`FOR UPDATE` / `LOCK IN SHARE MODE` ordering (`L1`..`L15`).

`Treasury Beneficiary` (`TBEN-.####`, `Individual` | `Legal Entity`) provides
the unified lightweight payee/beneficiary registry. `Income Category` and
`Income Receipt` (`IRC-.YY.-.#####`, Submittable) record non-Collections
institutional income directly into an authorized `Treasury Account`. `Expense
Category` and `Expense Receipt` (`ERC-.YY.-.#####`, Submittable, `Draft` →
`Submitted`) record institutional expenses and support native Frappe `Workflow`.
Direct expenses require an authorized `Treasury Account` (`Main Cash` or
`Bank`) and post their funds on submission. An expense funded by an advance
identifies the disbursed advance and its beneficiary. It serves as evidence
for one `Fund Settlement` and produces zero additional cash or bank movement.
Receipts use the currency and precision of the active cycle. Supporting files
for institutional receipts and non-cash payments must be registered private
files readable by the acting user. `Expense Voucher` (`EGR-.YY.-.#####`)
retains its historical records and print format for read-only use. Historical
Expense Receipts are read-only and carry the original voucher reference,
historical timestamp, text payee and payment method. Their print format
uses the preserved historical values. These receipts are available when
Treasury is disabled and have no Treasury Ledger Entry.

`Treasury Transfer` submits an internal request as `Pending Receipt` between
different authorized points or accounts in the active cycle. Its ledger
reservation reduces availability at the origin while custody stays there.
An authorized destination operator other than the issuer confirms receipt of
the full amount. Acceptance releases the reservation and posts the origin
outflow and destination inflow together. Rejecting at the destination or
cancelling at the origin requires a reason. Cancellation also confirms
continued origin custody. Either action releases the reserve with zero physical or bank
movement. A point participates through its recorded cash session. Ordinary
and exceptional session closure reject a pending transfer involving that
session in either direction. Ledger reserves and physical or bank balances
remain separate. New closing snapshots and vouchers show transfer receipts and
dispatches, advance disbursements and reversals, and settlement returns and
reversals. The breakdown uses the session's frozen precision and existing
ledger movements. Older closing snapshots render with the amounts they contain.

`Fund Advance` (`FADV-.YY.-.#####`) records actual funds disbursed to a
`Treasury Beneficiary` from a `Collection Point` or `Main Cash` account.
Each origin owns `allow_fund_advances`, `allow_multiple_pending_fund_advances`
and `fund_advance_limit`. New origins default to disabled with a zero limit.
An enabled origin requires a positive limit at the cycle's currency precision.
Capacity is the positive remainder of the configured limit after all effective
outstanding amounts from that origin, including complements. Zero authorizes
zero. Reducing the limit can leave an origin over its limit while its existing
advances remain valid. The origin also needs an opening balance and sufficient
available cash. A collection point requires the operator's current-day open
session. The capacity persists across sessions. The advance stores the issuer,
date, purpose and due date. Treasury Settings retain the settlement deadline
and the institution-wide limit on the number of ordinary advances per
`Treasury Beneficiary` (`allow_multiple_fund_advances`). Each origin may
independently limit itself to one outstanding ordinary advance. Drafts carry
no disbursement. The outstanding amount determines `Pending Settlement`,
`Partially Settled` or `Settled`.

`Fund Settlement` (`FSET-.YY.-.#####`) checks an explicit partial or full amount
against the locked outstanding balance and uniquely claims each submitted
expense receipt. Spend above the amount to settle requires the unique
complementary advance created by the settlement for the exact difference and
the same beneficiary. The complementary advance chooses its own authorized
cash origin, requires that origin's authorization, capacity and available cash
and records its own disbursement. Both ordinary-advance count policies exempt
this exact complement. Its disbursement precedes settlement of both amounts.
Spend below the amount to settle requires explicit confirmation of the exact
money received at an authorized cash destination, which can differ from the
original origin. Effective settlements restore capacity at the disbursement
origin while the physical return credits the receiving cash origin. Disabling
advances at an origin preserves settlement and return operations. Historical
bank disbursements and returns retain their references and audit history.
The receiving operator, time and
unique destination reference accompany the return movement. Returns can
repay the entire portion and post as `Fund Settlement Return`. Submission,
receipt claims and derived balances are atomic. An authorized cancellation
reopens the affected amounts, releases the expense claims and reverses any
return if the receiving container can fund the reversal. The original advance
retains its disbursement history. Financial operations check native document
permissions and access to the container used in the operation.

`Treasury Reconciliation Item` keeps each pending difference separately and
derives `Open`, `Partially Resolved` or `Resolved` from its remaining balance.
`Treasury Reconciliation Operation` allocates and can reverse authorized
resolutions. `Recovery` credits funds actually recovered on a cash shortage.
`Surplus Recognition` releases the surplus reserve. `Compensation` applies
equal amounts to shortages and surpluses, releasing the allocated surplus
reserve. `Write-off` settles a loss with zero new outflow. `Reinstatement`
requires evidence of an actual return of funds backing a historical rejected
transfer with an unreversed debit. Rejected transfer requests record only the
release of their reservation. Allocations and ledger effects post atomically.

`Treasury Account Reconciliation` records the comparison between the ledger
balance as of the posting date and the observed balance from a bank statement
or physical count. It keeps the difference and supporting references and
leaves ledger balances intact. `Treasury Period Lock` activates an inclusive
date range with an actor and reason. Active ranges cannot overlap. The
financial posting and period administration share a transactional lock.
Authorized release records its own actor, date and reason. The effective
posting date governs new reconciliation operations on historical items.

The Treasury Monitor groups the active cycle into funds availability, pending
operations, fund advances and reconciliation. It totals authorized available
balances across collection points, cash offices and bank accounts. It shows
custody and reserves separately, links pending operations to Desk, and
displays outstanding and overdue advances, utilization and remaining capacity
per readable cash origin. A disabled origin with visible outstanding advances
remains in the table. Shortages, surpluses and reserve impairment remain
independent indicators. The satisfactory reconciliation indicator requires
complete evidence of cleared differences and sufficient reserves. The eight Treasury reports
use native document permissions and the viewer's account or point access
before presenting movements, balances or totals. `Cash Session Summary` and
`Collection Point Statement` require report permission on `Collection Point`
and respect `Cash Session` read permissions, including the default
`if_owner` rule for `Collections User`. An authorized operator without ledger
read access sees custody totals for visible sessions at the selected point.
Ledger-level statement rows require ledger read access and access to the
point. Treasury reports use the selected cycle's frozen currency precision.
When a counterparty is restricted, the transfer projection retains the
authorized amount and status and suppresses references that disclose the
other endpoint.

## Service Management

`Service Contract` represents the subscriber–premises legal relationship (`SC-.YY.###`)
and carries the contractual `Service Category`. Submission assigns the category members
as independent `Contract Service` documents in the same transaction. Services
activate individually when their conditions and recurring rates allow it. Metered
services awaiting installation and services awaiting paid connection remain
`Pending Activation`.
Submitting locks `Premises` with `SELECT ... FOR UPDATE` and blocks any other
submitted contract whose `status` is not `Closed` or `Cancelled` (regardless of
whether linked services are active or suspended). The controller rejects direct
changes to the parties, start date, category, status and end date during Frappe's
update-after-submit lifecycle, including ordinary REST saves. The
`Service Contract` controller closes contracts through `close_contract`.
It uses `qota/service_management/contract_closure.py` to verify all six closure
conditions at `0.01` currency precision under
row locks (integrating Collections obligations, active/pending refinancing agreements,
and both available balance types, while unresolved or indeterminate accrued periods block closure).

`Service Type` (`ST-.####`) defines configurable operational, billing, and automatic
late-payment surcharge policies without hardcoded potable-water assumptions, backed by
immutable effective-dated `Service Type Policy Revision` snapshots (`STPR-.YY.-.#####`)
rather than Frappe's `Version` DocType (retained only for UI change auditability via `track_changes = 1`).
Its native Desk tabs are General, Billing, Suspension & Reconnection, Service
Charges and Policy History. Suspension and reconnection weekdays use separate
Table MultiSelect fields backed by `Service Policy Weekday` and the fixed Monday–Sunday
`Weekday` catalog. An empty selection permits every day. Each dated revision owns
its own child rows. `Service Category` belongs to `Service Management` and groups
unique `Service Type` members with their initial billing bases. Composition edits
affect future assignments. Existing assignments retain their documented context
and may be added or terminated through individual and category List View
operations. `Contract Service` (`CS-.YY.-.#####`) retains independent identity
and controlled transitions (`Pending Activation`, `Active`, `Suspended`,
`Terminated`) with dated `Contract Service History` intervals. The history
contains the category, billing basis and additional-service rate requirement
applicable in each interval. Billing and the continuity resolver block periods
that intersect unaccredited intervals. When ambiguity has no explicit interval,
the service remains blocked for billing. Contract closure checks the complete
history. The contract controller controls category changes
and logs the previous and new categories and the effective date. It preserves
the identities of common and retained services. A retained service outside the
new category requires an individual rate. Explicit termination uses the ordinary
service termination operation, and changes affecting confirmed monthly bills
are blocked by the ordinary contract-assignment operations. The individual
actions for pending setup, activation and modality changes remain
`update_pending_service`, `activate_service` and `change_service_plan`.
Suspension and reconnection are internal transitions reserved for operational orders.
Direct activation when `requires_connection_charge = 1` requires a submitted and
confirmed `Paid` `Connection Bill` for that `Contract Service`.
The `Service Contract` controller (`terminate_service`) coordinates termination in a
single transaction under canonical `Service Contract -> Contract Service` `FOR UPDATE`
locks, validating contract-service correspondence, write permissions, active contract
state, resolved operational orders, final meter reading (`Termination Final` via `Meter Reading`),
and settlement verification when suspended; `Service Status Cycle` closes its own open
executed orders (`Closed by Termination`), and `Contract Service` records its own
`Terminated` status and history (`prepare_service_termination` / `complete_service_termination`).
A policy lookup with no revision covering the requested date raises an explicit error.
Cutting or terminating a service does not suspend or close
the parent `Service Contract`.

`Premises` enforces uniqueness and post-creation immutability across normalized
`(sector, block, house_number)`, supporting clean alphanumeric identifiers (such as
`573-2`). `Subscriber` checks every new assignment of a normalized
`(id_type, id_number)` against all previously assigned identities, regardless of
subscriber status. One canonicalization removes whitespace and hyphens and
uppercases the value. A nullable, server-managed unique `identification_key` on
`Subscriber` arbitrates concurrent assignments within the database transaction.
Preexisting identities keep their original values and null keys until corrected.
Unchanged identities, including historical duplicates, permit unrelated edits.
Institutional document types (`National ID`, `Tax ID`, etc.) coexist with local
format and person-type rules for `DNI` and `RTN`.

`Service Status Cycle` (`SSC-.YY.-.#####`) is the sole operational lifecycle for
service suspension and reconnection, bound 1:1 to a `Service Contract` + a single
`Contract Service` (with the `Create by Contract` list action creating independent
cycles per selected service). Suspension reasons are `Arrears`, `Subscriber Request`,
and `Infraction` (from an unpaid `Fine` `Service Charge` whose type allows infraction
suspension). Service operation policies (`is_suspendable`, independent monthly vs refinancing
arrears thresholds, grace/notice days, suspension & reconnection weekdays, technical cut/
reconnection flags) are stored historically on `Service Type` and `Service Type Policy
Revision`. Any valid settlement reduction (`>= 1` currency quantum) on a captured
`Debt Ledger Entry` automatically cancels `Suspension Scheduled` cycles referencing it
(evaluated via `doc_events` within the same transaction) and is never reactivated by a
later receipt cancellation; `execute_suspension` revalidates under pessimistic locks.
Active `Pending Down Payment` refinancing reservations exclude or block reserved obligations
without cancelling scheduled suspensions or resetting grace periods; formalization settles
captured obligations and cancels scheduled suspensions. The cycle snapshots currency, precision, obligation class, original
and outstanding amounts and the effective policy revision. Execution must be on or after
the scheduled date and cannot be future-dated. Reconnection requires all captured obligations of the cycle to
have zero outstanding balance and generates a `Reconnection Fee` charge only after
execution (`reconnection_charge_on_*`, `Service Charge Rate`), which must be paid in full
(not refinanced) through Payment Receipt settlement (including available credit) or historical authorized applications before
scheduling or executing reconnection (same-day allowed).

`Service Suspension`, `Service Reconnection`, and `Service Fine` are operationally
retired (kept read-only solely for historical records and migration); `Service Suspensions`
report uses `Service Status Cycle` as its reference DocType and follows its native record permissions.
The installation and migration setup reloads the standard report and the four
service print formats when Frappe retains their legacy references.

## Institutional Settings and telephone capture

`Institutional Settings` (`Configuración institucional` in Spanish) is the
administrative Single of Service Management,
restricted to System Manager with native `Version` change tracking. Its four
child tables manage weekly hours (`weekly_hours`), date exceptions
(`calendar_exceptions`), exceptional intervals (`exception_hours`), and
effective office locations (`office_locations`). No default schedule or
location is preloaded on install. A configured weekly schedule declares all
seven days; intervals are `[start, end)` without crossing midnight.

Below the weekly schedule table, the HTML calendar exceptions section manages
the hidden `calendar_exceptions` and `exception_hours` tables through three
native dialogs: Holiday (date only, `Closed`), Exceptional Hours (date, one
replacement interval, and mandatory `internal_reason`, `Open`), and
Extraordinary Closure (date and mandatory `internal_reason`, `Closed`).
`public_reason` stays empty and any public exception reason is rejected.
Dialogs mark the document dirty and refresh the section; only saving the
Single persists changes. `qota.service_management.institutional` validates the native settings using
`America/Tegucigalpa`; external publishable projections live in the bridge.

`qota/phones.py` provides the ISO region catalog (`phonenumbers` / `pycountry`
with `Babel` localized names), ASCII national number validation, per-region
validity, E.164 formatting, and round-trip verification. It accepts fixed and
mobile numbers and preserves significant leading zeros.

`Subscriber` uses `primary_phone` as its single editable national number and
stores `primary_phone_region` (length 2) and `primary_phone_e164` (`Data`,
length 16, `read_only`). There is no second national field in its metadata.
The original number is never rewritten on validation, form load, or region
assignment; only explicit editing changes it. `before_validate` validates any
present telephone on every ordinary save, including unchanged historical
records. Without a region or with an invalid number, save is rejected until
corrected or explicitly cleared; an empty telephone remains optional. E.164 is
always recalculated server-side. Quick Entry is disabled on `Subscriber` so
every creation uses the full form and backend validation.

`default_phone_region` on `Institutional Settings` starts empty and only
preloads the region on new captures via `qota/public/js/phone_capture.js`. The
controlled historical region assignment in
`qota/service_management/phone_region_assignment.py` requires System Manager, read and
write permissions on `Institutional Settings` and `Subscriber`, a saved
default region, a 10-minute preview token, and explicit confirmation. It
assigns only missing regions without invoking `Subscriber.save` or altering
phone numbers, preserves invalid historical numbers for later correction, and
records counts, actor, date, and region in `Version`.

`qota/roles.py` centralizes the nine default Qota domain roles without the `QOTA` prefix
(`Governance Manager`, `Governance User`, `Billing Manager`, `Billing User`,
`Collections Manager`, `Collections User`, `Treasury Manager`, `Treasury User`,
`Auditor`) and is invoked idempotently by `qota/setup.py` (`before_install` and
`after_install`, without overwriting existing role configurations). `qota/setup.py`
also idempotently ensures the fixed seven weekdays, the unique native `Connection` and
`Reconnection` `Service Charge Type` records, the `Service Status Cycle` and
`Service Incident Report` links inside Operations on the `Service Management` sidebar,
the Institutional Settings link in Settings, the `Service Management` and `Treasury`
dock items, and removal of the superseded `Expenditures` sidebar when no dock
references it. Setup repairs the standard expense print format if it still
belongs to `Expenditures`. The legacy Module Def and user module preferences
remain during this transition.
A later run leaves already correct roles and sidebars unchanged. Install and
migrate do not export site layouts to source.

## Document persistence

The owner expressly approved this policy for all Qota modules on December 1,
2026. Persist business documents through the native Frappe document lifecycle
by default. Use `frappe.get_doc()` or `frappe.new_doc()` to obtain the
document, assign attributes, use `doc.update()` or append children with
`doc.append()`, and finish with the appropriate `insert()`, `save()`,
`submit()`, `cancel()`, `delete()` or `frappe.delete_doc()`. In-memory
changes, including `doc.update()`, require a lifecycle operation to persist.
Use the lifecycle to enforce permissions, validations, controller events,
links and document state transitions.

Treat writes through `doc.db_set()`, `doc.db_update()`, `doc.db_insert()`,
other write-capable `doc.db_*` methods, `frappe.db.set_value()`,
`frappe.db.delete()`, `frappe.db.bulk_insert()`, bulk updates, direct SQL,
Query Builder and equivalent mechanisms as exceptions. Permission, validation
and link bypass flags such as `ignore_permissions`, `ignore_validate` and
`ignore_links` also require a concrete justification. Native persistence
primitives invoked by the framework inside its lifecycle remain part of that
lifecycle.

Use an exception only when the ordinary lifecycle cannot preserve the
operation's guarantees. Document the specific need, such as lock order,
atomic updates to internal fields, derived state, financial pointers,
recursion prevention, persistence within an already validated transition,
authorized migrations or specialized framework behavior. Preserve the
applicable authorization, business validation, referential integrity,
concurrency, monetary precision, atomicity, idempotency, document consistency,
auditability and rollback. Convenience, performance alone and precedent are
insufficient grounds for an exception.

Use efficient reads appropriate to the permission and transaction context.
This includes `frappe.db.get_value()`, `frappe.db.get_all()`,
`frappe.db.exists()`, aggregates, Query Builder, read-only SQL and locking
reads with `FOR UPDATE` or `LOCK IN SHARE MODE`.

## Data fixes and historical migrations

A correction that changes billing or contract data is a Frappe patch in
`qota/patches/` and `qota/patches.txt`. Do not apply that correction by a
one-off SQL update. Do not run `bench migrate` unless the task is the
migration.

`qota/patches.txt` retains seven published business migrations:
- `v16_10_0_collapse_suspension_reason` in `[pre_model_sync]`
- `v16_7_0_fix_monthly_bill_status_from_debt_ledger` in `[post_model_sync]`
- `v16_9_0_backfill_reconnection_service_contract` in `[post_model_sync]`
- `v16_9_0_backfill_connection_bill_status` in `[post_model_sync]`
- `v16_9_0_backfill_service_reconnection_status` in `[post_model_sync]`
- `v16_10_0_release_monthly_advances_applied_to_other_charges` in `[post_model_sync]`
- `v16_10_0_record_refinanced_debts` in `[post_model_sync]`

Each of those seven patches checks its original unversioned identity first through
`qota.migration_identity.historical_completion`. A clean historical completion
recorded by Frappe skips re-executing the body; a skipped failure without a
later clean retry, an inconsistent traceback, duplicate completions, or an
incomplete log stops migration with `PatchError`. `never_skip_patches` in
`qota/hooks.py` prevents financial migrations from being skipped with
`--skip-failing`.

Prepare new historical migrations as candidates with provisional names until
the next release version is authorized. Keep candidates, migration-only helpers
and their trial registry outside the index and functional checkpoints. Local
functional checkpoints can include product support for existing historical
records. Temporary registration is limited to disposable rehearsals. Technical
acceptance of a migration leaves release authorization pending. Permanent
registration in `qota/patches.txt` and inclusion in Git require express release
authorization and a repeat rehearsal using the final identities on an original
unmigrated copy. Preserve published patch identities and their Patch Log history.

Public migrations and product code must obey these permanent rules:
- **Institutional independence and privacy:** Product modules, patches,
  migration helpers, fixtures, defaults, and distributed tests must never
  embed data from real installations, including production document
  identifiers, precomputed record hashes, institution-specific tariff amounts,
  local category names, fiscal-year cutoffs, expected document counts, or
  site-specific financial totals.
- **Generic structural transformations and administrative separation:**
  Migrations derive all transformations from existing documents, historical
  schema metadata, configured currency precision, and universal product rules,
  preserving legitimate obligations and historical meaning across arbitrary
  compatible installations. Discretionary administrative decisions of a
  specific installation (such as selective historical cancellations, period
  exclusions, or manual reclassifications that cannot be deduced objectively
  from source records) remain separate from distributed patches.
- **Versioned nomenclature and simplicity:** Release-specific patches and
  migration-only helper modules use descriptive English versioned names
  (`v<major>_<minor>_<patch>_<description>.py`, or `v16_x_x_<description>.py`
  while provisional). Helper modules are introduced only when justified by
  genuine reuse or complexity, are never listed in `qota/patches.txt` unless
  they are standalone patches, and leave no permanent auxiliary state keys
  after migration completes. Do not introduce generic institutional manifest
  or plugin subsystems, wrappers, or parallel patch trackers.
- **Persistence and transactional integrity:** Follow `Document persistence`
  above—use the native Frappe document lifecycle by default and restrict direct
  database writes (`db_insert`, `db_update`, `frappe.db.set_value`, SQL
  writes) to documented exceptions where operational controller side effects
  (such as duplicating ledger obligations or creating retroactive Treasury
  movements) must be avoided while enforcing equivalent business validations
  within Frappe's per-patch transaction.
- **No planning or agent identifiers:** Never place internal phase labels,
  private decision codes, audit tags, AI model names, or agent identifiers in
  filenames, symbols, persistent database keys, generated document IDs,
  comments, docstrings, or error messages.
- **General verifiers and multi-environment validation:** Public migration
  verifiers check universal relational, state, and monetary invariants derived
  from the migrated database rather than fixed population counts or balances.
  Candidate migrations must be validated against clean installations,
  independent multi-category historical populations, accidental identifier
  collisions, distinct currency precisions, supported historical upgrade paths,
  and repeated native execution.

## Docker deployment

The root Dockerfile follows the official Frappe v16 multistage pattern,
installing official Frappe v16 and Qota from their repositories without
declaring any `VOLUME` instructions. Persistence for `sites` and `logs` is
configured by the operator in Docker Compose with deployment-chosen volume
names. Compiled assets are built during image creation and moved from
`sites/assets` to `/home/frappe/frappe-bench/assets` inside the image. Derived
images inherit `ENTRYPOINT` and `CMD` unless they override them and are
responsible for their own app integration and assets.

At container startup, `/usr/local/bin/main-entrypoint.sh` inspects
`sites/assets` for type, mountpoints, and legacy asset safety, refuses
destructive changes when an independent mount or any unrecognized entry in a
non-empty directory is present, and creates
`sites/assets -> /home/frappe/frappe-bench/assets` before running the service
command. `ASSETS_PATH` has been removed: the frontend serves `/assets/` directly
from `/home/frappe/frappe-bench/assets/` via Nginx `alias`. `configure.sh`
updates the shared Bench configuration, verifies that `sites/assets` links to
`/home/frappe/frappe-bench/assets`, validates `assets.json`, `assets-rtl.json`,
and their referenced files without copying manifests to the volume, and
invalidates Frappe's shared `assets_json` Redis key. `create-site.sh` creates a
new site with the apps in `INSTALL_APPS`, which defaults to `qota`. Existing
sites skip provisioning. Database upgrades for existing sites remain controlled
and manual (`bench --site <site> migrate`), never automatic on container
startup. The Docker section in README.md documents the Compose commands,
upgrade behavior, and derived image pattern.

## Internationalization and Translations

Qota uses GNU gettext exclusively (`qota/locale/main.pot` as source template and
`qota/locale/es.po` as the Spanish translation catalog). The former English and
Spanish translation CSVs are retired.

- Code, DocTypes, Select field values, fields, comments, and identifiers remain
  in English.
- `qota/locale/main.pot` is generated strictly via `bench generate-pot-file --app qota`
  and must never be edited manually; fix unextracted active UI strings in Qota
  source files (`_()`, `__()` or `N_()`).
- Mandatory Spanish terminology in `qota/locale/es.po`: `Service Management` →
  `Gestión de servicios`, `Billing` → `Facturación`, `Collections` / `Collection` →
  `Cobranza`, `Treasury` → `Tesorería`, `Expenditures` → `Egresos`, `Services` → `Servicios`, `Operations` →
  `Operaciones`, `Benefits` → `Beneficios`, `Premises` → `Inmueble`
  (`0` occurrences of `Predio`/`Predios`), `Period` → `Período`, `Billing Period`
  → `Período de facturación`, `Subscriber` → `Abonado`, `Service Contract` →
  `Contrato de servicio`, `Contract Service` → `Servicio contratado`, `Monthly Bill`
  → `Factura mensual`, `Monthly Fee` → `Mensualidad de servicios`,
  `Debt Ledger Entry` → `Registro de deuda`, `Advance Ledger Entry` →
  `Registro de anticipo`, `Advance Operation` → `Operación de anticipos`,
  `Advances and Surpluses` → `Anticipos y excedentes`, `Payment Items` →
  `Conceptos de pago`, `Debt Refinancing` → `Refinanciamiento de deuda`,
  `Down Payment` → `Prima`, `Capital Payment` → `Abono a capital`, `Aging Report`
  → `Antigüedad de saldos`, `Service Status Cycle` →
  `Ciclo de suspensión y reconexión`, `Collections Settings` →
  `Configuración de cobro`, `Late Payment Charges` → `Recargos por pago tardío`,
  `Treasury Settings` → `Configuración de tesorería`,
  `Treasury Enablement Cycle` → `Ciclo de habilitación de tesorería`,
  `Currency Denomination` → `Denominación monetaria`,
  `Collection User` → `Usuario de cobro`, `Collection Point` → `Punto de cobro`,
  `Collection Point Assignment` → `Asignación de punto de cobro`,
  `Treasury Account` → `Cuenta de tesorería`,
  `Treasury Opening Balance` → `Saldo inicial de tesorería`,
  `Cash Session` → `Sesión de caja`,
  `Cash Session Exceptional Closure` → `Cierre excepcional de sesión de caja`,
  `Cash Count Denomination` → `Desglose de denominaciones de arqueo`,
  `Treasury Ledger Entry` → `Registro de movimiento de tesorería`,
  `Treasury Reconciliation Item` → `Partida pendiente de conciliación`,
  `Payment Verification` → `Verificación de pago`,
  `Payment Receipt Payment` → `Medio de pago del recibo`,
  `Treasury Beneficiary` → `Beneficiario de tesorería`,
  `Income Category` → `Categoría de ingreso`,
  `Income Receipt` → `Recibo de ingreso`,
  `Expense Receipt` → `Recibo de egreso`, `Treasury Transfer` →
  `Transferencia de tesorería`, `Fund Advance` → `Anticipo de fondos`,
  `Fund Settlement` → `Liquidación de fondos`, `Treasury Reconciliation Operation` →
  `Operación de conciliación de tesorería`, `Treasury Account Reconciliation` →
  `Conciliación de cuenta de tesorería`, `Treasury Period Lock` →
  `Bloqueo de período de tesorería`, `Treasury Monitor` → `Monitor de tesorería`.
- Preserve `msgctxt` contexts and exact format placeholders (`{0}`, `{1}`,
  `%(...)s`, `%s`), resolve and clear every `fuzzy` flag, never rerun
  `bench migrate-csv-to-po`, and compile `.mo` catalogs with
  `bench compile-po-to-mo --app qota --locale es` (written to Bench assets,
  never committed inside the Qota repository).

## Commit messages

Use Conventional Commits in English for both the subject and body of every commit.

Write the subject as `type(scope): description`, using an imperative verb and a scope that identifies the affected component.

Every commit MUST include a descriptive body separated from the subject by a blank line. Subject-only commits are not permitted, regardless of the size or complexity of the change.

The body must describe the actual changes, their purpose, and relevant technical context. Use bullet points when multiple changes are involved. Include compatibility considerations and public issue references when applicable.

When the primary purpose of a commit is to change code, focus the subject and body on the product change. Omit accompanying updates to `AGENTS.md` and other documentation from the commit message. When documentation is the primary purpose, identify the documentation change and explain why it was made.

Before committing, review the staged diff and ensure that both the subject and body accurately represent the changes being committed. Avoid redundant, generic, or misleading descriptions.

Keep internal phase and planning identifiers, checkpoint descriptions, AI model and agent details, private report paths, and confidential information out of commit messages.

## Local development environment

Bench operation for a checkout is documented in `AGENTS.local.md` when that
local file is present. A published clone does not include that file or the
local tooling it describes, and the application does not depend on them.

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

Qota is the Frappe app for a community water board (Junta Administradora de
Agua). It bills the service, keeps the debt ledger, records payments, and
suspends and reconnects service.

The app name is `qota`. The version constant is `__version__` in
`qota/__init__.py`. Frappe owns the framework. This repository contains the
Qota app. Select field values and DocType names stay English. Spanish translations
are managed exclusively via GNU gettext in `qota/locale/main.pot` and
`qota/locale/es.po` (`qota/translations/es.csv` is retired).

Qota owns only the business, administrative, and operational domain of the
water board. Messaging, conversations, channels, notifications, and chatbot
automation belong to an independent platform and are not dependencies or
modules of Qota.

### Frontera de integración empresarial

QOTA no importa Messaging ni la aplicación puente, no registra Processes y no
implementa Schema v1, pruebas administrativas, autorizaciones del ejecutor ni
preparación de plantillas. `required_apps=[]`. Sus hooks de instalación y
migración solo mantienen sus responsabilidades propias.

Los adaptadores y proyecciones creados exclusivamente para Processes residen en
`qota_preset`, incluidos reconciliación de lectura de saldo,
proyección documental de estado y presentación institucional. No se mantienen
aliases, rutas anteriores ni wrappers sin consumidores de producción en QOTA.
Las reglas y operaciones de facturación siguen en los controladores, ledger,
recibos, refinanciaciones y reportes empresariales nativos de esta aplicación.

`qota.governance.institutional` conserva `validate_configuration`, `local_datetime`
y los validadores de semana, excepciones y ubicaciones que utiliza el formulario
Institutional Settings. Las proyecciones públicas de lectura pertenecen al
consumidor; no se inventan horarios, ubicaciones ni información de abonados.

Water Issue Report conserva sus invariantes empresariales: contenido y referencias
inmutables, estado inicial Pending y transición administrativa única a Seen con
actor/fecha del servidor. `report_text` y `_validate_new` se utilizan localmente en
su controlador. Todo alta, incluida `db_insert` cuando el marco omite su validación,
rechaza un reporte que no esté en `Pending`, que traiga `seen_by` o `seen_at`, o que
omita `description`, `location`, `conversation_session`, `conversation_turn`,
`process_execution` o `bot_flow`. El nombre del documento sigue siendo
`process_execution`. System Manager no tiene permiso de creación. Un escritor interno
que activa `ignore_permissions` sigue sujeto a esas reglas de integridad. La
aplicación puente añade mediante el hook nativo extend_doctype_class la comprobación
de su ejecución autorizada y la persistencia idempotente. En el sitio de referencia
esa clase extendida rechaza el alta sin su contexto de proceso; la transición a
`Seen` de un reporte ya guardado ejecuta la validación de QOTA. QOTA puede leer y
reconocer reportes existentes sin ese consumidor. No importa clases del ejecutor ni
concede permisos técnicos de Messaging.

La aplicación puente es propietaria de sus roles y permisos nativos de lectura,
concedidos administrativamente al servicio técnico. El rol `Qota Business Reader`
conserva el alcance de solo lectura preexistente. QOTA no conoce ni provisiona la
identidad técnica, sus capacidades, plantillas, proveedores o transporte.

## Modules

`qota/modules.txt` lists four modules, in this order:

- `Governance` holds subscribers, premises, contracts (`Service Contract`,
  `Service Contract Log`), service catalog (`Service Type`,
  `Service Category`, `Service Type Policy Revision`, `Weekday`,
  `Service Policy Weekday`), contracted services (`Contract Service`,
  `Contract Service History`), service suspension and reconnection lifecycle
  (`Service Status Cycle`, `Service Status Cycle Obligation`, operationally
  replacing `Service Suspension` and `Service Reconnection`), water issue reports,
  and institutional settings.
- `Billing` holds `Billing Settings`,
  `Billing Year`, `Billing Cycle`, `Service Rate`, `Service Charge Type`,
  `Service Charge Rate`, `Meter Reading`, `Discount Rule`, `Benefit Discount`,
  `Monthly Bill`, `Billing Regularization` (with `Billing Regularization Item`),
  `Connection Bill`, and `Service Charge` (operationally replacing
  `Service Fine`).
- `Collections` is registered in `qota/modules.txt` (`qota/collections/`) as
  the fourth domain module and owns `Collections Settings`, `Debt Ledger Entry`,
  `Advance Ledger Entry`, `Advance Operation` (and `Advance Operation Allocation`),
  `Payment Receipt` (and its child tables), `Payment Receipt Adjustment`,
  `Debt Refinancing` (and `Refinancing Settled Debt`, `Refinancing Projected Surcharge`,
  `Amortization Schedule Item`, `Debt Refinancing Revision`), and the Collections
  reports (`Aging Report`, `Daily Collection`, `Customer Statement`,
  `Advance Payments`, `Advances and Surpluses`).
- `Expenditures` holds expense vouchers and categories (scheduled to evolve
  into `Treasury` in a later phase).

A DocType stays in the module that owns its files under
`qota/<module>/doctype/`. Menu changes do not move DocTypes between modules.

## Desk navigation

Frappe 16.50 and later splits navigation into three steps:

1. Desktop shows one icon per app. Qota is registered in
   `add_to_apps_screen` in `qota/hooks.py`. The `name` must be the app name
   `qota`. A display title such as `Qota` does not attach the dock.
2. The dock is the narrow column of sidebar icons. The shipped dock is
   `qota/dock/qota/qota.json`, in this order: Collection, Billing,
   Governance, Expenditures. Opening the app lands on Collection.
3. A module keeps the sidebar titled with its name, because that is the
   sidebar the desk uses for the module. A module may also own extra
   sidebars. Each sidebar has its own desk URL, so a refresh stays on that
   sidebar. DocTypes stay in their modules.

The apps screen hides the dock. The dock appears after the app icon is
opened. `Desktop Settings` → `Desktop Page` = `Apps` is the new home. `Desktop
Icons` is the old grid.

The four operational sidebars use the icons in `qota/public/icons/icons.svg`.
The drawings stay the ones Qota authored. They paint like the Framework soft
module icons: `currentColor` strokes, a 10% body and one 50% accent, through
Frappe's `soft-icon` classes, so a tile's ink carries hover, active and dark
mode. Hover motion and `prefers-reduced-motion` stay. Symbol ids stay. The
app mark remains the teal drop in `logo.svg` and `favicon.svg`.

- `Collection` (Cobro), module Collections, icon `collection-cash-duotone`.
  The glyph is an old cash register: a square body and a small display.
  The drawer slides open on hover. Opens on Payment Receipt. Root links:
  Payment Receipt, Debt Refinancing, Debt Ledger Entry, Payment Receipt Adjustment.
  Advances has Advance Operation and Advance Ledger Entry. Reports has
  Daily Collection, Customer Statement, Aging Report, Advance Payments, and
  Advances and Surpluses. Settings has Collections Settings. File:
  `qota/collections/sidebar/collection/collection.json`.
- `Governance` (Gobernanza), destination sidebar `Subscribers`, module Governance, icon
  `subscribers-card-duotone`. Opens on Subscriber. The root links are Subscriber,
  Premises and Service Contract. Operations has Service Status Cycle and Water
  Issue Report. Services has Service Type and Service Category. Reports has
  Delinquent Subscribers and Service Suspensions. Settings links to
  Institutional Settings. File:
  `qota/governance/sidebar/subscribers/subscribers.json`.
- `Billing` (Facturación), icon `billing-drop-duotone`. Opens on Monthly
  Bill. The root links are Monthly Bill, Billing Regularization, Connection Bill, Meter Reading and
  Service Charge. Rates and Charges has Service Rate, Service Charge Type and
  Service Charge Rate. Discounts has Discount Rule and Benefit Discount. Reports
  has Billing and Collections, Billing Regularizations and Billing Continuity
  Monitor. The monitor opens the Billing workspace at `/desk/billing` and uses
  the common contract-period resolver for missing bills. Settings has Billing
  Year, Billing Cycle and Billing Settings.
- `Expenditures` (Gastos), icon `expenditures-coin-duotone`. Opens on
  Expense Voucher. Items: Expense Voucher, Expense Category.

`qota/governance/sidebar/governance/governance.json` stays titled
Governance and is not on the dock. It keeps one Home link to the Governance
workspace, so the shell is not empty and the desk does not recompute it
from the whole module. Contract Service remains accessible from its links on
Service Contract and other related forms. Its header icon is
`subscribers-card-duotone`. The
house symbol `governance-house-duotone` remains in the sprite and is unused.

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
  lookup independent of current `status`, `Flat Rate` + `Metered` coexistence (`Progressive Tiered`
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

`Collections Settings` (Single with `Payments` and `Refinancing` tabs) governs partial cash payment authorization (`allow_partial_payments`, default `0`),
optional cash change calculation on submit (`enable_change_calculation`, default `0`),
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
`principal_component`, `interest_component`), temporary refinancing reservation state
(`is_reserved`, `reserved_by_refinancing`, `reserved_until`), and payment status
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
refunds money or records voluntary renunciation. The institution explicitly
enables transfers, recipient classes and partial transfers. Historical manual
applications remain available for audit.

`Payment Receipt` enforces chronological order per concept, with the exception
that newer `Monthly Fee` bills covering `Active` services may be paid even when older
`Monthly Fee` bills are captured in an open executed `Service Status Cycle` of another
service on the same contract. It supports configurable partial payments, cash change on eligible submissions when enabled,
and refinancing operations (down payment formalization, early installments, extraordinary
principal payments, and early settlement). It derives `current_debt` and `total_pending`
server-side as informational snapshots and blocks cancellation when downstream financial
or operational dependencies exist. `Payment Receipt Adjustment` (`PRA-.YY.-.#####`) records
verified subscriber cash-delivery differences (`Underpayment` creating a `Payment Difference`
obligation; `Overpayment` crediting `Advance Ledger Entry`) without mutating the original
receipt or shifting cashier shortages onto the subscriber.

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
Collections and Governance reports read reservation validity without expiring proposals.
Customer Statement shows the valid pending down payment as an informational amount
and separates accrued interest from the rest of scheduled interest.

In Spanish UI translations (`qota/locale/es.po`), `Premises` renders as `Inmueble`
and `Period` renders as `Período`.

## Governance

`Service Contract` represents the subscriber–premises legal relationship (`SC-.YY.###`)
and can be created and submitted without initially having any `Contract Service`.
Submitting locks `Premises` with `SELECT ... FOR UPDATE` and blocks any other
submitted contract whose `status` is not `Closed` or `Cancelled` (regardless of
whether linked services are active or suspended). Direct mutations after submit
are rejected; insecure `update_contract_property` has been removed and contract
closure is executed only through `close_contract` (`qota/governance/contract_closure.py`)
after verifying all six `REQ-GOV-08` conditions at `0.01` currency precision under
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
its own child rows. `Service Category` belongs to `Governance`, links to a mandatory
`Service Type` and keeps `allow_discounts` as a hidden read-only policy mirror during
the transition. Billing retains authorized access and uses the same categories in rates. `Contract Service` (`CS-.YY.-.#####`) models each independent service
subscription on a contract with an append-only `Contract Service History` child table
and controlled transitions (`Pending Activation`, `Active`, `Suspended`, `Terminated`)
via `activate_service`, `change_service_plan`, `suspend_service`, `reconnect_service`,
and `terminate_service`. Suspension and reconnection are internal transitions reserved for operational orders.
Direct activation when `requires_connection_charge = 1` requires a submitted and
confirmed `Paid` `Connection Bill` for that `Contract Service`.
Termination requires a manager and resolved operational orders. For a suspended
service the contract/service ledger and refinancing records must establish settlement,
and any executed open `Service Status Cycle` transitions to `Closed by Termination`.
A policy lookup with no revision covering the requested date raises an explicit error.
Cutting or terminating a service does not suspend or close
the parent `Service Contract`.

`Premises` enforces uniqueness and post-creation immutability across normalized
`(sector, block, house_number)`, supporting clean alphanumeric identifiers (such as
`573-2`). `Subscriber` enforces normalized uniqueness of `(id_type, id_number)` and
supports institutional document types (`National ID`, `Tax ID`, etc.) alongside legacy
local rules for `DNI` and `RTN`.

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
report queries `Service Status Cycle`.

## Institutional Settings and telephone capture

`Institutional Settings` (`Configuración institucional` in Spanish) is the
administrative Single of Governance,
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
Single persists changes. `qota.governance.institutional` validates the native settings using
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
`qota/governance/phone_region_assignment.py` requires System Manager, read and
write permissions on `Institutional Settings` and `Subscriber`, a saved
default region, a 10-minute preview token, and explicit confirmation. It
assigns only missing regions without invoking `Subscriber.save` or altering
phone numbers, preserves invalid historical numbers for later correction, and
records counts, actor, date, and region in `Version`.

`qota/setup.py` (`after_install`) idempotently ensures the fixed seven weekdays and
the nine native Qota domain roles without the `QOTA` prefix (`Governance Manager`, `Governance User`,
`Billing Manager`, `Billing User`, `Collections Manager`, `Collections User`,
`Treasury Manager`, `Treasury User`, `Auditor`), the unique native `Connection` and
`Reconnection` `Service Charge Type` records, the `Service Status Cycle` and
`Water Issue Report` links inside Operations on the `Subscribers` sidebar,
the Institutional Settings link in Settings, and the `Governance` dock title.
A later run leaves already correct roles and sidebars unchanged. Install and
migrate do not export site layouts to source.

## Data fixes and historical migrations

A correction that changes billing or contract data is a Frappe patch in
`qota/patches/` and `qota/patches.txt`. Do not apply that correction by a
one-off SQL update. Do not run `bench migrate` unless the task is the
migration.

`qota/patches.txt` lists seven versioned business migrations:
- `v16_10_0_collapse_suspension_reason` in `[pre_model_sync]`
- `v16_7_0_fix_monthly_bill_status_from_debt_ledger` in `[post_model_sync]`
- `v16_9_0_backfill_reconnection_service_contract` in `[post_model_sync]`
- `v16_9_0_backfill_connection_bill_status` in `[post_model_sync]`
- `v16_9_0_backfill_service_reconnection_status` in `[post_model_sync]`
- `v16_10_0_release_monthly_advances_applied_to_other_charges` in `[post_model_sync]`
- `v16_10_0_record_refinanced_debts` in `[post_model_sync]`

Each patch checks its original unversioned identity first through
`qota.migration_identity.historical_completion`. A clean historical completion
recorded by Frappe skips re-executing the body; a skipped failure without a
later clean retry, an inconsistent traceback, duplicate completions, or an
incomplete log stops migration with `PatchError`. `never_skip_patches` in
`qota/hooks.py` prevents financial migrations from being skipped with
`--skip-failing`.

## Docker deployment

The root Dockerfile follows the official Frappe v16 multistage pattern,
installing official Frappe v16 and Qota from their repositories without
declaring any `VOLUME` instructions. Persistence for `sites` and `logs` is
configured by the operator in Docker Compose with deployment-chosen volume
names. Compiled assets are built during image creation and moved from
`sites/assets` to `/home/frappe/frappe-bench/assets` inside the image. Derived
images (such as `qota-private`) inherit `ENTRYPOINT` and `CMD` unless
overridden, and can install Messaging and `qota_preset` across separate or
combined `RUN` instructions before running `bench build` and replacing
`/home/frappe/frappe-bench/assets`, leaving no divergent tree in `sites`.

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
- Mandatory Spanish terminology in `qota/locale/es.po`: `Premises` → `Inmueble`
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
  `Configuración de cobro`, `Late Payment Charges` → `Recargos por pago tardío`.
- Preserve `msgctxt` contexts and exact format placeholders (`{0}`, `{1}`,
  `%(...)s`, `%s`), resolve and clear every `fuzzy` flag, never rerun
  `bench migrate-csv-to-po`, and compile `.mo` catalogs with
  `bench compile-po-to-mo --app qota --locale es` (written to Bench assets,
  never committed inside the Qota repository).

## Local development environment

Bench operation for a checkout is documented in `AGENTS.local.md` when that
local file is present. A published clone does not include that file or the
local tooling it describes, and the application does not depend on them.

# AGENTS.md

## Purpose and authority

This file is the authoritative current architecture and product contract for
Qota. It applies to every human and agent changing this tree. The code,
fixtures, and patches are the evidence. When this file and the code disagree,
trust the code and update this file in the same change.

A checkout may add local workflow in `AGENTS.local.md`. That file cannot
weaken this contract, and a published clone does not require it.

Do not describe unimplemented behavior as current law.

## Product identity

Qota is the Frappe app for a community water board (Junta Administradora de
Agua). It bills the service, keeps the debt ledger, records payments, and
suspends and reconnects service.

The app name is `qota`. The version constant is `__version__` in
`qota/__init__.py`. Frappe owns the framework. This repository contains the
Qota app. Select field values and DocType names stay English. Spanish translations are in
`qota/translations/es.csv` and `qota/locale/es.po`.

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
  `Monthly Bill`, `Connection Bill`, `Service Charge` (operationally replacing
  `Service Fine`), receipts, and refinancing.
- `Collections` is registered in `qota/modules.txt` (`qota/collections/`) as
  the fourth domain module and owns `Debt Ledger Entry` (transferred from `Billing`
  in P03A with explicit settlement decomposition, mandatory origin references, and
  bidirectional source-status sync) and the `Aging Report`. Payment receipts, advances, and debt
  refinancing remain in `Billing` until their scheduled transfer in P05.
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

- `Collection` (Cobro), module Billing, icon `collection-cash-duotone`.
  The glyph is an old cash register: a square body and a small display.
  The drawer slides open on hover. Opens on Payment Receipt. Items: Payment Receipt,
  Debt Refinancing, Debt Ledger Entry, then Reports (Daily Collection, Customer Statement,
  Aging Report, Advance Payments, Advances and Surplus). File:
  `qota/billing/sidebar/collection/collection.json`.
- `Governance` (Gobernanza), destination sidebar `Subscribers`, module Governance, icon
  `subscribers-card-duotone`. Opens on Subscriber. The root links are Subscriber,
  Premises and Service Contract. Operations has Service Status Cycle and Water
  Issue Report. Services has Service Type and Service Category. Reports has
  Delinquent Subscribers and Service Suspensions. Settings has Governance Settings
  linking to Institutional Settings. File:
  `qota/governance/sidebar/subscribers/subscribers.json`.
- `Billing` (Facturación), icon `billing-drop-duotone`. Opens on Monthly
  Bill. The root links are Monthly Bill, Connection Bill, Meter Reading and
  Service Charge. Rates and Charges has Service Rate, Service Charge Type and
  Service Charge Rate. Discounts has Discount Rule and Benefit Discount. Reports
  has Billing and Collections. Settings has Billing Year, Billing Cycle and
  Billing Settings.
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

Charges are `Debt Ledger Entry` documents in `Collections`, carrying explicit
settlement decomposition (`paid_amount`, `advance_applied_amount`,
`refinanced_amount`, `waived_amount`, `adjustment_credit_amount`), mandatory
origin references (`reference_doctype`, `reference_name`), and payment status
derived from the ledger. Each new obligation matches the contract and amount
of a submitted source. A refinancing installment is identified by its due date.
Settlement components are nonnegative and their sum cannot exceed the charge.
Operational orders retain their `Executed` status. The customer
statement debits every ledger amount and credits every submitted Payment Receipt
Item amount, plus one credit per submitted Debt Refinancing equal to its current
total debt. The running balance is debits minus credits. A prepaid position can be
negative while some ledger rows still show an outstanding amount.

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
  | `Block Reached`), strictly ascending ordinary `effective_from` without altering billed periods,
  and controlled `end_individual_rate`. `cistern_fee` and `additional_fees` are retired from
  engine calculation.
- `Discount Rule` (`General` | `Service` × `Percentage` | `Fixed Amount`) follows the 7-step DP-02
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

Payment Receipt derives `current_debt` in backend validation from
`get_pending_balances`: outstanding ledger debt before the receipt is applied.
`total_pending` snapshots the remaining debt after the receipt's projected,
bounded applications, using the same amount rule as ledger processing. Draft
save and Submit refresh both values; frontend values are only a preview.
Advances and unused surplus do not reduce this pending-debt summary. These
informational snapshots are not the reconciled net balance of the customer statement
and are not recomputed on historical submitted receipts.

A Monthly Fee advance covers a monthly charge only when the receipt item
concept is Monthly Fee and the billing period matches. Apply unused advance
to the oldest matching period first. The item `balance` is the unused
advance. The receipt header `unallocated_amount` can be stale.

Service Charge (`SCH-.YY.-.#####`) unifies non-recurring `Fine` and `Surcharge` charges
against a non-terminated `Contract Service`, resolving historical rates from
`Service Charge Type` and `Service Charge Rate` (`Service Category > Service Type > General`,
where `0` is valid and missing rates raise `MissingServiceChargeRate`), respecting the
four independent modification flags in `Billing Settings` (`allow_connection_charge_modification`,
`allow_reconnection_charge_modification`, `allow_fine_modification`,
`allow_surcharge_modification`), and creating a `Debt Ledger Entry` (`Service Fine` or
`Surcharge`) on submit without creating a suspension implicitly. `Connection Bill` is
similarly bound to `Contract Service` and resolved from the native `Connection` rate.

Payment Receipt enforces chronological order per concept, with the P04/P05 exception
that newer `Monthly Fee` bills covering `Active` services may be paid even when older
`Monthly Fee` bills are captured in an open executed `Service Status Cycle` of another
service on the same contract. `Debt Refinancing` excludes `Reconnection Fee` obligations.

Do not reintroduce Refinancing Credit ledger entries. Debt Refinancing is
recorded by `qota.patches.v16_10_0_record_refinanced_debts`.

Delinquent Subscribers evaluates DP-04 monthly arrears and refinancing arrears
policies per `Contract Service` from `Service Type Policy Revision` (with legacy fallback
only for unmigrated contracts without `Contract Service` rows), using outstanding
ledger balances for thresholds and capture. Available monthly advances are shown separately.
Only the report projection deducts available credit against matching periods.

## Governance

`Service Contract` represents the subscriber–premises legal relationship (`SC-.YY.###`)
and can be created and submitted without initially having any `Contract Service`.
Submitting locks `Premises` with `SELECT ... FOR UPDATE` and blocks any other
submitted contract whose `status` is not `Closed` or `Cancelled` (regardless of
whether linked services are active or suspended). Direct mutations after submit
are rejected; insecure `update_contract_property` has been removed and contract
closure is executed only through `close_contract` (`qota/governance/contract_closure.py`)
after verifying all six `REQ-GOV-08` conditions at `0.01` currency precision under
row locks (with `indeterminate` blocking closure until later-phase sources are
integrated).

`Service Type` (`ST-.####`) defines configurable operational and billing policies
without hardcoded potable-water assumptions, backed by immutable effective-dated
`Service Type Policy Revision` snapshots (`STPR-.YY.-.#####`) rather than Frappe's
`Version` DocType (retained only for UI change auditability via `track_changes = 1`).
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
suspension). DP-04 policies (`is_suspendable`, independent monthly vs refinancing
arrears thresholds, grace/notice days, suspension & reconnection weekdays, technical cut/
reconnection flags) are stored historically on `Service Type` and `Service Type Policy
Revision`. Any valid settlement reduction (`>= 1` currency quantum) on a captured
`Debt Ledger Entry` automatically cancels `Suspension Scheduled` cycles referencing it
and is never reactivated by a later receipt cancellation; `execute_suspension` revalidates
under pessimistic locks. The cycle snapshots currency, precision, obligation class, original
and outstanding amounts and the effective policy revision. Execution must be on or after
the scheduled date and cannot be future-dated. Reconnection requires all captured obligations of the cycle to
have zero outstanding balance and generates a `Reconnection Fee` charge only after
execution (`reconnection_charge_on_*`, `Service Charge Rate`), which must be paid in full
through ledger payments or applied advances before scheduling or executing reconnection (same-day allowed).

`Service Suspension`, `Service Reconnection`, and `Service Fine` are operationally
retired (kept read-only solely for historical records and migration); `Service Suspensions`
report queries `Service Status Cycle`.

## Institutional Settings and telephone capture

`Institutional Settings`, presented in desk as Governance Settings /
Configuración de Gobernanza, is the administrative Single of Governance,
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
the Governance Settings link in Settings, and the `Governance` dock title.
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

## Local development environment

Bench operation for a checkout is documented in `AGENTS.local.md` when that
local file is present. A published clone does not include that file or the
local tooling it describes, and the application does not depend on them.

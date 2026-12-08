# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Append-only immutable central financial ledger for Treasury containers."""

from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, get_datetime, getdate

from qota.common.dates import format_period_mm_yyyy, local_now
from qota.common.money import to_decimal
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import (
	get_active_enablement_cycle,
	lock_active_enablement_cycle,
)
from qota.treasury.naming import next_treasury_document_name

_LEDGER_INSERT_AUTH = object()

ALLOWED_CONTAINER_TYPES: tuple[str, ...] = ("Collection Point", "Treasury Account")

P08_MOVEMENT_SOURCES = {
	"Transfer Reservation": ("Transfer", "Treasury Transfer"),
	"Transfer Release": ("Transfer", "Treasury Transfer"),
	"Transfer Out": ("Transfer", "Treasury Transfer"),
	"Transfer In": ("Transfer", "Treasury Transfer"),
	"Fund Advance Disbursement": ("Fund Advance", "Fund Advance"),
	"Fund Advance Reversal": ("Fund Advance", "Fund Advance"),
	"Fund Settlement Return": ("Fund Settlement", "Fund Settlement"),
	"Fund Settlement Return Reversal": ("Fund Settlement", "Fund Settlement"),
	"Reconciliation Recovery": ("Reconciliation", "Treasury Reconciliation Operation"),
	"Reconciliation Surplus Recognition": ("Reconciliation", "Treasury Reconciliation Operation"),
	"Reconciliation Compensation": ("Reconciliation", "Treasury Reconciliation Operation"),
	"Reconciliation Reinstatement": ("Reconciliation", "Treasury Reconciliation Operation"),
	"Reconciliation Reversal": ("Reconciliation", "Treasury Reconciliation Operation"),
}
_P08_POSTING_AUTH = object()
_TRANSFER_POSTING_AUTH = object()
_TRANSFER_EFFECTS = {
	"Transfer Reservation": (False, 0, 1),
	"Transfer Release": (False, 0, -1),
	"Transfer Out": (False, -1, -1),
	"Transfer In": (True, 1, 0),
}

ACTIVE_MOVEMENT_CATEGORIES: dict[str, str] = {
	**{movement: source[0] for movement, source in P08_MOVEMENT_SOURCES.items()},
	"Opening Balance": "Opening Balance",
	"Opening Cash Shortage": "Session Difference",
	"Opening Cash Surplus": "Session Difference",
	"Closing Cash Shortage": "Session Difference",
	"Closing Cash Surplus": "Session Difference",
	"Payment Receipt Cash": "Collection",
	"Combined Payment Cash Reserve": "Collection",
	"Combined Payment Reserve Release": "Collection",
	"Combined Rejection Reserve Release": "Collection",
	"Payment Verification Non-Cash": "Collection",
	"Receipt Cancellation Refund": "Refund",
	"Receipt Cancellation Custodial Hold": "Custody",
	"Custodial Reapplication Release": "Custody",
	"Custodial Refund": "Refund",
	"Subscriber Advance Refund": "Refund",
	"Subscriber Advance Refund Reversal": "Refund",
	"Direct Income": "Income",
	"Direct Income Reversal": "Income",
	"Direct Expense": "Expense",
	"Direct Expense Reversal": "Expense",
}


def on_doctype_update() -> None:
	frappe.db.add_index(
		"Treasury Ledger Entry",
		["enablement_cycle", "container_type", "container_name", "posting_datetime", "name"],
		"tle_container_cycle_chrono",
	)
	frappe.db.add_index(
		"Treasury Ledger Entry",
		["reference_doctype", "reference_name"],
		"tle_reference_lookup",
	)
	frappe.db.add_index(
		"Treasury Ledger Entry", ["cash_session", "movement_category"], "tle_session_movements"
	)


class TreasuryLedgerEntry(Document):
	def autoname(self) -> None:
		self.name = next_treasury_document_name(self)

	def db_insert(self, *args, **kwargs):
		if self.flags.get("ledger_insert_auth") is not _LEDGER_INSERT_AUTH:
			frappe.throw(
				_("Treasury Ledger Entry records can only be created by authorized Treasury operations."),
				frappe.PermissionError,
			)
		return super().db_insert(*args, **kwargs)

	def db_update(self):
		frappe.throw(_("Treasury Ledger Entry records are immutable."), frappe.PermissionError)

	def before_rename(self, *args, **kwargs):
		frappe.throw(_("Treasury Ledger Entry records cannot be renamed."), frappe.PermissionError)

	def on_trash(self):
		frappe.throw(_("Treasury Ledger Entry records cannot be deleted."), frappe.PermissionError)


def _assert_period_not_locked(posting_date) -> None:
	from qota.treasury.doctype.treasury_period_lock.treasury_period_lock import assert_period_open

	assert_period_open(posting_date)


def _cycle_precision(enablement_cycle: str, for_update: bool = False) -> tuple[str, int, Decimal]:
	lock = " LOCK IN SHARE MODE" if for_update else ""
	rows = frappe.db.sql(
		f"SELECT currency, currency_precision FROM `tabTreasury Enablement Cycle` WHERE name = %s{lock}",
		(enablement_cycle,),
		as_dict=True,
	)
	row = rows[0] if rows else None
	if not row:
		frappe.throw(_("Treasury Enablement Cycle {0} does not exist.").format(enablement_cycle))
	precision = cint(row["currency_precision"])
	return row["currency"], precision, Decimal(1).scaleb(-precision)


def _read_head_balances(head, head_name, currency, precision, quantum):
	try:
		components = json.loads(head.balance_components)
		entry_count = components["entry_count"]
		reserves = components["reserves"]
		if (
			type(entry_count) is not int
			or entry_count < 1
			or not isinstance(reserves, list)
			or len(reserves) not in (4, 5)
		):
			raise ValueError
		reserves = tuple(Decimal(str(value)) for value in reserves)
		if len(reserves) == 4:
			reserves += (Decimal(0),)
		physical = Decimal(str(head.physical_balance_after))
		encumbered = Decimal(str(head.encumbered_balance_after))
		if (
			(head.currency, head.currency_precision) != (currency, precision)
			or any(
				not value.is_finite() or value < 0 or value % quantum
				for value in (*reserves, physical, encumbered)
			)
			or sum(reserves) != encumbered
		):
			raise ValueError
		return physical.quantize(quantum), reserves, entry_count
	except (InvalidOperation, KeyError, TypeError, ValueError):
		frappe.throw(_("Treasury ledger head {0} has invalid balance components.").format(head_name))


def get_container_balances(
	container_type: str,
	container_name: str,
	enablement_cycle: str | None = None,
	for_update: bool = False,
) -> dict:
	"""Compute exact Decimal physical, encumbered, effective reserved, impaired, and available balances."""
	if container_type not in ALLOWED_CONTAINER_TYPES:
		frappe.throw(_("Invalid container type: {0}.").format(container_type))
	if not container_name:
		frappe.throw(_("Container name is required."))
	if not enablement_cycle:
		active_cyc = (
			lock_active_enablement_cycle(mode="UPDATE")
			if for_update
			else get_active_enablement_cycle()
		)
		if not active_cyc:
			frappe.throw(_("Enablement cycle is required."))
		enablement_cycle = active_cyc["name"]

	head = None
	head_name = None
	if for_update:
		head_name = frappe.db.get_value(container_type, container_name, "ledger_head", for_update=True)
	currency, precision, quantum = _cycle_precision(enablement_cycle, for_update=for_update)
	zero = Decimal("0").quantize(quantum)

	if head_name:
		head = frappe.db.get_value(
			"Treasury Ledger Entry",
			head_name,
			[
				"enablement_cycle",
				"container_type",
				"container_name",
				"currency",
				"currency_precision",
				"physical_balance_after",
				"encumbered_balance_after",
				"balance_components",
			],
			as_dict=True,
			for_update=True,
		)
		if not head or (head.container_type, head.container_name) != (container_type, container_name):
			frappe.throw(
				_("Treasury ledger head {0} does not belong to this container.").format(head_name)
			)

	if head and head.enablement_cycle == enablement_cycle:
		physical, (verif, cust, surplus, exp_hold, transfer), entry_count = _read_head_balances(
			head, head_name, currency, precision, quantum
		)
		has_opening = True
	else:
		# Immutable history without a head predates the cursor. All new appends
		# publish their head atomically under the container row lock.
		rows = frappe.db.sql(
			"""
			SELECT movement_type, physical_delta, verification_reserve_delta,
				custodial_reserve_delta, surplus_reserve_delta, expense_hold_delta, transfer_reserve_delta
			FROM `tabTreasury Ledger Entry`
			WHERE enablement_cycle = %s AND container_type = %s AND container_name = %s
			""",
			(enablement_cycle, container_type, container_name),
			as_dict=True,
		)
		physical, verif, cust, surplus, exp_hold, transfer = (
			sum((to_decimal(row[field], quantum) for row in rows), start=zero)
			for field in (
				"physical_delta",
				"verification_reserve_delta",
				"custodial_reserve_delta",
				"surplus_reserve_delta",
				"expense_hold_delta",
				"transfer_reserve_delta",
			)
		)
		has_opening = any(row["movement_type"] == "Opening Balance" for row in rows)
		entry_count = len(rows)

	encumbered = (verif + cust + surplus + exp_hold + transfer).quantize(quantum)
	effective_reserved = min(physical, encumbered).quantize(quantum)
	impaired_reserve = max(zero, (encumbered - physical).quantize(quantum))
	available = max(zero, (physical - encumbered).quantize(quantum))

	return {
		"enablement_cycle": enablement_cycle,
		"container_type": container_type,
		"container_name": container_name,
		"currency": currency,
		"currency_precision": precision,
		"quantum": quantum,
		"physical_balance": physical,
		"verification_reserved": verif,
		"custodial_reserved": cust,
		"surplus_reserved": surplus,
		"expense_held": exp_hold,
		"transfer_reserved": transfer,
		"encumbered_balance": encumbered,
		"effective_reserved": effective_reserved,
		"impaired_reserve": impaired_reserve,
		"available_balance": available,
		"has_opening_balance": has_opening,
		"entry_count": entry_count,
	}


def get_container_registered_balance_at_date(
	container_type: str, container_name: str, enablement_cycle: str, posting_date, *, for_update=False
) -> Decimal | None:
	"""Return physical/bank balance at the close of the given date, if opened."""
	if container_type not in ALLOWED_CONTAINER_TYPES:
		frappe.throw(_("Invalid container type: {0}.").format(container_type))
	if for_update:
		frappe.db.get_value(container_type, container_name, "name", for_update=True)
	_, _, quantum = _cycle_precision(enablement_cycle, for_update=for_update)
	lock = " LOCK IN SHARE MODE" if for_update else ""
	rows = frappe.db.sql(
		f"""
		SELECT movement_type, physical_delta
		FROM `tabTreasury Ledger Entry`
		WHERE container_type = %s AND container_name = %s AND enablement_cycle = %s
			AND posting_date <= %s
		{lock}
		""",
		(container_type, container_name, enablement_cycle, getdate(posting_date)),
	)
	if not any(movement == "Opening Balance" for movement, _ in rows):
		return None
	return sum((to_decimal(delta, quantum) for _, delta in rows), Decimal(0)).quantize(quantum)


def record_transfer_movement(
	transfer_name: str, movement_type: str, occurred_at, *, posting_authority
) -> Document:
	"""Append the canonical effect of a locked pending transfer."""
	if posting_authority is not _TRANSFER_POSTING_AUTH:
		frappe.throw(_("Treasury movement does not match its source document."), frappe.PermissionError)
	destination, physical_factor, reserve_factor = _TRANSFER_EFFECTS[movement_type]
	source = frappe.db.get_value(
		"Treasury Transfer", transfer_name,
		[
			"docstatus", "status", "enablement_cycle", "amount", "reservation_entry", "emitted_by",
			"emitted_at", "origin_type", "origin_name", "origin_session",
			"destination_type", "destination_name", "destination_session",
		],
		as_dict=True, for_update=True,
	)
	if not source or cint(source.docstatus) != 1 or source.status != "Pending Receipt":
		frappe.throw(_("Treasury movement does not match its source document."))
	if movement_type == "Transfer Reservation":
		if source.emitted_by != frappe.session.user or get_datetime(source.emitted_at) != get_datetime(occurred_at):
			frappe.throw(_("Treasury movement does not match its source document."))
	else:
		reservation = frappe.db.get_value(
			"Treasury Ledger Entry", source.reservation_entry,
			["idempotency_key", "transfer_reserve_delta", "physical_delta"],
			as_dict=True, for_update=True,
		) if source.reservation_entry else None
		if (
			not reservation
			or reservation.idempotency_key != f"TTR:{transfer_name}:Transfer Reservation"
			or Decimal(str(reservation.transfer_reserve_delta)) != Decimal(str(source.amount))
			or reservation.physical_delta
		):
			frappe.throw(_("This transfer does not have its original reservation."))

	side, other = ("destination", "origin") if destination else ("origin", "destination")
	amount = Decimal(str(source.amount))
	return record_treasury_movement(
		container_type=source[f"{side}_type"],
		container_name=source[f"{side}_name"],
		movement_type=movement_type,
		amount=amount,
		physical_delta=physical_factor * amount,
		transfer_reserve_delta=reserve_factor * amount,
		reference_doctype="Treasury Transfer",
		reference_name=transfer_name,
		idempotency_key=f"TTR:{transfer_name}:{movement_type}",
		enablement_cycle=source.enablement_cycle,
		posting_datetime=occurred_at,
		cash_session=source[f"{side}_session"],
		counterparty_type=source[f"{other}_type"],
		counterparty_name=source[f"{other}_name"],
		posting_authority=_TRANSFER_POSTING_AUTH,
	)


def _validate_movement_source_and_deltas(
	*,
	enablement_cycle: str,
	container_type: str,
	container_name: str,
	movement_type: str,
	reference_doctype: str,
	reference_name: str,
	idempotency_key: str,
	line_key: str,
	amount_dec: Decimal,
	phys_delta: Decimal,
	verif_delta: Decimal,
	cust_delta: Decimal,
	surplus_delta: Decimal,
	exp_delta: Decimal,
	cash_received: Decimal | None,
	change_returned: Decimal | None,
	cash_session: str | None,
	counterparty_type: str | None,
	counterparty_name: str | None,
	is_reversal: int,
	reverses_entry: str | None,
	posting_date,
	quantum: Decimal,
	zero: Decimal,
) -> tuple[str | None, object | None]:
	"""Validate source document coherence, sign invariants, and return any pre-linked existing entry name."""
	if movement_type == "Opening Balance":
		if reference_doctype != "Treasury Opening Balance":
			frappe.throw(_("Treasury movement does not match its source document."))
		source = frappe.db.get_value(
			reference_doctype,
			reference_name,
			[
				"docstatus",
				"enablement_cycle",
				"target_type",
				"target_name",
				"opening_amount",
				"posting_date",
				"treasury_ledger_entry",
			],
			as_dict=True,
			for_update=True,
		)
		canonical_key = f"TOB:{enablement_cycle}:{container_type}:{container_name}"
		if idempotency_key != canonical_key:
				frappe.throw(
				_("Idempotency key collision detected for Treasury Ledger Entry ({0}).").format(
					idempotency_key
				)
			)
		existing_name = source and source.treasury_ledger_entry
		return existing_name, (
			lambda: bool(
				source
				and cint(source.docstatus) == 1
				and source.enablement_cycle == enablement_cycle
				and source.target_type == container_type
				and source.target_name == container_name
				and to_decimal(source.opening_amount, quantum) == amount_dec
				and line_key == "MAIN"
				and phys_delta == amount_dec
				and amount_dec >= zero
				and verif_delta == zero
				and cust_delta == zero
				and surplus_delta == zero
				and not cash_session
				and not counterparty_type
				and not counterparty_name
				and cash_received is None
				and change_returned is None
				and not cint(is_reversal)
				and not reverses_entry
				and (posting_date is None or getdate(posting_date) == getdate(source.posting_date))
			)
		)

	if movement_type in (
		"Opening Cash Shortage",
		"Opening Cash Surplus",
		"Closing Cash Shortage",
		"Closing Cash Surplus",
	):
		if reference_doctype != "Cash Session":
			frappe.throw(_("Treasury movement does not match its source document."))
		origin_stage = "Opening" if movement_type.startswith("Opening") else "Closing"
		stage = origin_stage.lower()
		source = frappe.db.get_value(
			reference_doctype,
			reference_name,
			[
				"docstatus",
				"enablement_cycle",
				"collection_point",
				"status",
				f"{stage}_difference",
				f"{stage}_ledger_entry",
			],
			as_dict=True,
			for_update=True,
		)
		canonical_key = f"CSES-{'OPEN' if origin_stage == 'Opening' else 'CLOSE'}:{reference_name}"
		if idempotency_key != canonical_key:
			frappe.throw(
				_("Idempotency key collision detected for Treasury Ledger Entry ({0}).").format(
					idempotency_key
				)
			)
		is_surplus = movement_type.endswith("Surplus")
		existing_name = source and source.get(f"{stage}_ledger_entry")
		return existing_name, (
			lambda: bool(
				source
				and cint(source.docstatus) == 1
				and source.enablement_cycle == enablement_cycle
				and container_type == "Collection Point"
				and source.collection_point == container_name
				and cash_session == reference_name
				and source.status == ("Draft" if origin_stage == "Opening" else "Open")
				and to_decimal(source.get(f"{stage}_difference"), quantum) == phys_delta
				and line_key == f"{origin_stage.upper()}_DIFFERENCE"
				and amount_dec > zero
				and phys_delta == (amount_dec if is_surplus else -amount_dec)
				and surplus_delta == (amount_dec if is_surplus else zero)
				and verif_delta == zero
				and cust_delta == zero
				and not counterparty_type
				and not counterparty_name
				and cash_received is None
				and change_returned is None
				and not cint(is_reversal)
				and not reverses_entry
			)
		)

	if movement_type in ("Direct Expense", "Direct Expense Reversal"):
		if container_type != "Treasury Account":
			frappe.throw(
				_("Direct institutional expenses cannot be executed from a Collection Point."),
				frappe.ValidationError,
			)
		if reference_doctype != "Expense Receipt":
			frappe.throw(_("Treasury movement does not match its source document."))
		expect_rev = movement_type == "Direct Expense Reversal"
		return None, (
			lambda: bool(
				amount_dec > zero
				and phys_delta == (amount_dec if expect_rev else -amount_dec)
				and verif_delta == zero
				and cust_delta == zero
				and surplus_delta == zero
				and bool(cint(is_reversal)) == expect_rev
				and (bool(reverses_entry) if expect_rev else not reverses_entry)
			)
		)

	if movement_type in ("Direct Income", "Direct Income Reversal"):
		if container_type != "Treasury Account" or reference_doctype != "Income Receipt":
			frappe.throw(_("Treasury movement does not match its source document."))
		expect_rev = movement_type == "Direct Income Reversal"
		return None, (
			lambda: bool(
				amount_dec > zero
				and phys_delta == (-amount_dec if expect_rev else amount_dec)
				and verif_delta == zero
				and cust_delta == zero
				and surplus_delta == zero
				and bool(cint(is_reversal)) == expect_rev
				and (bool(reverses_entry) if expect_rev else not reverses_entry)
			)
		)

	if movement_type in ("Payment Receipt Cash", "Combined Payment Cash Reserve"):
		if container_type != "Collection Point" or reference_doctype != "Payment Receipt" or not cash_session:
			frappe.throw(_("Treasury movement does not match its source document."))
		is_combined = movement_type == "Combined Payment Cash Reserve"
		return None, (
			lambda: bool(
				amount_dec > zero
				and phys_delta == amount_dec
				and verif_delta == (amount_dec if is_combined else zero)
				and cust_delta == zero
				and surplus_delta == zero
				and not cint(is_reversal)
				and not reverses_entry
				and (
					(cash_received is None and change_returned is None)
					or (
						cash_received is not None
						and change_returned is not None
						and cash_received >= amount_dec
						and change_returned >= zero
						and (cash_received - change_returned).quantize(quantum) == amount_dec
					)
				)
			)
		)

	if movement_type in ("Combined Payment Reserve Release", "Combined Rejection Reserve Release"):
		if container_type != "Collection Point" or reference_doctype != "Payment Verification":
			frappe.throw(_("Treasury movement does not match its source document."))
		return None, (
			lambda: bool(
				amount_dec > zero
				and phys_delta == zero
				and verif_delta == -amount_dec
				and cust_delta == zero
				and surplus_delta == zero
				and not cint(is_reversal)
				and not reverses_entry
			)
		)

	if movement_type == "Payment Verification Non-Cash":
		if container_type != "Treasury Account" or reference_doctype != "Payment Verification":
			frappe.throw(_("Treasury movement does not match its source document."))
		return None, (
			lambda: bool(
				amount_dec > zero
				and phys_delta == amount_dec
				and verif_delta == zero
				and cust_delta == zero
				and surplus_delta == zero
				and not cint(is_reversal)
				and not reverses_entry
			)
		)

	if movement_type == "Receipt Cancellation Refund":
		if reference_doctype != "Payment Receipt":
			frappe.throw(_("Treasury movement does not match its source document."))
		if container_type == "Collection Point" and not cash_session:
			frappe.throw(_("A valid open Cash Session is required for Collection Point refunds."))
		return None, (
			lambda: bool(
				amount_dec > zero
				and phys_delta == -amount_dec
				and verif_delta == zero
				and cust_delta == zero
				and surplus_delta == zero
				and cint(is_reversal) == 1
			)
		)

	if movement_type == "Receipt Cancellation Custodial Hold":
		if reference_doctype != "Payment Receipt":
			frappe.throw(_("Treasury movement does not match its source document."))
		return None, (
			lambda: bool(
				amount_dec > zero
				and phys_delta == zero
				and verif_delta == zero
				and cust_delta == amount_dec
				and surplus_delta == zero
			)
		)

	if movement_type == "Custodial Reapplication Release":
		if reference_doctype != "Payment Receipt":
			frappe.throw(_("Treasury movement does not match its source document."))
		return None, (
			lambda: bool(
				amount_dec > zero
				and phys_delta == zero
				and verif_delta == zero
				and cust_delta == -amount_dec
				and surplus_delta == zero
			)
		)

	if movement_type == "Custodial Refund":
		if reference_doctype != "Payment Receipt":
			frappe.throw(_("Treasury movement does not match its source document."))
		if container_type == "Collection Point" and not cash_session:
			frappe.throw(_("A valid open Cash Session is required for Collection Point refunds."))
		return None, (
			lambda: bool(
				amount_dec > zero
				and phys_delta == -amount_dec
				and verif_delta == zero
				and cust_delta == -amount_dec
				and surplus_delta == zero
			)
		)

	if movement_type in ("Subscriber Advance Refund", "Subscriber Advance Refund Reversal"):
		if reference_doctype != "Advance Operation":
			frappe.throw(_("Treasury movement does not match its source document."))
		expect_rev = movement_type == "Subscriber Advance Refund Reversal"
		if not expect_rev and container_type == "Collection Point" and not cash_session:
			frappe.throw(_("A valid open Cash Session is required for Collection Point refunds."))
		return None, (
			lambda: bool(
				amount_dec > zero
				and phys_delta == (amount_dec if expect_rev else -amount_dec)
				and verif_delta == zero
				and cust_delta == zero
				and surplus_delta == zero
				and bool(cint(is_reversal)) == expect_rev
				and (bool(reverses_entry) if expect_rev else not reverses_entry)
			)
		)

	frappe.throw(_("Treasury movement type {0} is not active.").format(movement_type))


def record_treasury_movement(
	*,
	container_type: str,
	container_name: str,
	movement_type: str,
	amount,
	physical_delta,
	reference_doctype: str,
	reference_name: str,
	idempotency_key: str,
	enablement_cycle: str | None = None,
	movement_category: str | None = None,
	posting_date=None,
	posting_datetime=None,
	verification_reserve_delta=0,
	custodial_reserve_delta=0,
	surplus_reserve_delta=0,
	expense_hold_delta=0,
	transfer_reserve_delta=0,
	posting_authority=None,
	cash_received=None,
	change_returned=None,
	cash_session: str | None = None,
	counterparty_type: str | None = None,
	counterparty_name: str | None = None,
	line_key: str = "MAIN",
	is_reversal: int = 0,
	reverses_entry: str | None = None,
	actor_user: str | None = None,
	remarks: str | None = None,
) -> Document:
	"""Validate invariants and append an immutable Treasury Ledger Entry inside the caller's transaction."""
	if container_type not in ALLOWED_CONTAINER_TYPES:
		frappe.throw(_("Invalid container type: {0}.").format(container_type))
	container_name = (container_name or "").strip()
	if not container_name:
		frappe.throw(_("Container name is required."))

	expected_category = ACTIVE_MOVEMENT_CATEGORIES.get(movement_type)
	if not expected_category:
		frappe.throw(_("Treasury movement type {0} is not active.").format(movement_type))
	if movement_category is None:
		movement_category = expected_category
	elif movement_category != expected_category:
		frappe.throw(
			_("Movement Category {0} does not match Movement Type {1}.").format(
				movement_category, movement_type
			)
		)

	idempotency_key = (idempotency_key or "").strip()
	if not idempotency_key:
		frappe.throw(_("Idempotency Key is required for Treasury Ledger Entry."))
	if not reference_doctype or not reference_name:
		frappe.throw(_("Reference DocType and Reference Name are required."))

	container = frappe.db.get_value(
		container_type, container_name, ["enabled"], as_dict=True, for_update=True
	)
	if not container:
		frappe.throw(_("Container name is required."))

	if not enablement_cycle:
		active_cyc = lock_active_enablement_cycle()
		if not active_cyc:
			frappe.throw(_("Treasury is currently disabled. No active Treasury Enablement Cycle exists."))
		enablement_cycle = active_cyc["name"]

	currency, precision, quantum = _cycle_precision(enablement_cycle, for_update=True)
	zero = Decimal("0").quantize(quantum)

	def exact_amount(value):
		try:
			parsed = Decimal(str(value)) if value not in (None, "") else zero
			if parsed.is_finite() and parsed % quantum == 0:
				return parsed.quantize(quantum)
		except (InvalidOperation, ValueError):
			pass
		frappe.throw(_("Treasury movement does not match its source document."))

	amount_dec, phys_delta, verif_delta, cust_delta, surplus_delta, exp_delta, transfer_delta = (
		exact_amount(value)
		for value in (
			amount,
			physical_delta,
			verification_reserve_delta,
			custodial_reserve_delta,
			surplus_reserve_delta,
			expense_hold_delta,
			transfer_reserve_delta,
		)
	)
	cash_rec_dec = exact_amount(cash_received) if cash_received is not None else None
	change_ret_dec = exact_amount(change_returned) if change_returned is not None else None
	line_key = (line_key or "MAIN").strip() or "MAIN"

	effect = {
		"enablement_cycle": enablement_cycle,
		"container_type": container_type,
		"container_name": container_name,
		"movement_type": movement_type,
		"movement_category": movement_category,
		"currency": currency,
		"currency_precision": precision,
		"reference_doctype": reference_doctype,
		"reference_name": reference_name,
		"amount": amount_dec,
		"physical_delta": phys_delta,
		"verification_reserve_delta": verif_delta,
		"custodial_reserve_delta": cust_delta,
		"surplus_reserve_delta": surplus_delta,
		"expense_hold_delta": exp_delta,
		"transfer_reserve_delta": transfer_delta,
		"cash_session": cash_session or None,
		"counterparty_type": counterparty_type or None,
		"counterparty_name": counterparty_name or None,
		"cash_received": cash_rec_dec,
		"change_returned": change_ret_dec,
		"line_key": line_key,
		"is_reversal": cint(is_reversal),
		"reverses_entry": reverses_entry or None,
	}

	p08_source = P08_MOVEMENT_SOURCES.get(movement_type)
	if movement_type in _TRANSFER_EFFECTS:
		existing_name = None

		def validator():
			_, physical_factor, reserve_factor = _TRANSFER_EFFECTS[movement_type]
			return (
				posting_authority is _TRANSFER_POSTING_AUTH
				and reference_doctype == "Treasury Transfer"
				and amount_dec > zero
				and phys_delta == physical_factor * amount_dec
				and transfer_delta == reserve_factor * amount_dec
				and verif_delta == cust_delta == surplus_delta == exp_delta == zero
				and cash_rec_dec is None and change_ret_dec is None
				and not is_reversal and not reverses_entry
			)
	elif p08_source:
		existing_name = None

		def validator():
			return (
				posting_authority is _P08_POSTING_AUTH
				and reference_doctype == p08_source[1]
				and amount_dec > zero
				and verif_delta == cust_delta == exp_delta == zero
				and transfer_delta == zero
			)
	else:
		if transfer_delta:
			frappe.throw(_("Treasury movement does not match its source document."))
		existing_name, validator = _validate_movement_source_and_deltas(
			enablement_cycle=enablement_cycle,
			container_type=container_type,
			container_name=container_name,
			movement_type=movement_type,
			reference_doctype=reference_doctype,
			reference_name=reference_name,
			idempotency_key=idempotency_key,
			line_key=line_key,
			amount_dec=amount_dec,
			phys_delta=phys_delta,
			verif_delta=verif_delta,
			cust_delta=cust_delta,
			surplus_delta=surplus_delta,
			exp_delta=exp_delta,
			cash_received=cash_rec_dec,
			change_returned=change_ret_dec,
			cash_session=cash_session,
			counterparty_type=counterparty_type,
			counterparty_name=counterparty_name,
			is_reversal=is_reversal,
			reverses_entry=reverses_entry,
			posting_date=posting_date,
			quantum=quantum,
			zero=zero,
		)

	if not existing_name:
		existing_name = frappe.db.get_value(
			"Treasury Ledger Entry", {"idempotency_key": idempotency_key}
		)
	if existing_name:
		existing = frappe.get_doc("Treasury Ledger Entry", existing_name, for_update=True)

		def same_value(field, value):
			stored = existing.get(field)
			if isinstance(value, Decimal):
				return (stored is not None or field == "transfer_reserve_delta") and to_decimal(stored, quantum) == value
			return (stored or None) == value if value is None else stored == value

		if (
			existing.idempotency_key == idempotency_key
			and (posting_date is None or getdate(existing.posting_date) == getdate(posting_date))
			and all(same_value(field, value) for field, value in effect.items())
		):
			return existing
		frappe.throw(
			_("Idempotency key collision detected for Treasury Ledger Entry ({0}).").format(
				idempotency_key
			)
		)

	active = lock_active_enablement_cycle()
	if not active or active["name"] != enablement_cycle:
		frappe.throw(_("Treasury Enablement Cycle {0} is not Active.").format(enablement_cycle))

	if exp_delta != zero or not validator():
		frappe.throw(_("Treasury movement does not match its source document."))

	post_dt = get_datetime(posting_datetime) if posting_datetime else local_now()
	post_date = getdate(posting_date) if posting_date else getdate(post_dt)
	_assert_period_not_locked(post_date)

	if not cint(container.enabled):
		frappe.throw(_("Treasury container {0} is disabled.").format(container_name))

	before = get_container_balances(
		container_type=container_type,
		container_name=container_name,
		enablement_cycle=enablement_cycle,
		for_update=True,
	)

	if movement_type == "Opening Balance":
		if before["has_opening_balance"] or before["entry_count"] > 0:
			frappe.throw(
				_(
					"An Opening Balance or prior movement already exists for {0} {1} in cycle {2}."
				).format(container_type, container_name, enablement_cycle)
			)
	else:
		if not before["has_opening_balance"]:
			frappe.throw(
				_(
					"A confirmed Treasury Opening Balance is required for {0} {1} in cycle {2} before recording movements."
				).format(container_type, container_name, enablement_cycle)
			)

	if movement_type == "Transfer Out" and before["impaired_reserve"] > zero:
		frappe.throw(_("This transfer cannot be received while the origin has an impaired reserve."))

	if change_ret_dec is not None and change_ret_dec > zero:
		effective_pool = (before["available_balance"] + (cash_rec_dec or zero)).quantize(quantum)
		if effective_pool < change_ret_dec:
			frappe.throw(
				_(
					"Insufficient available cash in {0} ({1} plus received {2}) to return change ({3})."
				).format(container_name, before["available_balance"], cash_rec_dec or zero, change_ret_dec)
			)

	net_unencumbered_delta = (
		phys_delta - verif_delta - cust_delta - surplus_delta - exp_delta - transfer_delta
	).quantize(quantum)
	if net_unencumbered_delta < zero and movement_type not in (
		"Opening Cash Shortage",
		"Closing Cash Shortage",
	):
		required_available = abs(net_unencumbered_delta).quantize(quantum)
		if before["available_balance"] < required_available:
			frappe.throw(
				_(
					"Insufficient available funds in {0} {1}: available {2}, required {3}."
				).format(container_type, container_name, before["available_balance"], required_available)
			)

	physical_after = (before["physical_balance"] + phys_delta).quantize(quantum)
	verif_after = (before["verification_reserved"] + verif_delta).quantize(quantum)
	cust_after = (before["custodial_reserved"] + cust_delta).quantize(quantum)
	surplus_after = (before["surplus_reserved"] + surplus_delta).quantize(quantum)
	exp_after = (before["expense_held"] + exp_delta).quantize(quantum)
	transfer_after = (before["transfer_reserved"] + transfer_delta).quantize(quantum)

	if physical_after < zero:
		frappe.throw(
			_("Movement would result in a negative physical balance ({0}) for {1} {2}.").format(
				physical_after, container_type, container_name
			)
		)
	if any(val < zero for val in (verif_after, cust_after, surplus_after, exp_after, transfer_after)):
		frappe.throw(
			_("Movement would result in a negative reserve balance for {0} {1}.").format(
				container_type, container_name
			)
		)

	encumbered_after = (verif_after + cust_after + surplus_after + exp_after + transfer_after).quantize(quantum)
	effective_reserved_after = min(physical_after, encumbered_after).quantize(quantum)
	impaired_reserve_after = max(zero, (encumbered_after - physical_after).quantize(quantum))
	available_after = max(zero, (physical_after - encumbered_after).quantize(quantum))
	available_delta = (available_after - before["available_balance"]).quantize(quantum)

	entry = frappe.new_doc("Treasury Ledger Entry")
	entry.enablement_cycle = enablement_cycle
	entry.posting_datetime = post_dt
	entry.posting_date = post_date
	entry.period = format_period_mm_yyyy(post_date)
	entry.container_type = container_type
	entry.container_name = container_name
	entry.treasury_account = container_name if container_type == "Treasury Account" else None
	entry.collection_point = container_name if container_type == "Collection Point" else None
	entry.movement_category = movement_category
	entry.movement_type = movement_type
	entry.currency = currency
	entry.currency_precision = precision
	entry.amount = amount_dec
	entry.physical_delta = phys_delta
	entry.verification_reserve_delta = verif_delta
	entry.custodial_reserve_delta = cust_delta
	entry.surplus_reserve_delta = surplus_delta
	entry.expense_hold_delta = exp_delta
	entry.transfer_reserve_delta = transfer_delta
	entry.available_delta = available_delta
	entry.physical_balance_after = physical_after
	entry.encumbered_balance_after = encumbered_after
	entry.effective_reserved_after = effective_reserved_after
	entry.impaired_reserve_after = impaired_reserve_after
	entry.available_balance_after = available_after
	entry.cash_received = cash_rec_dec
	entry.change_returned = change_ret_dec
	entry.cash_session = cash_session
	entry.counterparty_type = counterparty_type
	entry.counterparty_name = counterparty_name
	entry.reference_doctype = reference_doctype
	entry.reference_name = reference_name
	entry.line_key = line_key
	entry.idempotency_key = idempotency_key
	entry.is_reversal = cint(is_reversal)
	entry.reverses_entry = reverses_entry
	entry.actor_user = (actor_user or frappe.session.user or "").strip() or "Administrator"
	entry.remarks = (remarks or "").strip() or None

	entry.balance_components = json.dumps(
		{
			"entry_count": before["entry_count"] + 1,
			"reserves": [str(value) for value in (verif_after, cust_after, surplus_after, exp_after, transfer_after)],
		}
	)
	entry.flags.ledger_insert_auth = _LEDGER_INSERT_AUTH
	try:
		entry.insert(ignore_permissions=True)
	finally:
		entry.flags.pop("ledger_insert_auth", None)
		entry.flags.pop("ignore_permissions", None)
	# Publish the cursor under the same container lock as the append. A
	# document save would rewrite the container configuration and children.
	frappe.db.set_value(
		container_type, container_name, "ledger_head", entry.name, update_modified=False
	)
	return entry


@frappe.whitelist(methods=["GET"])
def get_authorized_container_balances(
	container_type: str,
	container_name: str,
	enablement_cycle: str | None = None,
) -> dict:
	"""Return container balances after enforcing authentication and native Frappe / User Permissions."""
	user = (getattr(frappe.session, "user", None) or "").strip()
	if not user or user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)

	frappe.has_permission("Treasury Ledger Entry", "read", throw=True)

	container_type = (container_type or "").strip()
	container_name = (container_name or "").strip()
	if container_type not in ALLOWED_CONTAINER_TYPES or not container_name:
		frappe.throw(_("Valid container_type and container_name are required."))

	if not frappe.db.exists(container_type, container_name):
		frappe.throw(_("{0} {1} does not exist.").format(_(container_type), container_name))

	frappe.has_permission(container_type, "read", doc=container_name, throw=True)

	target_cycle = (enablement_cycle or "").strip()
	if not target_cycle:
		active = get_active_enablement_cycle(lock_mode=None)
		if not active:
			return {
				"enablement_cycle": None,
				"container_type": container_type,
				"container_name": container_name,
				"currency": None,
				"currency_precision": 2,
				"physical_balance": 0.0,
				"verification_reserved": 0.0,
				"custodial_reserved": 0.0,
				"surplus_reserved": 0.0,
				"expense_held": 0.0,
				"encumbered_balance": 0.0,
				"effective_reserved": 0.0,
				"impaired_reserve": 0.0,
				"available_balance": 0.0,
				"has_opening_balance": False,
				"entry_count": 0,
			}
		target_cycle = active["name"]

	balances = get_container_balances(
		container_type=container_type,
		container_name=container_name,
		enablement_cycle=target_cycle,
		for_update=False,
	)
	return {
		"enablement_cycle": balances["enablement_cycle"],
		"container_type": balances["container_type"],
		"container_name": balances["container_name"],
		"currency": balances["currency"],
		"currency_precision": balances["currency_precision"],
		"physical_balance": float(balances["physical_balance"]),
		"verification_reserved": float(balances["verification_reserved"]),
		"custodial_reserved": float(balances["custodial_reserved"]),
		"surplus_reserved": float(balances["surplus_reserved"]),
		"expense_held": float(balances["expense_held"]),
		"encumbered_balance": float(balances["encumbered_balance"]),
		"effective_reserved": float(balances["effective_reserved"]),
		"impaired_reserve": float(balances["impaired_reserve"]),
		"available_balance": float(balances["available_balance"]),
		"has_opening_balance": balances["has_opening_balance"],
		"entry_count": balances["entry_count"],
	}

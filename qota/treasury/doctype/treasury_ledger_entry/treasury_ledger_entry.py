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

from qota.collections.doctype.bank_account.bank_account import (
	advance_ledger_head as advance_bank_account_ledger_head,
)
from qota.collections.doctype.collection_point.collection_point import (
	advance_ledger_head as advance_collection_point_ledger_head,
)
from qota.common.dates import format_period_mm_yyyy, local_now
from qota.common.money import to_decimal
from qota.treasury.doctype.treasury_account.treasury_account import (
	advance_ledger_head as advance_treasury_account_ledger_head,
)
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import (
	get_active_enablement_cycle,
	lock_enablement_transition,
	validate_effective_time,
	lock_active_enablement_cycle,
)
from qota.common.naming import next_document_name

_LEDGER_INSERT_AUTH = object()

ALLOWED_CONTAINER_TYPES: tuple[str, ...] = ("Collection Point", "Treasury Account", "Bank Account")

SOURCE_BOUND_MOVEMENTS: dict[str, tuple[str, str]] = {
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
_TRANSFER_EFFECTS = {
	"Transfer Reservation": (False, 0, 1),
	"Transfer Release": (False, 0, -1),
	"Transfer Out": (False, -1, -1),
	"Transfer In": (True, 1, 0),
}

ACTIVE_MOVEMENT_CATEGORIES: dict[str, str] = {
	**{movement: source[0] for movement, source in SOURCE_BOUND_MOVEMENTS.items()},
	"Opening Balance": "Opening Balance",
	"Opening Cash Shortage": "Session Difference",
	"Opening Cash Surplus": "Session Difference",
	"Closing Cash Shortage": "Session Difference",
	"Closing Cash Surplus": "Session Difference",
	"Payment Receipt Cash": "Collection",
	"Receipt Cancellation Refund": "Refund",
	"Subscriber Advance Refund": "Refund",
	"Subscriber Advance Refund Reversal": "Refund",
	"Direct Income": "Income",
	"Direct Income Reversal": "Income",
	"Direct Expense": "Expense",
	"Direct Expense Reversal": "Expense",
	"Bank Deposit Confirmation": "Collection",
	"Bank Deposit Confirmation Reversal": "Collection",
	"Bank Deposit Refund": "Refund",
	"Bank Deposit Refund Reversal": "Refund",
	"POS Settlement Credit": "Income",
	"POS Settlement Credit Reversal": "Income",
	"POS Reversal Bank Debit": "Expense",
	"POS Reversal Bank Debit Reversal": "Expense",
	"Historical Bank Receipt Refund": "Refund",
}

_VERIFIED_SOURCE_CALL = object()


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
		self.name = next_document_name(self)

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
		"ledger_head": head_name,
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


def validate_movement_time(cycle, kind, name, day, *, effective_at=None, session=None, label=None):
	"""Read immutable opening evidence under the participant locks, including same-transaction opens."""
	rows = frappe.db.sql(
		"""SELECT posting_date, confirmed_at FROM `tabTreasury Opening Balance`
		WHERE enablement_cycle = %s AND target_type = %s AND target_name = %s
		AND docstatus = 1 AND status = 'Confirmed' LOCK IN SHARE MODE""",
		(cycle.name, kind, name), as_dict=True,
	)
	if len(rows) != 1 or not rows[0].confirmed_at:
		frappe.throw(_("A confirmed Treasury Opening Balance is required."))
	start = None
	if session:
		start = frappe.db.get_value(
			"Cash Session", {"name": session, "collection_point": name, "enablement_cycle": cycle.name},
			"opened_at", for_update=True,
		)
		if not start:
			frappe.throw(_("The Cash Session does not match the Treasury cycle and collection point."))
	validate_effective_time(
		cycle, day, effective_at=effective_at, opening=rows[0], session_start=start, label=label,
	)


def record_transfer_movement(transfer_name: str, movement_type: str, occurred_at) -> Document:
	"""Append the canonical effect of a locked Treasury Transfer decision."""
	if movement_type not in _TRANSFER_EFFECTS:
		frappe.throw(_("Treasury movement does not match its source document."), frappe.PermissionError)
	destination, physical_factor, reserve_factor = _TRANSFER_EFFECTS[movement_type]
	source = frappe.db.get_value(
		"Treasury Transfer",
		transfer_name,
		[
			"docstatus",
			"status",
			"enablement_cycle",
			"amount",
			"reservation_entry",
			"origin_entry",
			"destination_entry",
			"release_entry",
			"emitted_by",
			"emitted_at",
			"decided_at",
			"decided_by",
			"origin_type",
			"origin_name",
			"origin_session",
			"destination_type",
			"destination_name",
			"destination_session",
		],
		as_dict=True,
		for_update=True,
	)
	states = {
		"Transfer Reservation": ("Pending Receipt",),
		"Transfer Release": ("Cancelled", "Rejected"),
		"Transfer Out": ("Received",),
		"Transfer In": ("Received",),
	}
	if not source or source.status not in states[movement_type] or cint(source.docstatus) != (2 if source.status == "Cancelled" else 1):
		frappe.throw(_("Treasury movement does not match its source document."))
	if movement_type == "Transfer Reservation":
		if (
			source.reservation_entry
			or source.emitted_by != frappe.session.user
			or get_datetime(source.emitted_at) != get_datetime(occurred_at)
		):
			frappe.throw(_("Treasury movement does not match its source document."))
	else:
		if (
			source.decided_by != frappe.session.user or get_datetime(source.decided_at) != get_datetime(occurred_at)
			or source.origin_entry or source.destination_entry or source.release_entry
		):
			frappe.throw(_("Treasury movement does not match its source document."), frappe.PermissionError)
		if movement_type == "Transfer In" and not frappe.db.get_value(
			"Treasury Ledger Entry", {"idempotency_key": f"TTR:{transfer_name}:Transfer Out"}, "name", for_update=True
		):
			frappe.throw(_("Treasury movement does not match its source document."), frappe.PermissionError)
		if movement_type in ("Transfer Out", "Transfer In") and (
			source.release_entry or source.emitted_by == frappe.session.user
		):
			frappe.throw(_("Treasury movement does not match its source document."), frappe.PermissionError)
		if movement_type == "Transfer Release" and (source.origin_entry or source.destination_entry):
			frappe.throw(_("Treasury movement does not match its source document."), frappe.PermissionError)
		reservation = (
			frappe.db.get_value(
				"Treasury Ledger Entry",
				source.reservation_entry,
				["idempotency_key", "transfer_reserve_delta", "physical_delta", "enablement_cycle", "container_name", "container_type"],
				as_dict=True,
				for_update=True,
			)
			if source.reservation_entry
			else None
		)
		if (
			not reservation
			or reservation.idempotency_key != f"TTR:{transfer_name}:Transfer Reservation"
			or Decimal(str(reservation.transfer_reserve_delta)) != Decimal(str(source.amount))
			or reservation.enablement_cycle != source.enablement_cycle
			or reservation.container_type != source.origin_type or reservation.container_name != source.origin_name
			or reservation.physical_delta
		):
			frappe.throw(_("This transfer does not have its original reservation."))

	side, other = ("destination", "origin") if destination else ("origin", "destination")
	amount = Decimal(str(source.amount))
	return _record_treasury_movement_internal(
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
		verified_source=_VERIFIED_SOURCE_CALL,
	)


def record_fund_advance_movement(
	advance_name: str,
	*,
	cash_session: str | None = None,
	reversing: bool = False,
) -> Document:
	"""Append the verified disbursement or reversal movement for a persisted Fund Advance."""
	source = frappe.db.get_value(
		"Fund Advance",
		advance_name,
		[
			"docstatus",
			"status",
			"enablement_cycle",
			"currency_precision",
			"origin_type",
			"origin_name",
			"origin_session",
			"amount",
			"pending_amount",
			"posting_date",
			"treasury_beneficiary",
			"purpose",
			"cancellation_reason",
			"treasury_ledger_entry",
			"reversal_ledger_entry",
		],
		as_dict=True,
		for_update=True,
	)
	expected_docstatus = 2 if reversing else 1
	expected_status = "Cancelled" if reversing else "Pending Settlement"
	if (
		not source
		or cint(source.docstatus) != expected_docstatus
		or source.status != expected_status
		or source.origin_type not in ("Collection Point", "Treasury Account")
		or not source.origin_name
	):
		frappe.throw(_("Treasury movement does not match its source document."), frappe.PermissionError)

	quantum = Decimal(1).scaleb(-cint(source.currency_precision))
	amount = to_decimal(source.amount, quantum)
	pending = to_decimal(source.pending_amount, quantum)
	if amount <= 0 or (reversing and pending != 0) or (not reversing and pending != amount):
		frappe.throw(_("Treasury movement does not match its source document."))
	if reversing and not source.treasury_ledger_entry:
		frappe.throw(_("Treasury movement does not match its source document."))

	eff_session = cash_session if reversing else (cash_session or source.origin_session)
	if source.origin_type == "Collection Point":
		if not eff_session or (not reversing and eff_session != source.origin_session):
			frappe.throw(_("A valid open Cash Session is required for Collection Point fund advances."))
		sess = frappe.db.get_value(
			"Cash Session",
			eff_session,
			["docstatus", "status", "collection_point", "enablement_cycle"],
			as_dict=True,
			for_update=True,
		)
		if (
			not sess
			or cint(sess.docstatus) != 1
			or sess.status != "Open"
			or sess.collection_point != source.origin_name
			or sess.enablement_cycle != source.enablement_cycle
		):
			frappe.throw(_("A valid open Cash Session is required for Collection Point fund advances."))
	else:
		eff_session = None

	return _record_treasury_movement_internal(
		enablement_cycle=source.enablement_cycle,
		container_type=source.origin_type,
		container_name=source.origin_name,
		movement_type="Fund Advance Reversal" if reversing else "Fund Advance Disbursement",
		amount=amount,
		physical_delta=amount if reversing else -amount,
		posting_date=getdate(local_now()) if reversing else source.posting_date,
		reference_doctype="Fund Advance",
		reference_name=advance_name,
		idempotency_key=f"FADV-{'CANCEL' if reversing else 'SUBMIT'}:{advance_name}",
		cash_session=eff_session,
		counterparty_type="Treasury Beneficiary",
		counterparty_name=source.treasury_beneficiary,
		is_reversal=int(reversing),
		reverses_entry=source.treasury_ledger_entry if reversing else None,
		remarks=source.cancellation_reason if reversing else source.purpose,
		verified_source=_VERIFIED_SOURCE_CALL,
	)


def record_fund_settlement_return_movement(
	settlement_name: str,
	*,
	cash_session: str | None = None,
	reversing: bool = False,
) -> Document:
	"""Append the verified physical cash return or reversal movement for a persisted Fund Settlement."""
	source = frappe.db.get_value(
		"Fund Settlement",
		settlement_name,
		[
			"docstatus",
			"status",
			"enablement_cycle",
			"currency_precision",
			"return_amount",
			"return_destination_type",
			"return_destination_name",
			"return_session",
			"return_reference",
			"return_ledger_entry",
			"posting_date",
			"treasury_beneficiary",
			"cancellation_reason",
		],
		as_dict=True,
		for_update=True,
	)
	expected_docstatus = 2 if reversing else 1
	expected_status = "Cancelled" if reversing else "Submitted"
	if (
		not source
		or cint(source.docstatus) != expected_docstatus
		or source.status != expected_status
		or source.return_destination_type not in ("Collection Point", "Treasury Account")
		or not source.return_destination_name
	):
		frappe.throw(_("Treasury movement does not match its source document."), frappe.PermissionError)

	quantum = Decimal(1).scaleb(-cint(source.currency_precision))
	amount = to_decimal(source.return_amount, quantum)
	if amount <= 0 or (reversing and not source.return_ledger_entry):
		frappe.throw(_("Treasury movement does not match its source document."))

	eff_session = cash_session if reversing else (cash_session or source.return_session)
	if source.return_destination_type == "Collection Point":
		if not eff_session or (not reversing and eff_session != source.return_session):
			frappe.throw(_("A valid open Cash Session is required for Collection Point settlement returns."))
		sess = frappe.db.get_value(
			"Cash Session",
			eff_session,
			["docstatus", "status", "collection_point", "enablement_cycle"],
			as_dict=True,
			for_update=True,
		)
		if (
			not sess
			or cint(sess.docstatus) != 1
			or sess.status != "Open"
			or sess.collection_point != source.return_destination_name
			or sess.enablement_cycle != source.enablement_cycle
		):
			frappe.throw(_("A valid open Cash Session is required for Collection Point settlement returns."))
	else:
		eff_session = None

	return _record_treasury_movement_internal(
		enablement_cycle=source.enablement_cycle,
		container_type=source.return_destination_type,
		container_name=source.return_destination_name,
		movement_type="Fund Settlement Return Reversal" if reversing else "Fund Settlement Return",
		amount=amount,
		physical_delta=-amount if reversing else amount,
		posting_date=getdate(local_now()) if reversing else source.posting_date,
		reference_doctype="Fund Settlement",
		reference_name=settlement_name,
		idempotency_key=f"FSET-{'CANCEL' if reversing else 'SUBMIT'}:{settlement_name}",
		cash_session=eff_session,
		counterparty_type="Treasury Beneficiary",
		counterparty_name=source.treasury_beneficiary,
		is_reversal=int(reversing),
		reverses_entry=source.return_ledger_entry if reversing else None,
		remarks=source.cancellation_reason if reversing else source.return_reference,
		verified_source=_VERIFIED_SOURCE_CALL,
	)


def record_reconciliation_operation_movement(
	operation_name: str,
	allocation_name: str,
	*,
	reversing: bool = False,
) -> Document:
	"""Append the verified ledger movement for one allocation of a persisted Treasury Reconciliation Operation."""
	op = frappe.db.get_value(
		"Treasury Reconciliation Operation",
		operation_name,
		[
			"docstatus",
			"status",
			"operation_type",
			"enablement_cycle",
			"currency_precision",
			"posting_date",
			"container_type",
			"container_name",
			"recovery_destination_type",
			"recovery_destination_name",
			"cash_session",
			"reversal_cash_session",
			"reason",
			"cancellation_reason",
		],
		as_dict=True,
		for_update=True,
	)
	expected_docstatus = 2 if reversing else 1
	if (
		not op
		or cint(op.docstatus) != expected_docstatus
		or op.operation_type not in ("Recovery", "Surplus Recognition", "Compensation", "Reinstatement")
	):
		frappe.throw(_("Treasury movement does not match its source document."), frappe.PermissionError)

	alloc = frappe.db.get_value(
		"Treasury Reconciliation Allocation",
		{
			"name": allocation_name,
			"parent": operation_name,
			"parenttype": "Treasury Reconciliation Operation",
		},
		["name", "reconciliation_item", "amount", "resolution_applied", "treasury_ledger_entry"],
		as_dict=True,
		for_update=True,
	)
	if not alloc or bool(cint(alloc.resolution_applied)) != bool(reversing):
		frappe.throw(_("Treasury movement does not match its source document."), frappe.PermissionError)

	item = frappe.db.get_value(
		"Treasury Reconciliation Item",
		alloc.reconciliation_item,
		["item_type", "container_type", "container_name", "enablement_cycle"],
		as_dict=True,
		for_update=True,
	)
	if (
		not item
		or (item.container_type, item.container_name, item.enablement_cycle)
		!= (op.container_type, op.container_name, op.enablement_cycle)
		or (op.operation_type == "Compensation" and item.item_type != "Cash Surplus")
	):
		frappe.throw(_("Treasury movement does not match its source document."))

	quantum = Decimal(1).scaleb(-cint(op.currency_precision))
	amount = to_decimal(alloc.amount, quantum)
	if amount <= 0 or (reversing and not alloc.treasury_ledger_entry):
		frappe.throw(_("Treasury movement does not match its source document."))

	if op.operation_type == "Recovery":
		target_type, target_name = op.recovery_destination_type, op.recovery_destination_name
	else:
		target_type, target_name = op.container_type, op.container_name

	physical = amount if op.operation_type in ("Recovery", "Reinstatement") else Decimal(0)
	surplus = -amount if item.item_type == "Cash Surplus" else Decimal(0)
	eff_date = getdate(local_now()) if reversing else op.posting_date

	return _record_treasury_movement_internal(
		container_type=target_type,
		container_name=target_name,
		movement_type="Reconciliation Reversal" if reversing else f"Reconciliation {op.operation_type}",
		amount=amount,
		physical_delta=-physical if reversing else physical,
		surplus_reserve_delta=-surplus if reversing else surplus,
		enablement_cycle=op.enablement_cycle,
		posting_date=eff_date,
		cash_session=op.reversal_cash_session if reversing else op.cash_session,
		reference_doctype="Treasury Reconciliation Operation",
		reference_name=operation_name,
		line_key=alloc.name,
		idempotency_key=f"TRO:{'CANCEL' if reversing else 'SUBMIT'}:{operation_name}:{alloc.name}",
		is_reversal=int(reversing),
		reverses_entry=alloc.treasury_ledger_entry if reversing else None,
		remarks=op.cancellation_reason if reversing else op.reason,
		verified_source=_VERIFIED_SOURCE_CALL,
	)


def record_expense_receipt_movement(receipt_name: str, *, reversing: bool = False) -> Document:
	"""Append the verified outflow or reversal movement for a persisted Expense Receipt."""
	source = frappe.db.get_value(
		"Expense Receipt",
		receipt_name,
		[
			"docstatus",
			"is_historical_migrated",
			"enablement_cycle",
			"currency_precision",
			"funding_source_type",
			"treasury_account",
			"bank_account",
			"expense_purpose",
			"amount",
			"posting_date",
			"description",
			"cancellation_reason",
			"treasury_ledger_entry",
		],
		as_dict=True,
		for_update=True,
	)
	expected_docstatus = 2 if reversing else 1
	if (
		not source
		or cint(source.docstatus) != expected_docstatus
		or cint(source.is_historical_migrated)
		or source.funding_source_type not in ("Treasury Account", "Bank Account")
	):
		frappe.throw(_("Treasury movement does not match its source document."), frappe.PermissionError)

	container_type = "Bank Account" if source.funding_source_type == "Bank Account" else "Treasury Account"
	container_name = source.bank_account if container_type == "Bank Account" else source.treasury_account
	purpose = (source.expense_purpose or "General Institutional Expense").strip()
	if purpose == "POS Reversal Bank Debit" and container_type != "Bank Account":
		frappe.throw(_("Treasury movement does not match its source document."))
	if reversing and not source.treasury_ledger_entry:
		frappe.throw(_("Treasury movement does not match its source document."))

	quantum = Decimal(1).scaleb(-cint(source.currency_precision))
	amt_dec = to_decimal(source.amount, quantum)
	if reversing:
		movement_type = (
			"POS Reversal Bank Debit Reversal"
			if purpose == "POS Reversal Bank Debit"
			else "Direct Expense Reversal"
		)
	else:
		movement_type = "POS Reversal Bank Debit" if purpose == "POS Reversal Bank Debit" else "Direct Expense"

	return _record_treasury_movement_internal(
		enablement_cycle=source.enablement_cycle,
		container_type=container_type,
		container_name=container_name,
		movement_category="Expense",
		movement_type=movement_type,
		amount=amt_dec,
		physical_delta=amt_dec if reversing else -amt_dec,
		posting_date=None if reversing else source.posting_date,
		reference_doctype="Expense Receipt",
		reference_name=receipt_name,
		idempotency_key=f"ERC-{'CANCEL' if reversing else 'SUBMIT'}:{receipt_name}",
		is_reversal=int(reversing),
		reverses_entry=source.treasury_ledger_entry if reversing else None,
		remarks=source.cancellation_reason if reversing else source.description,
		verified_source=_VERIFIED_SOURCE_CALL,
	)


def record_income_receipt_movement(
	receipt_name: str,
	*,
	canonical_ref: str | None = None,
	reversing: bool = False,
) -> Document:
	"""Append the verified inflow or reversal movement for a persisted Income Receipt."""
	source = frappe.db.get_value(
		"Income Receipt",
		receipt_name,
		[
			"docstatus",
			"enablement_cycle",
			"currency_precision",
			"destination_type",
			"treasury_account",
			"bank_account",
			"income_purpose",
			"amount",
			"posting_date",
			"description",
			"cancellation_reason",
			"treasury_ledger_entry",
		],
		as_dict=True,
		for_update=True,
	)
	expected_docstatus = 2 if reversing else 1
	if (
		not source
		or cint(source.docstatus) != expected_docstatus
		or source.destination_type not in ("Treasury Account", "Bank Account")
	):
		frappe.throw(_("Treasury movement does not match its source document."), frappe.PermissionError)

	container_type = "Bank Account" if source.destination_type == "Bank Account" else "Treasury Account"
	container_name = source.bank_account if container_type == "Bank Account" else source.treasury_account
	purpose = (source.income_purpose or "General Institutional Income").strip()
	if purpose == "POS Settlement Credit" and container_type != "Bank Account":
		frappe.throw(_("Treasury movement does not match its source document."))
	if reversing and not source.treasury_ledger_entry:
		frappe.throw(_("Treasury movement does not match its source document."))

	quantum = Decimal(1).scaleb(-cint(source.currency_precision))
	amt_dec = to_decimal(source.amount, quantum)
	if reversing:
		movement_type = (
			"POS Settlement Credit Reversal" if purpose == "POS Settlement Credit" else "Direct Income Reversal"
		)
	else:
		movement_type = "POS Settlement Credit" if purpose == "POS Settlement Credit" else "Direct Income"

	return _record_treasury_movement_internal(
		enablement_cycle=source.enablement_cycle,
		container_type=container_type,
		container_name=container_name,
		movement_category="Income",
		movement_type=movement_type,
		amount=amt_dec,
		physical_delta=-amt_dec if reversing else amt_dec,
		posting_date=None if reversing else source.posting_date,
		reference_doctype="Income Receipt",
		reference_name=receipt_name,
		idempotency_key=f"IRC-{'CANCEL' if reversing else 'SUBMIT'}:{receipt_name}",
		external_bank_credit_ref=None if reversing else (canonical_ref if container_type == "Bank Account" else None),
		is_reversal=int(reversing),
		reverses_entry=source.treasury_ledger_entry if reversing else None,
		remarks=source.cancellation_reason if reversing else source.description,
		verified_source=_VERIFIED_SOURCE_CALL,
	)


def record_bank_deposit_movement(
	deposit_name: str,
	*,
	canonical_ref: str | None = None,
	reversing: bool = False,
	remarks: str | None = None,
) -> Document:
	"""Append the verified confirmation or reversal movement for a persisted Bank Deposit."""
	source = frappe.db.get_value(
		"Bank Deposit",
		deposit_name,
		[
			"docstatus",
			"status",
			"bank_account",
			"deposit_date",
			"reference_no",
			"amount",
			"applied_amount",
			"refunded_amount",
			"currency_precision",
			"confirmed_treasury_mode",
			"enablement_cycle",
			"active_reference_key",
			"treasury_ledger_entry",
			"remarks",
			"cancellation_reason",
		],
		as_dict=True,
		for_update=True,
	)
	if not source or not source.bank_account:
		frappe.throw(_("Treasury movement does not match its source document."), frappe.PermissionError)

	quantum = Decimal(1).scaleb(-cint(source.currency_precision or 2))
	amt_dec = to_decimal(source.amount, quantum)
	if reversing:
		if (
			cint(source.docstatus) != 2
			or source.confirmed_treasury_mode != "Posted to Cycle"
			or not source.treasury_ledger_entry
			or to_decimal(source.applied_amount, quantum) != 0
			or to_decimal(source.refunded_amount, quantum) != 0
		):
			frappe.throw(_("Treasury movement does not match its source document."), frappe.PermissionError)
		eff_ref = None
		post_date = getdate(local_now())
		eff_remarks = remarks or source.cancellation_reason
	else:
		if (
			cint(source.docstatus) != 1
			or source.status != "Confirmed"
			or source.confirmed_treasury_mode != "Posted to Cycle"
			or not source.enablement_cycle
			or not source.active_reference_key
			or (canonical_ref and canonical_ref != source.active_reference_key)
		):
			frappe.throw(_("Treasury movement does not match its source document."), frappe.PermissionError)
		eff_ref = source.active_reference_key
		post_date = getdate(source.deposit_date)
		eff_remarks = remarks or source.remarks or _("Confirmed Bank Deposit {0}").format(source.reference_no)

	return _record_treasury_movement_internal(
		enablement_cycle=source.enablement_cycle,
		container_type="Bank Account",
		container_name=source.bank_account,
		movement_category="Collection",
		movement_type="Bank Deposit Confirmation Reversal" if reversing else "Bank Deposit Confirmation",
		amount=amt_dec,
		physical_delta=-amt_dec if reversing else amt_dec,
		posting_date=post_date,
		reference_doctype="Bank Deposit",
		reference_name=deposit_name,
		idempotency_key=f"BDEP-{'CANCEL' if reversing else 'CONFIRM'}:{deposit_name}",
		external_bank_credit_ref=eff_ref,
		is_reversal=int(reversing),
		reverses_entry=source.treasury_ledger_entry if reversing else None,
		remarks=eff_remarks,
		verified_source=_VERIFIED_SOURCE_CALL,
	)


def record_bank_deposit_refund_movement(
	refund_name: str,
	*,
	reversing: bool = False,
	remarks: str | None = None,
) -> Document:
	"""Append the verified refund outflow or erroneous-refund reversal for a persisted Bank Deposit Refund."""
	source = frappe.db.get_value(
		"Bank Deposit Refund",
		refund_name,
		[
			"docstatus",
			"status",
			"refund_execution_state",
			"bank_account",
			"refund_date",
			"amount",
			"currency_precision",
			"enablement_cycle",
			"treasury_ledger_entry",
			"reason",
			"cancellation_reason",
		],
		as_dict=True,
		for_update=True,
	)
	if not source or not source.bank_account:
		frappe.throw(_("Treasury movement does not match its source document."), frappe.PermissionError)

	quantum = Decimal(1).scaleb(-cint(source.currency_precision or 2))
	amt_dec = to_decimal(source.amount, quantum)
	if reversing:
		if (
			cint(source.docstatus) != 2
			or source.refund_execution_state != "Reversed"
			or not source.treasury_ledger_entry
		):
			frappe.throw(_("Treasury movement does not match its source document."), frappe.PermissionError)
		post_date = getdate(local_now())
		eff_remarks = remarks or source.cancellation_reason
		cycle_name = source.enablement_cycle
	else:
		if cint(source.docstatus) != 1 or source.refund_execution_state != "Executed":
			frappe.throw(_("Treasury movement does not match its source document."), frappe.PermissionError)
		post_date = getdate(source.refund_date)
		eff_remarks = remarks or source.reason
		cycle_name = source.enablement_cycle

	return _record_treasury_movement_internal(
		enablement_cycle=cycle_name,
		container_type="Bank Account",
		container_name=source.bank_account,
		movement_category="Refund",
		movement_type="Bank Deposit Refund Reversal" if reversing else "Bank Deposit Refund",
		amount=amt_dec,
		physical_delta=amt_dec if reversing else -amt_dec,
		posting_date=post_date,
		reference_doctype="Bank Deposit Refund",
		reference_name=refund_name,
		idempotency_key=f"BDR-{'CANCEL' if reversing else 'SUBMIT'}:{refund_name}",
		is_reversal=int(reversing),
		reverses_entry=source.treasury_ledger_entry if reversing else None,
		remarks=eff_remarks,
		verified_source=_VERIFIED_SOURCE_CALL,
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

	if movement_type == "Payment Receipt Cash":
		if container_type != "Collection Point" or reference_doctype != "Payment Receipt" or not cash_session:
			frappe.throw(_("Treasury movement does not match its source document."))
		source = frappe.db.get_value(
			"Payment Receipt",
			reference_name,
			["docstatus", "collection_point", "cash_session", "cash_portion_total", "cash_received_amount", "change_returned_amount"],
			as_dict=True,
			for_update=True,
		)
		return None, (
			lambda: bool(
				source
				and cint(source.docstatus) == 1
				and source.collection_point == container_name
				and source.cash_session == cash_session
				and to_decimal(source.cash_received_amount, quantum) == cash_received
				and to_decimal(source.change_returned_amount, quantum) == change_returned
				and to_decimal(source.cash_portion_total, quantum) == amount_dec
				and amount_dec > zero
				and phys_delta == amount_dec
				and verif_delta == zero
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

	if movement_type == "Receipt Cancellation Refund":
		if reference_doctype != "Payment Receipt":
			frappe.throw(_("Treasury movement does not match its source document."))
		if container_type == "Collection Point" and not cash_session:
			frappe.throw(_("A valid open Cash Session is required for Collection Point refunds."))
		source = frappe.db.get_value(
			"Payment Receipt",
			reference_name,
			["docstatus", "cash_portion_total", "cash_cancellation_disposition", "refund_source_type", "refund_source_name", "refund_cash_session"],
			as_dict=True,
			for_update=True,
		)
		return None, (
			lambda: bool(
				source
				and cint(source.docstatus) == 2
				and source.cash_cancellation_disposition == "Cash Refund"
				and source.refund_source_type == container_type and source.refund_source_name == container_name
				and (source.refund_cash_session or None) == (cash_session or None)
				and to_decimal(source.cash_portion_total, quantum) == amount_dec
				and amount_dec > zero
				and phys_delta == -amount_dec
				and verif_delta == zero
				and cust_delta == zero
				and surplus_delta == zero
				and cint(is_reversal) == 1
			)
		)

	if movement_type == "Historical Bank Receipt Refund":
		if container_type != "Bank Account" or reference_doctype != "Payment Receipt":
			frappe.throw(_("Treasury movement does not match its source document."))
		source = frappe.db.get_value(
			"Payment Receipt",
			reference_name,
			["docstatus", "is_historical_migrated", "legacy_accreditation_verified", "historical_bank_disposition", "refund_bank_account", "historical_refund_date"],
			as_dict=True,
			for_update=True,
		)
		return None, (
			lambda: bool(
				source
				and cint(source.docstatus) == 2
				and cint(source.is_historical_migrated) == 1
				and cint(source.legacy_accreditation_verified) == 1
				and source.historical_bank_disposition == "Bank Refund"
				and source.refund_bank_account == container_name
				and posting_date and getdate(source.historical_refund_date) == getdate(posting_date)
				and amount_dec > zero
				and phys_delta == -amount_dec
				and verif_delta == zero
				and cust_delta == zero
				and surplus_delta == zero
				and cint(is_reversal) == 1
			)
		)

	if movement_type in ("Subscriber Advance Refund", "Subscriber Advance Refund Reversal"):
		if reference_doctype != "Advance Operation":
			frappe.throw(_("Treasury movement does not match its source document."))
		expect_rev = movement_type == "Subscriber Advance Refund Reversal"
		if not expect_rev and container_type == "Collection Point" and not cash_session:
			frappe.throw(_("A valid open Cash Session is required for Collection Point refunds."))
		source = frappe.db.get_value(
			"Advance Operation",
			reference_name,
			["docstatus", "operation_type", "funding_source_type", "funding_source_name", "amount", "posting_date"],
			as_dict=True,
			for_update=True,
		)
		return None, (
			lambda: bool(
				source
				and cint(source.docstatus) == (2 if expect_rev else 1)
				and source.operation_type == "Refund"
				and (posting_date is None if expect_rev else getdate(posting_date) == getdate(source.posting_date))
				and source.funding_source_type == container_type
				and source.funding_source_name == container_name
				and to_decimal(source.amount, quantum) == amount_dec
				and amount_dec > zero
				and phys_delta == (amount_dec if expect_rev else -amount_dec)
				and verif_delta == zero
				and cust_delta == zero
				and surplus_delta == zero
				and bool(cint(is_reversal)) == expect_rev
				and (bool(reverses_entry) if expect_rev else not reverses_entry)
			)
		)

	frappe.throw(_("Treasury movement does not match its source document."), frappe.PermissionError)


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
	external_bank_credit_ref: str | None = None,
	receipt=None,
) -> Document:
	"""Only opening balances, session differences and owner-bound collection effects use this route."""
	if movement_type in ("Direct Expense", "Direct Expense Reversal") and container_type == "Collection Point":
		frappe.throw(_("Direct institutional expenses cannot be executed from a Collection Point."))
	prefix = {
		"Payment Receipt Cash": "PREC-CASH",
		"Receipt Cancellation Refund": "PREC-CANCEL-REF",
		"Historical Bank Receipt Refund": "PREC-HIST-BANK-REF",
		"Subscriber Advance Refund": "ADV-REFUND",
		"Subscriber Advance Refund Reversal": "ADV-REFUND-REV",
	}.get(movement_type)
	if reference_doctype == "Advance Operation":
		from qota.common.transactions import assert_execution_capability, canonical_payload_digest

		if not receipt or receipt.doctype != reference_doctype or receipt.name != reference_name:
			raise frappe.PermissionError
		cap = assert_execution_capability(
			receipt, operation="advance_refund", action="cancel" if is_reversal else "submit",
			start=True, consume=True,
		)
		if cap.payload_digest != canonical_payload_digest((idempotency_key, amount)):
			raise frappe.PermissionError
	if reference_doctype == "Payment Receipt":
		from qota.common.transactions import assert_execution_capability

		if not receipt or receipt.doctype != reference_doctype or receipt.name != reference_name:
			raise frappe.PermissionError
		action = "submit" if movement_type == "Payment Receipt Cash" else "cancel"
		cap = assert_execution_capability(receipt, action=action, operation=f"{action}_payment_receipt")
		cap.consume_effect("Treasury Ledger Entry", (
			movement_type, container_type, container_name, amount, physical_delta,
			cash_session, posting_date, cash_received, change_returned,
		))
		if enablement_cycle or (posting_date and movement_type != "Historical Bank Receipt Refund"):
			raise frappe.PermissionError
	if prefix:
		if (
			idempotency_key != f"{prefix}:{reference_name}" or line_key != "MAIN"
			or counterparty_type or counterparty_name or expense_hold_delta or external_bank_credit_ref
			or actor_user or posting_datetime
		):
			frappe.throw(_("Treasury movement does not match its source document."), frappe.PermissionError)
	elif reference_doctype not in ("Cash Session", "Treasury Opening Balance"):
		frappe.throw(_("Treasury movement does not match its source document."), frappe.PermissionError)
	return _record_treasury_movement_internal(
		container_type=container_type,
		container_name=container_name,
		movement_type=movement_type,
		amount=amount,
		physical_delta=physical_delta,
		reference_doctype=reference_doctype,
		reference_name=reference_name,
		idempotency_key=idempotency_key,
		enablement_cycle=enablement_cycle,
		movement_category=movement_category,
		posting_date=posting_date,
		posting_datetime=posting_datetime,
		verification_reserve_delta=verification_reserve_delta,
		custodial_reserve_delta=custodial_reserve_delta,
		surplus_reserve_delta=surplus_reserve_delta,
		expense_hold_delta=expense_hold_delta,
		transfer_reserve_delta=transfer_reserve_delta,
		cash_received=cash_received,
		change_returned=change_returned,
		cash_session=cash_session,
		counterparty_type=counterparty_type,
		counterparty_name=counterparty_name,
		line_key=line_key,
		is_reversal=is_reversal,
		reverses_entry=reverses_entry,
		actor_user=actor_user,
		remarks=remarks,
		external_bank_credit_ref=external_bank_credit_ref,
		verified_source=None,
	)


def _record_treasury_movement_internal(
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
	external_bank_credit_ref: str | None = None,
	verified_source=None,
) -> Document:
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

	lock_enablement_transition(shared=True)
	if not enablement_cycle:
		active_cyc = lock_active_enablement_cycle()
		if not active_cyc:
			frappe.throw(_("Treasury is currently disabled. No active Treasury Enablement Cycle exists."))
		enablement_cycle = active_cyc["name"]

	currency, precision, quantum = _cycle_precision(enablement_cycle, for_update=True)
	container = frappe.db.get_value(
		container_type, container_name, ["enabled"], as_dict=True, for_update=True
	)
	if not container:
		frappe.throw(_("Container name is required."))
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

	if reverses_entry:
		original = frappe.get_doc("Treasury Ledger Entry", reverses_entry, for_update=True)
		if (
			not cint(is_reversal) or original.is_reversal
			or any(original.get(k) != effect[k] for k in (
				"reference_doctype", "reference_name", "container_type", "container_name", "enablement_cycle",
			))
			or to_decimal(original.amount, quantum) != amount_dec
			or any(to_decimal(original.get(k), quantum) != -effect[k] for k in effect if k.endswith("_delta"))
		):
			frappe.throw(_("Treasury movement does not match its source document."), frappe.PermissionError)

	bound_source = SOURCE_BOUND_MOVEMENTS.get(movement_type)
	if movement_type in _TRANSFER_EFFECTS:
		existing_name = None

		def validator():
			_, physical_factor, reserve_factor = _TRANSFER_EFFECTS[movement_type]
			return (
				verified_source is _VERIFIED_SOURCE_CALL
				and reference_doctype == "Treasury Transfer"
				and amount_dec > zero
				and phys_delta == physical_factor * amount_dec
				and transfer_delta == reserve_factor * amount_dec
				and verif_delta == cust_delta == surplus_delta == exp_delta == zero
				and cash_rec_dec is None
				and change_ret_dec is None
				and not is_reversal
				and not reverses_entry
			)
	elif bound_source:
		existing_name = None

		def validator():
			return (
				verified_source is _VERIFIED_SOURCE_CALL
				and reference_doctype == bound_source[1]
				and amount_dec > zero
				and verif_delta == cust_delta == exp_delta == zero
				and transfer_delta == zero
			)
	elif verified_source is _VERIFIED_SOURCE_CALL and movement_type in (
		"Direct Income",
		"Direct Income Reversal",
		"Direct Expense",
		"Direct Expense Reversal",
		"Bank Deposit Confirmation",
		"Bank Deposit Confirmation Reversal",
		"Bank Deposit Refund",
		"Bank Deposit Refund Reversal",
		"POS Settlement Credit",
		"POS Settlement Credit Reversal",
		"POS Reversal Bank Debit",
		"POS Reversal Bank Debit Reversal",
	):
		existing_name = None

		def validator():
			return (
				amount_dec > zero
				and verif_delta == cust_delta == surplus_delta == exp_delta == transfer_delta == zero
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
	if movement_type == "Opening Balance":
		validate_effective_time(active, post_date, effective_at=post_dt)
	else:
		# Opening count differences are posted before the session receives opened_at.
		opening_count = movement_type in ("Opening Cash Shortage", "Opening Cash Surplus")
		validate_movement_time(
			active, container_type, container_name, post_date, effective_at=post_dt,
			session=None if opening_count else cash_session,
		)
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
	entry.bank_account = container_name if container_type == "Bank Account" else None
	if external_bank_credit_ref:
		entry.external_bank_credit_key = _allocate_external_bank_credit_key(external_bank_credit_ref)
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
	# Advance the container cursor via its owner's CAS operation under the already-held container lock.
	prev_head = before.get("ledger_head")
	if container_type == "Collection Point":
		advance_collection_point_ledger_head(container_name, prev_head, entry.name)
	elif container_type == "Treasury Account":
		advance_treasury_account_ledger_head(container_name, prev_head, entry.name)
	elif container_type == "Bank Account":
		advance_bank_account_ledger_head(container_name, prev_head, entry.name)
	return entry


def _allocate_external_bank_credit_key(canonical_ref_key: str) -> str:
	"""Allocate an immutable generation-suffixed unique external bank credit key (#G1..#GN).

	Never mutates or clears keys on historical Treasury Ledger Entries. Authorizes generation
	N+1 only when every prior generation has a verified linked reversal entry in TLE.
	"""
	base = (canonical_ref_key or "").strip()
	if not base:
		frappe.throw(_("Canonical bank reference key is required."))
	prefix = f"{base}#G"
	prior_rows = frappe.db.sql(
		"""
		SELECT name, external_bank_credit_key
		FROM `tabTreasury Ledger Entry`
		WHERE external_bank_credit_key LIKE %s
		ORDER BY creation ASC, name ASC
		FOR UPDATE
		""",
		(f"{prefix}%",),
		as_dict=True,
	)
	max_gen = 0
	for row in prior_rows:
		key = row.external_bank_credit_key or ""
		if not key.startswith(prefix):
			continue
		suffix = key[len(prefix):]
		if not suffix.isdigit():
			continue
		gen = int(suffix)
		if gen > max_gen:
			max_gen = gen
		rev = frappe.db.sql(
			"""
			SELECT name
			FROM `tabTreasury Ledger Entry`
			WHERE is_reversal = 1
			  AND reverses_entry = %s
			LIMIT 1
			""",
			(row.name,),
		)
		if not rev:
			frappe.throw(
				_(
					"Bank statement reference is already recognized in active Treasury Ledger Entry {0}."
				).format(row.name)
			)
	return f"{prefix}{max_gen + 1}"


def on_treasury_transition_validation(doc, method=None, *, active_cycle_name=None, seal):
	reserves = frappe.db.sql(
		"""
		SELECT
			container_type,
			container_name,
			COALESCE(SUM(verification_reserve_delta), 0) AS verif,
			COALESCE(SUM(custodial_reserve_delta), 0) AS cust,
			COALESCE(SUM(surplus_reserve_delta), 0) AS surplus,
			COALESCE(SUM(expense_hold_delta), 0) AS exp_hold,
			COALESCE(SUM(transfer_reserve_delta), 0) AS transfer_hold
		FROM `tabTreasury Ledger Entry`
		WHERE enablement_cycle = %s
		GROUP BY container_type, container_name
		LOCK IN SHARE MODE
		""",
		(active_cycle_name,),
		as_dict=True,
	)
	count = sum(
		any(row[key] > 0 for key in ("verif", "cust", "surplus", "exp_hold", "transfer_hold"))
		for row in reserves
	)
	reason = _("Destinations with outstanding reserves ({0})").format(count)
	seal.record("Treasury Ledger Entry", ok=not count, reason=reason)


def on_container_disable_validation(doc, method=None) -> None:
	"""Veto disabling a Treasury Account or Bank Account while active reserves exist in the current cycle."""
	active_cycle = lock_active_enablement_cycle("SHARE")
	if not active_cycle:
		return
	balances = get_container_balances(doc.doctype, doc.name, active_cycle["name"], for_update=True)
	if balances["encumbered_balance"] > 0:
		frappe.throw(
			_("Cannot disable {0} {1} while active reserves exist in the current cycle.").format(
				_(doc.doctype), doc.name
			)
		)


def on_bank_account_trash(doc, method=None) -> None:
	"""Veto deleting a Bank Account referenced by any Treasury Ledger Entry."""
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabTreasury Ledger Entry`
		WHERE container_type = 'Bank Account' AND container_name = %s
		LIMIT 1 LOCK IN SHARE MODE
		""",
		(doc.name,),
	)
	if rows:
		frappe.throw(
			_("Cannot delete Bank Account {0} because it is referenced by Treasury Ledger Entry {1}.").format(
				doc.name, rows[0][0]
			)
		)


def on_collection_point_trash(doc, method=None) -> None:
	"""Veto deleting a Collection Point referenced by any Treasury Ledger Entry."""
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabTreasury Ledger Entry`
		WHERE container_type = 'Collection Point' AND container_name = %s
		LIMIT 1 LOCK IN SHARE MODE
		""",
		(doc.name,),
	)
	if rows:
		frappe.throw(
			_("Cannot delete Collection Point {0} because it is referenced by Treasury Ledger Entry {1}.").format(
				doc.name, rows[0][0]
			)
		)


def summarize_session_cash_movements(session_name: str, quantum: Decimal) -> dict[str, str]:
	"""Owner projection of physical cash movements posted under a Cash Session."""
	zero = Decimal("0").quantize(quantum)
	tle_rows = frappe.db.sql(
		"""
		SELECT physical_delta, movement_type
		FROM `tabTreasury Ledger Entry`
		WHERE cash_session = %s
			AND movement_category != 'Session Difference'
		LOCK IN SHARE MODE
		""",
		(session_name,),
		as_dict=True,
	)
	inflows = zero
	outflows = zero
	detail_by_movement = {
		"Transfer In": "transfer_inflows",
		"Transfer Out": "transfer_outflows",
		"Fund Advance Disbursement": "fund_advance_disbursements",
		"Fund Advance Reversal": "fund_advance_reversals",
		"Fund Settlement Return": "fund_settlement_returns",
		"Fund Settlement Return Reversal": "fund_settlement_return_reversals",
	}
	movement_totals = dict.fromkeys(detail_by_movement.values(), zero)
	for row in tle_rows:
		delta = to_decimal(row["physical_delta"], quantum)
		if delta > zero:
			inflows = (inflows + delta).quantize(quantum)
		elif delta < zero:
			outflows = (outflows + abs(delta)).quantize(quantum)
		if detail := detail_by_movement.get(row.movement_type):
			movement_totals[detail] += -delta if row.movement_type == "Transfer Out" else delta
	return {
		"cash_inflows": str(inflows),
		"cash_outflows": str(outflows),
		**{key: str(value) for key, value in movement_totals.items()},
	}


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

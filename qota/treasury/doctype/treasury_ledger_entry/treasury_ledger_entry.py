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

from qota.common.dates import format_period_mm_yyyy, local_now, local_today
from qota.common.money import to_decimal
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import (
	get_active_enablement_cycle,
)
from qota.treasury.locks import lock_active_enablement_cycle
from qota.treasury.naming import next_treasury_document_name
from qota.treasury.permissions import (
	has_account_capability,
	is_auditor,
	is_treasury_supervisor,
)

_LEDGER_INSERT_AUTH = object()

ALLOWED_CONTAINER_TYPES: tuple[str, ...] = ("Collection Point", "Treasury Account")

ACTIVE_MOVEMENT_CATEGORIES: dict[str, str] = {
	"Opening Balance": "Opening Balance",
	"Opening Cash Shortage": "Session Difference",
	"Opening Cash Surplus": "Session Difference",
	"Closing Cash Shortage": "Session Difference",
	"Closing Cash Surplus": "Session Difference",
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
	"""Hook point for future Treasury Period Lock enforcement."""
	if not frappe.db.exists("DocType", "Treasury Period Lock"):
		return
	target_date = getdate(posting_date)
	locks = frappe.db.sql(
		"""
		SELECT name, from_date, to_date
		FROM `tabTreasury Period Lock`
		WHERE status = 'Active'
			AND from_date <= %s
			AND to_date >= %s
		ORDER BY name ASC
		LIMIT 1
		""",
		(target_date, target_date),
		as_dict=True,
	)
	if locks:
		lock = locks[0]
		frappe.throw(
			_("Posting date {0} falls within active Treasury Period Lock {1} ({2} to {3}).").format(
				target_date, lock["name"], lock["from_date"], lock["to_date"]
			)
		)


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
		if type(entry_count) is not int or entry_count < 1 or not isinstance(reserves, list) or len(reserves) != 4:
			raise ValueError
		reserves = tuple(Decimal(str(value)) for value in reserves)
		physical = Decimal(str(head.physical_balance_after))
		encumbered = Decimal(str(head.encumbered_balance_after))
		if (
			(head.currency, head.currency_precision) != (currency, precision)
			or any(not value.is_finite() or value < 0 or value % quantum for value in (*reserves, physical, encumbered))
			or sum(reserves) != encumbered
		):
			raise ValueError
		return physical.quantize(quantum), reserves, entry_count
	except (InvalidOperation, KeyError, TypeError, ValueError):
		frappe.throw(_("Treasury ledger head {0} has invalid balance components.").format(head_name))


def get_container_balances(
	container_type: str,
	container_name: str,
	enablement_cycle: str,
	for_update: bool = False,
) -> dict:
	"""Compute exact Decimal physical, encumbered, effective reserved, impaired, and available balances."""
	if container_type not in ALLOWED_CONTAINER_TYPES:
		frappe.throw(_("Invalid container type: {0}.").format(container_type))
	if not container_name:
		frappe.throw(_("Container name is required."))
	if not enablement_cycle:
		frappe.throw(_("Enablement cycle is required."))

	head = None
	head_name = None
	if for_update:
		head_name = frappe.db.get_value(container_type, container_name, "ledger_head", for_update=True)
	currency, precision, quantum = _cycle_precision(enablement_cycle, for_update=for_update)
	zero = Decimal("0").quantize(quantum)

	if head_name:
		head = frappe.db.get_value(
			"Treasury Ledger Entry", head_name,
			["enablement_cycle", "container_type", "container_name", "currency", "currency_precision",
			 "physical_balance_after", "encumbered_balance_after", "balance_components"],
			as_dict=True, for_update=True,
		)
		if not head or (head.container_type, head.container_name) != (container_type, container_name):
			frappe.throw(_("Treasury ledger head {0} does not belong to this container.").format(head_name))

	if head and head.enablement_cycle == enablement_cycle:
		physical, (verif, cust, surplus, exp_hold), entry_count = _read_head_balances(
			head, head_name, currency, precision, quantum
		)
		has_opening = True
	else:
		# Immutable history without a head predates the cursor. All new appends
		# publish their head atomically under the container row lock.
		rows = frappe.db.sql(
			"""
			SELECT movement_type, physical_delta, verification_reserve_delta,
				custodial_reserve_delta, surplus_reserve_delta, expense_hold_delta
			FROM `tabTreasury Ledger Entry`
			WHERE enablement_cycle = %s AND container_type = %s AND container_name = %s
			""",
			(enablement_cycle, container_type, container_name),
			as_dict=True,
		)
		physical, verif, cust, surplus, exp_hold = (
			sum((to_decimal(row[field], quantum) for row in rows), start=zero)
			for field in (
				"physical_delta", "verification_reserve_delta", "custodial_reserve_delta",
				"surplus_reserve_delta", "expense_hold_delta",
			)
		)
		has_opening = any(row["movement_type"] == "Opening Balance" for row in rows)
		entry_count = len(rows)

	encumbered = (verif + cust + surplus + exp_hold).quantize(quantum)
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
		"encumbered_balance": encumbered,
		"effective_reserved": effective_reserved,
		"impaired_reserve": impaired_reserve,
		"available_balance": available,
		"has_opening_balance": has_opening,
		"entry_count": entry_count,
	}


def record_treasury_movement(
	*,
	enablement_cycle: str,
	container_type: str,
	container_name: str,
	movement_category: str,
	movement_type: str,
	amount,
	physical_delta,
	reference_doctype: str,
	reference_name: str,
	idempotency_key: str,
	posting_date=None,
	posting_datetime=None,
	verification_reserve_delta=0,
	custodial_reserve_delta=0,
	surplus_reserve_delta=0,
	expense_hold_delta=0,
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
	if movement_category != expected_category:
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

	# Active movement types have one opening or one difference for each session stage.
	# Lock the existing container and source by their primary keys, never gaps
	# for missing ledger keys on another container.
	container = frappe.db.get_value(container_type, container_name, ["enabled"], as_dict=True, for_update=True)
	if not container:
		frappe.throw(_("Container name is required."))
	is_opening = movement_type == "Opening Balance"
	origin_stage = "Opening" if movement_type.startswith("Opening") else "Closing"
	if is_opening:
		if reference_doctype != "Treasury Opening Balance":
			frappe.throw(_("Treasury movement does not match its source document."))
		source = frappe.db.get_value(
			reference_doctype, reference_name,
			["docstatus", "enablement_cycle", "target_type", "target_name", "opening_amount",
			 "posting_date", "treasury_ledger_entry"],
			as_dict=True, for_update=True,
		)
		canonical_key = f"TOB:{enablement_cycle}:{container_type}:{container_name}"
		expected_line = "MAIN"
		existing_name = source and source.treasury_ledger_entry
	else:
		if reference_doctype != "Cash Session":
			frappe.throw(_("Treasury movement does not match its source document."))
		stage = origin_stage.lower()
		source = frappe.db.get_value(
			reference_doctype, reference_name,
			["docstatus", "enablement_cycle", "collection_point", "status",
			 f"{stage}_difference", f"{stage}_ledger_entry"],
			as_dict=True, for_update=True,
		)
		canonical_key = f"CSES-{'OPEN' if origin_stage == 'Opening' else 'CLOSE'}:{reference_name}"
		expected_line = f"{origin_stage.upper()}_DIFFERENCE"
		existing_name = source and source.get(f"{stage}_ledger_entry")

	currency, precision, quantum = _cycle_precision(enablement_cycle, for_update=True)
	zero = Decimal("0").quantize(quantum)
	def exact_amount(value):
		try:
			amount = Decimal(str(value)) if value not in (None, "") else zero
			if amount.is_finite() and amount % quantum == 0:
				return amount.quantize(quantum)
		except (InvalidOperation, ValueError):
			pass
		frappe.throw(_("Treasury movement does not match its source document."))

	amount_dec, phys_delta, verif_delta, cust_delta, surplus_delta, exp_delta = (
		exact_amount(value) for value in
		(amount, physical_delta, verification_reserve_delta, custodial_reserve_delta,
		 surplus_reserve_delta, expense_hold_delta)
	)
	line_key = (line_key or "MAIN").strip() or "MAIN"
	effect = {
		"enablement_cycle": enablement_cycle, "container_type": container_type,
		"container_name": container_name, "movement_type": movement_type,
		"movement_category": movement_category, "currency": currency, "currency_precision": precision,
		"reference_doctype": reference_doctype, "reference_name": reference_name,
		"amount": amount_dec, "physical_delta": phys_delta, "verification_reserve_delta": verif_delta,
		"custodial_reserve_delta": cust_delta, "surplus_reserve_delta": surplus_delta,
		"expense_hold_delta": exp_delta, "cash_session": cash_session or None,
		"counterparty_type": counterparty_type or None, "counterparty_name": counterparty_name or None,
		"cash_received": exact_amount(cash_received) if cash_received is not None else None,
		"change_returned": exact_amount(change_returned) if change_returned is not None else None,
		"line_key": line_key, "is_reversal": cint(is_reversal), "reverses_entry": reverses_entry or None,
	}
	if idempotency_key != canonical_key:
		frappe.throw(_("Idempotency key collision detected for Treasury Ledger Entry ({0}).").format(idempotency_key))

	if not existing_name:
		# Includes a replay before the coordinator links the entry in this transaction.
		existing_name = frappe.db.get_value("Treasury Ledger Entry", {"idempotency_key": idempotency_key})
	if existing_name:
		existing = frappe.get_doc("Treasury Ledger Entry", existing_name, for_update=True)
		def same_value(field, value):
			stored = existing.get(field)
			if isinstance(value, Decimal):
				return stored is not None and to_decimal(stored, quantum) == value
			return (stored or None) == value if value is None else stored == value

		if (
			existing.idempotency_key == idempotency_key
			and (posting_date is None or getdate(existing.posting_date) == getdate(posting_date))
			and all(same_value(field, value) for field, value in effect.items())
		):
			return existing
		frappe.throw(_("Idempotency key collision detected for Treasury Ledger Entry ({0}).").format(idempotency_key))

	active = lock_active_enablement_cycle()
	if not active or active["name"] != enablement_cycle:
		frappe.throw(_("Treasury Enablement Cycle {0} is not Active.").format(enablement_cycle))
	if not source or cint(source.docstatus) != 1 or source.enablement_cycle != enablement_cycle:
		frappe.throw(_("Treasury movement does not match its source document."))

	is_surplus = movement_type.endswith("Surplus")
	if is_opening:
		matches_source = (
			source.target_type == container_type and source.target_name == container_name
			and to_decimal(source.opening_amount, quantum) == amount_dec and not cash_session
		)
	else:
		matches_source = (
			container_type == "Collection Point" and source.collection_point == container_name
			and cash_session == reference_name and source.status == ("Draft" if origin_stage == "Opening" else "Open")
			and to_decimal(source.get(f"{stage}_difference"), quantum) == phys_delta
		)
	if (
		not matches_source or line_key != expected_line
		or phys_delta != (amount_dec if is_opening or is_surplus else -amount_dec)
		or amount_dec < zero or (not is_opening and amount_dec == zero)
		or surplus_delta != (amount_dec if is_surplus else zero)
		or any(delta != zero for delta in (verif_delta, cust_delta, exp_delta))
		or counterparty_type or counterparty_name or cash_received is not None or change_returned is not None
		or is_reversal or reverses_entry
	):
		frappe.throw(_("Treasury movement does not match its source document."))

	post_dt = get_datetime(posting_datetime) if posting_datetime else local_now()
	post_date = getdate(posting_date) if posting_date else getdate(post_dt)
	if is_opening and post_date != getdate(source.posting_date):
		frappe.throw(_("Treasury movement does not match its source document."))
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

	physical_after = (before["physical_balance"] + phys_delta).quantize(quantum)
	verif_after = (before["verification_reserved"] + verif_delta).quantize(quantum)
	cust_after = (before["custodial_reserved"] + cust_delta).quantize(quantum)
	surplus_after = (before["surplus_reserved"] + surplus_delta).quantize(quantum)
	exp_after = (before["expense_held"] + exp_delta).quantize(quantum)

	if physical_after < zero:
		frappe.throw(
			_("Movement would result in a negative physical balance ({0}) for {1} {2}.").format(
				physical_after, container_type, container_name
			)
		)
	if any(val < zero for val in (verif_after, cust_after, surplus_after, exp_after)):
		frappe.throw(
			_("Movement would result in a negative reserve balance for {0} {1}.").format(
				container_type, container_name
			)
		)

	encumbered_after = (verif_after + cust_after + surplus_after + exp_after).quantize(quantum)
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
	entry.available_delta = available_delta
	entry.physical_balance_after = physical_after
	entry.encumbered_balance_after = encumbered_after
	entry.effective_reserved_after = effective_reserved_after
	entry.impaired_reserve_after = impaired_reserve_after
	entry.available_balance_after = available_after
	entry.cash_received = effect["cash_received"]
	entry.change_returned = effect["change_returned"]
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

	entry.balance_components = json.dumps({
		"entry_count": before["entry_count"] + 1,
		"reserves": [str(value) for value in (verif_after, cust_after, surplus_after, exp_after)],
	})
	entry.flags.ledger_insert_auth = _LEDGER_INSERT_AUTH
	try:
		entry.insert(ignore_permissions=True)
	finally:
		entry.flags.pop("ledger_insert_auth", None)
		entry.flags.pop("ignore_permissions", None)
	# Publish the cursor under the same container lock as the append. A
	# document save would rewrite the container configuration and children.
	frappe.db.set_value(container_type, container_name, "ledger_head", entry.name, update_modified=False)
	return entry


@frappe.whitelist(methods=["GET"])
def get_authorized_container_balances(
	container_type: str,
	container_name: str,
	enablement_cycle: str | None = None,
) -> dict:
	"""Return container balances after enforcing authentication, DocType read, and container authorization."""
	user = (getattr(frappe.session, "user", None) or "").strip()
	if not user or user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)

	frappe.has_permission("Treasury Ledger Entry", "read", throw=True)

	container_type = (container_type or "").strip()
	container_name = (container_name or "").strip()
	if container_type not in ALLOWED_CONTAINER_TYPES or not container_name:
		frappe.throw(_("Valid container_type and container_name are required."))

	if not is_auditor(user):
		if container_type == "Collection Point":
			if not is_treasury_supervisor(user):
				frappe.throw(
					_("Only Treasury supervisors or Auditors can read Collection Point balances."),
					frappe.PermissionError,
				)
		elif container_type == "Treasury Account":
			if not has_account_capability(container_name, "can_view", user=user):
				frappe.throw(
					_("User {0} does not have permission (can_view) on Treasury Account {1}.").format(
						user, container_name
					),
					frappe.PermissionError,
				)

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

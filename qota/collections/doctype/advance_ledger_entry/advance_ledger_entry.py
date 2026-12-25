# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Immutable FIFO ledger for both available balance types on a Service Contract."""

from __future__ import annotations

import json
import re
from contextlib import closing
from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, get_datetime, getdate

from qota.common.home import read_rows
from qota.common.naming import next_document_name
from qota.common.dates import format_period_mm_yyyy, local_now
from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.common.money import to_decimal
from qota.service_management.doctype.service_contract.service_contract import lock_service_contracts


ALLOWED_ADVANCE_CONCEPTS = (
	"Monthly Fee",
	"Connection Fee",
	"Reconnection Fee",
	"Service Fine",
	"Surcharge",
	"Refinancing Installment",
	"Payment Difference",
	"Regularization Adjustment",
	"Historical Debt",
)
MONTHLY_ADVANCE = "Monthly Advance"
AVAILABLE_CREDIT = "Available Credit"
BALANCE_TYPES = (MONTHLY_ADVANCE, AVAILABLE_CREDIT)

AVAILABLE_CREDIT_ORIGINS = {
	"Billing Regularization Credit": "Billing Regularization",
	"Late Fee Credit": "Billing Regularization",
	"Receipt Overpayment Adjustment": "Payment Receipt Adjustment",
	"Receipt Cancellation Credit": "Payment Receipt",
	"Conversion In": "Advance Operation",
	"Transfer In": "Advance Operation",
}

CREDIT_MOVEMENT_TYPES: tuple[str, ...] = (
	"Receipt Deposit",
	"Surplus Retained",
	"Receipt Overpayment Adjustment",
	"Receipt Cancellation Credit",
	"Transfer In",
	"Conversion In",
	"Billing Regularization Credit",
	"Late Fee Credit",
)

DEBIT_MOVEMENT_TYPES: tuple[str, ...] = (
	"Automatic Application",
	"Manual Application",
	"Credit Application",
	"Conversion Out",
	"Transfer Out",
	"Refund",
	"Renunciation",
)

AUTHORIZED_DESTINATIONS: tuple[str, ...] = (
	"Monthly Fee Only",
	"Selected Concepts",
	"Any Authorized Concept",
)

_PERIOD_PATTERN = re.compile(r"^(0[1-9]|1[0-2])-\d{4}$")

_IMMUTABLE_ADVANCE_FIELDS: tuple[str, ...] = (
	"service_contract",
	"subscriber",
	"entry_kind",
	"balance_type",
	"movement_type",
	"posting_datetime",
	"posting_date",
	"period",
	"amount",
	"pool_balance_after",
	"authorized_destination",
	"eligible_concepts_json",
	"eligible_concepts_summary",
	"estimated_periods_summary",
	"source_credit_entry",
	"origin_item",
	"reverses_entry",
	"origin_payment_receipt",
	"debt_ledger_entry",
	"counterparty_contract",
	"reference_doctype",
	"reference_name",
	"actor_user",
	"reason",
	"cash_refund_prohibited",
)


def on_doctype_update():
	frappe.db.add_index(
		"Advance Ledger Entry",
		["service_contract", "entry_kind", "is_reversed", "posting_datetime", "name"],
		"advance_contract_fifo",
	)


def _normalize_concepts(
	authorized_destination: str,
	eligible_concepts: list[str] | tuple[str, ...] | set[str] | None,
) -> tuple[str, str]:
	"""Validate and normalize authorized destination and concept list."""
	if authorized_destination not in AUTHORIZED_DESTINATIONS:
		frappe.throw(_("Invalid authorized destination '{0}'.").format(authorized_destination))

	if authorized_destination == "Monthly Fee Only":
		concepts = ["Monthly Fee"]
	elif authorized_destination == "Any Authorized Concept":
		concepts = list(ALLOWED_ADVANCE_CONCEPTS)
	else:
		raw = list(eligible_concepts or [])
		if not raw:
			frappe.throw(_("Selected Concepts requires at least one eligible obligation concept."))
		cleaned: list[str] = []
		seen: set[str] = set()
		for item in raw:
			concept = (item or "").strip()
			if concept not in ALLOWED_ADVANCE_CONCEPTS:
				frappe.throw(_("Obligation concept '{0}' is not allowed for contract advances.").format(concept))
			if concept not in seen:
				cleaned.append(concept)
				seen.add(concept)
		concepts = sorted(cleaned, key=lambda c: ALLOWED_ADVANCE_CONCEPTS.index(c))

	return json.dumps(concepts), ", ".join(concepts)


def _normalize_estimated_periods(estimated_periods: list[str] | tuple[str, ...] | None) -> str:
	"""Validate and chronologically sort informational MM-YYYY estimated periods."""
	if not estimated_periods:
		return ""
	unique: set[str] = set()
	for raw in estimated_periods:
		val = (raw or "").strip()
		if not val:
			continue
		if not _PERIOD_PATTERN.match(val):
			frappe.throw(_("Estimated period '{0}' must follow MM-YYYY format.").format(val))
		unique.add(val)
	ordered = sorted(unique, key=lambda p: (int(p.split("-")[1]), int(p.split("-")[0])))
	return ", ".join(ordered)


def _parse_lot_concepts(lot: dict) -> set[str]:
	dest = lot.get("authorized_destination") or "Monthly Fee Only"
	if dest == "Monthly Fee Only":
		return {"Monthly Fee"}
	if dest == "Any Authorized Concept":
		return set(ALLOWED_ADVANCE_CONCEPTS)
	raw_json = lot.get("eligible_concepts_json") or "[]"
	try:
		parsed = json.loads(raw_json)
	except (TypeError, ValueError):
		return set()
	return {c for c in parsed if c in ALLOWED_ADVANCE_CONCEPTS}


def _current_credit_names(service_contract: str) -> list[str]:
	"""Discover committed and transaction-local lots under the contract mutex.

	A locking range scan can lock the same empty FIFO gap for unrelated contracts.
	An ordinary scan alone may predate the contract lock under REPEATABLE READ.
	Use a fresh read on the same server for identities only, including commits
	made while we waited. The caller locks and prices the rows on its own connection.
	"""
	lock_service_contracts([service_contract])
	query = """
		SELECT name FROM `tabAdvance Ledger Entry` FORCE INDEX (advance_contract_fifo)
		WHERE service_contract = %s AND entry_kind = 'Credit'
		  AND is_reversed = 0 AND remaining_amount > 0
	"""
	names = set(frappe.db.sql(query, (service_contract,), pluck=True))
	with closing(frappe.db.get_connection()) as reader, closing(reader.cursor()) as cursor:
		cursor.execute(query, (service_contract,))
		names.update(row[0] for row in cursor.fetchall())
	return sorted(names)


def _query_pool_balance_locked(service_contract: str, quantum: Decimal) -> Decimal:
	rows = get_eligible_credit_lots(service_contract, balance_type=None, lock=True)
	zero = Decimal("0").quantize(quantum)
	return sum((to_decimal(r.remaining_amount, quantum) for r in rows), zero).quantize(quantum)


class AdvanceLedgerEntry(Document):
	"""Append-only FIFO contract advance ledger entry."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		actor_user: DF.Link
		amount: DF.Currency
		authorized_destination: DF.Literal[
			"Monthly Fee Only", "Selected Concepts", "Any Authorized Concept"
		]
		counterparty_contract: DF.Link | None
		debt_ledger_entry: DF.Link | None
		eligible_concepts_json: DF.SmallText | None
		eligible_concepts_summary: DF.Data | None
		entry_kind: DF.Literal["Credit", "Debit"]
		estimated_periods_summary: DF.Data | None
		is_reversed: DF.Check
		movement_type: DF.Literal[
			"Receipt Deposit",
			"Surplus Retained",
			"Receipt Overpayment Adjustment",
			"Automatic Application",
			"Manual Application",
			"Transfer Out",
			"Transfer In",
			"Refund",
			"Renunciation",
			"Reversal",
		]
		origin_payment_receipt: DF.Link | None
		period: DF.Data | None
		pool_balance_after: DF.Currency
		posting_date: DF.Date
		posting_datetime: DF.Datetime
		reason: DF.SmallText | None
		reference_doctype: DF.Link
		reference_name: DF.DynamicLink
		remaining_amount: DF.Currency
		service_contract: DF.Link
		source_credit_entry: DF.Link | None
		subscriber: DF.Link | None
	# end: auto-generated types

	def autoname(self) -> None:
		self.name = next_document_name(self)

	def validate(self) -> None:
		if not self.flags.get("_authorized_advance_write"):
			frappe.throw(
				_("Advance Ledger Entries can only be created or updated through authorized advance operations.")
			)

		quantum, _prec = get_currency_quantum()
		zero = Decimal("0").quantize(quantum)

		if not self.service_contract:
			frappe.throw(_("Service Contract is required for Advance Ledger Entry."))
		if not self.subscriber:
			self.subscriber = frappe.db.get_value("Service Contract", self.service_contract, "subscriber")
		if not self.reference_doctype or not self.reference_name:
			frappe.throw(_("Reference Doctype and Reference Name are required for Advance Ledger Entry."))
		if not self.actor_user:
			self.actor_user = frappe.session.user

		posting_dt = get_datetime(self.posting_datetime) if self.posting_datetime else local_now()
		self.posting_datetime = posting_dt
		self.posting_date = getdate(self.posting_date or posting_dt)
		self.period = format_period_mm_yyyy(self.posting_date)

		amount_dec = to_decimal(self.amount, quantum)
		if amount_dec < quantum:
			frappe.throw(_("Advance Ledger Entry amount must be greater than zero."))
		self.amount = float(amount_dec)

		remaining_dec = to_decimal(self.remaining_amount, quantum)
		if remaining_dec < zero:
			frappe.throw(_("Advance Ledger Entry remaining amount cannot be negative."))
		if self.entry_kind == "Debit" and remaining_dec != zero:
			frappe.throw(_("Debit Advance Ledger Entries must have zero remaining amount."))
		if self.entry_kind == "Credit" and remaining_dec > amount_dec:
			frappe.throw(_("Remaining amount cannot exceed original credit amount."))
		if self.movement_type == "Reversal" and remaining_dec != zero:
			frappe.throw(_("Reversal Advance Ledger Entries must have zero remaining amount."))
		self.remaining_amount = float(remaining_dec)

		pool_after_dec = to_decimal(self.pool_balance_after, quantum)
		if pool_after_dec < zero:
			frappe.throw(_("Contract advance pool balance cannot be negative."))
		self.pool_balance_after = float(pool_after_dec)

		if self.is_new():
			self._validate_new_entry()
		else:
			self._validate_immutability(quantum)

	def _validate_new_entry(self) -> None:
		if self.balance_type not in (*BALANCE_TYPES, None, ""):
			frappe.throw(_("Invalid available balance type."))
		if self.entry_kind == "Credit":
			if self.movement_type not in CREDIT_MOVEMENT_TYPES and self.movement_type != "Reversal":
				frappe.throw(_("Invalid movement type '{0}' for Credit entry.").format(self.movement_type))
			if self.movement_type == "Reversal" and not self.source_credit_entry:
				frappe.throw(_("Reversal Credit entry requires source_credit_entry."))
		elif self.entry_kind == "Debit":
			if self.movement_type not in DEBIT_MOVEMENT_TYPES and self.movement_type != "Reversal":
				frappe.throw(_("Invalid movement type '{0}' for Debit entry.").format(self.movement_type))
			if not self.source_credit_entry:
				frappe.throw(_("Debit Advance Ledger Entry requires source_credit_entry."))
		else:
			frappe.throw(_("Entry Kind must be Credit or Debit."))

		dest = self.authorized_destination or "Monthly Fee Only"
		self.authorized_destination = dest
		if self.entry_kind == "Credit" and self.movement_type != "Reversal":
			raw_concepts = None
			if self.eligible_concepts_json:
				try:
					raw_concepts = json.loads(self.eligible_concepts_json)
				except (TypeError, ValueError):
					frappe.throw(_("Invalid eligible_concepts_json payload."))
			concepts_json, concepts_summary = _normalize_concepts(dest, raw_concepts)
			self.eligible_concepts_json = concepts_json
			self.eligible_concepts_summary = concepts_summary

	def _validate_immutability(self, quantum: Decimal) -> None:
		previous = frappe.get_doc("Advance Ledger Entry", self.name, for_update=True)
		for field in _IMMUTABLE_ADVANCE_FIELDS:
			prev_val = previous.get(field)
			curr_val = self.get(field)
			if field in ("amount", "pool_balance_after"):
				if to_decimal(prev_val, quantum) != to_decimal(curr_val, quantum):
					frappe.throw(_("Advance Ledger Entry field '{0}' is immutable.").format(field))
			elif field == "posting_datetime":
				if get_datetime(prev_val) != get_datetime(curr_val):
					frappe.throw(_("Advance Ledger Entry field '{0}' is immutable.").format(field))
			elif field == "posting_date":
				if getdate(prev_val) != getdate(curr_val):
					frappe.throw(_("Advance Ledger Entry field '{0}' is immutable.").format(field))
			elif (prev_val or "") != (curr_val or ""):
				frappe.throw(_("Advance Ledger Entry field '{0}' is immutable.").format(field))

		if previous.entry_kind == "Debit" and to_decimal(self.remaining_amount, quantum) != Decimal("0").quantize(quantum):
			frappe.throw(_("Debit Advance Ledger Entry remaining_amount cannot be modified."))

	def on_trash(self) -> None:
		frappe.throw(_("Advance Ledger Entries are immutable financial records and cannot be deleted."))

	def before_rename(self, olddn, newdn, merge=False) -> None:
		frappe.throw(_("Advance Ledger Entries are immutable financial records and cannot be renamed."))

	def on_cancel(self) -> None:
		frappe.throw(_("Advance Ledger Entries cannot be cancelled directly. Use authorized reversal."))


def record_advance_credit(
	service_contract: str,
	amount: Decimal | float | int | str,
	movement_type: str,
	reference_doctype: str,
	reference_name: str,
	*,
	authorized_destination: str = "Monthly Fee Only",
	eligible_concepts: list[str] | tuple[str, ...] | set[str] | None = None,
	estimated_periods: list[str] | tuple[str, ...] | None = None,
	origin_payment_receipt: str | None = None,
	counterparty_contract: str | None = None,
	source_credit_entry: str | None = None,
	origin_item: str | None = None,
	balance_type: str | None = None,
	posting_datetime=None,
	actor_user: str | None = None,
	reason: str | None = None,
	remaining_amount: Decimal | float | int | str | None = None,
	cash_refund_prohibited: int | bool = 0,
) -> AdvanceLedgerEntry:
	"""Create an immutable Credit lot in Advance Ledger Entry under Service Contract lock."""
	if movement_type not in CREDIT_MOVEMENT_TYPES:
		frappe.throw(_("Invalid advance credit movement type '{0}'.").format(movement_type))
	if balance_type == AVAILABLE_CREDIT:
		if AVAILABLE_CREDIT_ORIGINS.get(movement_type) != reference_doctype:
			frappe.throw(_("An authorized origin is required to create available credit."))
		authorized_destination, eligible_concepts = "Any Authorized Concept", None
		if movement_type in ("Conversion In", "Transfer In") and not source_credit_entry:
			frappe.throw(_("A source lot is required for converted or transferred credit."))
	elif movement_type == "Receipt Deposit" and balance_type in (None, MONTHLY_ADVANCE):
		balance_type = MONTHLY_ADVANCE
		authorized_destination, eligible_concepts = "Monthly Fee Only", None
	elif movement_type != "Surplus Retained" or balance_type is not None:
		frappe.throw(_("An authorized origin is required to create a monthly advance."))

	quantum, _prec = get_currency_quantum()
	amount_dec = to_decimal(amount, quantum)
	if amount_dec < quantum:
		frappe.throw(_("Advance credit amount must be greater than zero."))

	rem_dec = amount_dec if remaining_amount is None else to_decimal(remaining_amount, quantum)
	if rem_dec < Decimal("0").quantize(quantum) or rem_dec > amount_dec:
		frappe.throw(_("Initial remaining amount must be between 0 and amount."))

	concepts_json, concepts_summary = _normalize_concepts(authorized_destination, eligible_concepts)
	periods_summary = _normalize_estimated_periods(estimated_periods)

	lock_service_contracts([service_contract])
	current_balance = _query_pool_balance_locked(service_contract, quantum)
	pool_after = (current_balance + rem_dec).quantize(quantum)

	posting_dt = get_datetime(posting_datetime) if posting_datetime else local_now()
	posting_d = getdate(posting_dt)
	resolved_origin = origin_payment_receipt
	if not resolved_origin and reference_doctype == "Payment Receipt":
		resolved_origin = reference_name

	doc = frappe.get_doc(
		{
			"doctype": "Advance Ledger Entry",
			"service_contract": service_contract,
			"entry_kind": "Credit",
			"balance_type": balance_type,
			"movement_type": movement_type,
			"posting_datetime": posting_dt,
			"posting_date": posting_d,
			"period": format_period_mm_yyyy(posting_d),
			"amount": float(amount_dec),
			"remaining_amount": float(rem_dec),
			"pool_balance_after": float(pool_after),
			"authorized_destination": authorized_destination,
			"eligible_concepts_json": concepts_json,
			"eligible_concepts_summary": concepts_summary,
			"estimated_periods_summary": periods_summary,
			"origin_payment_receipt": resolved_origin,
			"source_credit_entry": source_credit_entry,
			"origin_item": origin_item,
			"counterparty_contract": counterparty_contract,
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"actor_user": actor_user or frappe.session.user,
			"reason": reason,
			"is_reversed": 0,
			"cash_refund_prohibited": cint(cash_refund_prohibited),
		}
	)
	doc.flags._authorized_advance_write = True
	doc.insert(ignore_permissions=True)
	return doc


def record_available_credit(
	service_contract: str, amount, movement_type: str, reference_doctype: str, reference_name: str, **details
) -> AdvanceLedgerEntry:
	"""Create a free-credit lot with its documented non-deposit origin."""
	return record_advance_credit(
		service_contract, amount, movement_type, reference_doctype, reference_name,
		balance_type=AVAILABLE_CREDIT, **details,
	)


def get_eligible_credit_lots(
	service_contract: str,
	concept: str | None = None,
	lock: bool = True,
	*,
	balance_type: str | None = MONTHLY_ADVANCE,
	exclude_cash_refund_prohibited: bool = False,
) -> list[dict]:
	"""Return active Credit lots in strict FIFO order (posting_datetime ASC, name ASC)."""
	if not service_contract:
		return []
	if concept is not None and concept not in ALLOWED_ADVANCE_CONCEPTS:
		return []

	params = (service_contract,)
	index_hint = name_filter = ""
	if lock:
		names = _current_credit_names(service_contract)
		if not names:
			return []
		index_hint = "FORCE INDEX (PRIMARY)"
		name_filter = "AND name IN %s"
		params = (service_contract, tuple(names))
	for_update = " FOR UPDATE" if lock else ""
	lots = frappe.db.sql(
		f"""
		SELECT
			name, service_contract, subscriber, posting_datetime, posting_date, balance_type, movement_type,
			amount, remaining_amount, authorized_destination, eligible_concepts_json,
			eligible_concepts_summary, estimated_periods_summary, origin_payment_receipt,
			reference_doctype, reference_name, COALESCE(cash_refund_prohibited, 0) AS cash_refund_prohibited
		FROM `tabAdvance Ledger Entry` {index_hint}
		WHERE service_contract = %s {name_filter}
		  AND entry_kind = 'Credit'
		  AND movement_type != 'Reversal'
		  AND is_reversed = 0
		  AND remaining_amount > 0
		ORDER BY posting_datetime ASC, name ASC
		{for_update}
		""",
		params,
		as_dict=True,
	)

	return [
		lot for lot in lots
		if (balance_type is None or get_ledger_balance_type(lot) == balance_type)
		and (concept is None or concept in _parse_lot_concepts(lot))
		and (not exclude_cash_refund_prohibited or not cint(lot.cash_refund_prohibited))
	]


def get_ledger_balance_type(lot) -> str | None:
	# The historical Receipt Deposit event identifies a documented deposit.
	# Former surplus and transfer events do not establish the new classification.
	return lot.balance_type or (MONTHLY_ADVANCE if lot.movement_type == "Receipt Deposit" else None)


def get_contract_advance_balance(
	service_contract: str,
	concept: str | None = None,
	lock: bool = False,
) -> Decimal:
	"""Return the balance of classified monthly advances and documented older deposits."""
	return _get_balance(service_contract, MONTHLY_ADVANCE, concept=concept, lock=lock)


def get_contract_available_credit_balance(service_contract: str, lock: bool = False) -> Decimal:
	return _get_balance(service_contract, AVAILABLE_CREDIT, lock=lock)


def get_contract_balance(service_contract: str, lock: bool = False) -> Decimal:
	return _get_balance(service_contract, None, lock=lock)


def get_contract_balance_breakdown(service_contract: str, *, lock: bool = False) -> dict:
	quantum, _precision = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)
	balances = dict.fromkeys((*BALANCE_TYPES, None), zero)
	for lot in get_eligible_credit_lots(service_contract, balance_type=None, lock=lock):
		balances[get_ledger_balance_type(lot)] += to_decimal(lot.remaining_amount, quantum)
	return balances


def get_contract_cash_refundable_breakdown(service_contract: str, *, lock: bool = False) -> dict:
	"""Return contract balance breakdown restricted strictly to lots eligible for physical cash refund."""
	quantum, _precision = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)
	balances = dict.fromkeys((*BALANCE_TYPES, None), zero)
	for lot in get_eligible_credit_lots(
		service_contract,
		balance_type=None,
		lock=lock,
		exclude_cash_refund_prohibited=True,
	):
		balances[get_ledger_balance_type(lot)] += to_decimal(lot.remaining_amount, quantum)
	return balances


def _get_balance(service_contract, balance_type, *, concept=None, lock=False):
	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)
	if not service_contract:
		return zero
	lots = get_eligible_credit_lots(service_contract, concept=concept, lock=lock, balance_type=balance_type)
	return sum((to_decimal(lot.remaining_amount, quantum) for lot in lots), zero).quantize(quantum)


def consume_advance_fifo(
	service_contract: str,
	amount: Decimal | float | int | str,
	movement_type: str,
	reference_doctype: str,
	reference_name: str,
	*,
	concept: str | None = None,
	balance_type: str | None = None,
	debt_ledger_entry: str | None = None,
	origin_item: str | None = None,
	counterparty_contract: str | None = None,
	posting_datetime=None,
	actor_user: str | None = None,
	reason: str | None = None,
	allow_partial: bool = False,
	fifo_lot_limits: dict[str, Decimal] | None = None,
	exclude_cash_refund_prohibited: bool = False,
) -> list[dict]:
	"""Consume available contract advances in strict FIFO order under row locks.

	Decrements remaining_amount on each consumed Credit lot, inserts an immutable Debit
	Advance Ledger Entry per lot with exact pool_balance_after, and returns detailed
	consumption rows.
	"""
	if movement_type not in DEBIT_MOVEMENT_TYPES or movement_type == "Manual Application":
		frappe.throw(_("Invalid advance debit movement type '{0}'.").format(movement_type))
	if fifo_lot_limits is not None and not frappe.flags.get("in_patch"):
		frappe.throw(
			_("Bounded FIFO lot limits are only permitted during migration patches."),
			frappe.PermissionError,
		)

	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)
	requested = to_decimal(amount, quantum)
	if requested < quantum:
		return []

	lock_service_contracts([service_contract])
	if movement_type == "Automatic Application":
		balance_type = MONTHLY_ADVANCE
		debt = frappe.db.get_value(
			"Debt Ledger Entry", debt_ledger_entry,
			["docstatus", "service_contract", "entry_type", "reference_doctype", "outstanding_amount", "is_reserved"],
			as_dict=True, for_update=True,
		) if debt_ledger_entry else None
		if (
			not debt or cint(debt.docstatus) == 2 or cint(debt.is_reserved)
			or debt.service_contract != service_contract or debt.entry_type != concept
			or requested > to_decimal(debt.outstanding_amount, quantum)
		):
			frappe.throw(_("Select an eligible obligation for this advance application."))
		if (
			concept != "Monthly Fee" or debt.reference_doctype != "Monthly Bill"
			or reference_doctype != "Debt Ledger Entry" or reference_name != debt_ledger_entry
		):
			frappe.throw(_("Automatic advances apply only to monthly bills."))
	elif movement_type == "Credit Application":
		balance_type = AVAILABLE_CREDIT
		receipt = frappe.db.get_value(
			"Payment Receipt", reference_name, ["docstatus", "service_contract"], as_dict=True
		) if reference_doctype == "Payment Receipt" else None
		if not receipt or cint(receipt.docstatus) != 1 or receipt.service_contract != service_contract:
			frappe.throw(_("Available credit can only settle obligations through a submitted Payment Receipt."))
	elif movement_type == "Conversion Out":
		balance_type = MONTHLY_ADVANCE

	current_pool = _query_pool_balance_locked(service_contract, quantum)
	lots = get_eligible_credit_lots(
		service_contract,
		concept=concept,
		lock=True,
		balance_type=balance_type,
		exclude_cash_refund_prohibited=exclude_cash_refund_prohibited,
	)
	if balance_type is None:
		lots = [lot for lot in lots if get_ledger_balance_type(lot) in BALANCE_TYPES]

	effective_lot_caps: dict[str, Decimal] | None = None
	if fifo_lot_limits is not None:
		# Respect strict FIFO order: stop at the first lot whose un-released balance blocks later lots.
		effective_lot_caps = {}
		fifo_prefix: list = []
		for lot in lots:
			lot_rem = to_decimal(lot.remaining_amount, quantum)
			if lot_rem < quantum:
				continue
			cap = min(lot_rem, to_decimal(fifo_lot_limits.get(lot.name, zero), quantum)).quantize(quantum)
			if cap >= quantum:
				effective_lot_caps[lot.name] = cap
				fifo_prefix.append(lot)
			if cap < lot_rem:
				break
		lots = fifo_prefix
		eligible_available = sum(effective_lot_caps.values(), zero).quantize(quantum)
	else:
		eligible_available = sum((to_decimal(l.remaining_amount, quantum) for l in lots), zero).quantize(quantum)

	if not allow_partial and eligible_available < requested:
		frappe.throw(
			_("Insufficient available advance balance on contract {0}: requested {1}, available {2}.").format(
				service_contract, requested, eligible_available
			)
		)

	to_consume_total = min(requested, eligible_available).quantize(quantum)
	if to_consume_total < quantum:
		return []

	posting_dt = get_datetime(posting_datetime) if posting_datetime else local_now()
	posting_d = getdate(posting_dt)
	remaining_needed = to_consume_total
	running_pool = current_pool
	consumptions: list[dict] = []

	for lot in lots:
		if remaining_needed < quantum:
			break
		lot_rem = to_decimal(lot.remaining_amount, quantum)
		if lot_rem < quantum:
			continue
		lot_cap = effective_lot_caps[lot.name] if effective_lot_caps is not None else lot_rem
		take = min(lot_rem, lot_cap, remaining_needed).quantize(quantum)
		if take < quantum:
			continue
		new_lot_rem = (lot_rem - take).quantize(quantum)
		running_pool = (running_pool - take).quantize(quantum)

		credit_doc = frappe.get_doc("Advance Ledger Entry", lot.name, for_update=True)
		credit_doc.remaining_amount = float(new_lot_rem)
		credit_doc.flags._authorized_advance_write = True
		credit_doc.save(ignore_permissions=True)

		debit_doc = frappe.get_doc(
			{
				"doctype": "Advance Ledger Entry",
				"service_contract": service_contract,
				"entry_kind": "Debit",
				"balance_type": get_ledger_balance_type(lot),
				"movement_type": movement_type,
				"posting_datetime": posting_dt,
				"posting_date": posting_d,
				"period": format_period_mm_yyyy(posting_d),
				"amount": float(take),
				"remaining_amount": 0.0,
				"pool_balance_after": float(running_pool),
				"authorized_destination": lot.authorized_destination,
				"eligible_concepts_json": lot.eligible_concepts_json,
				"eligible_concepts_summary": lot.eligible_concepts_summary,
				"estimated_periods_summary": lot.estimated_periods_summary,
				"source_credit_entry": lot.name,
				"origin_item": origin_item,
				"origin_payment_receipt": lot.origin_payment_receipt,
				"debt_ledger_entry": debt_ledger_entry,
				"counterparty_contract": counterparty_contract,
				"reference_doctype": reference_doctype,
				"reference_name": reference_name,
				"actor_user": actor_user or frappe.session.user,
				"reason": reason,
				"is_reversed": 0,
				"cash_refund_prohibited": cint(lot.cash_refund_prohibited),
			}
		)
		debit_doc.flags._authorized_advance_write = True
		debit_doc.insert(ignore_permissions=True)

		consumptions.append(
			{
				"debit_entry": debit_doc.name,
				"source_credit_entry": lot.name,
				"balance_type": get_ledger_balance_type(lot),
				"origin_payment_receipt": lot.origin_payment_receipt,
				"amount": take,
				"remaining_on_lot": new_lot_rem,
				"pool_balance_after": running_pool,
				"authorized_destination": lot.authorized_destination,
				"eligible_concepts_json": lot.eligible_concepts_json,
				"estimated_periods_summary": lot.estimated_periods_summary,
				"cash_refund_prohibited": cint(lot.cash_refund_prohibited),
			}
		)
		remaining_needed = (remaining_needed - take).quantize(quantum)

	return consumptions


def reverse_advance_movements_for_reference(
	reference_doctype: str,
	reference_name: str,
	actor_user: str | None = None,
	reason: str | None = None,
) -> list[str]:
	"""Auditably reverse all non-reversed Advance Ledger Entries for a source document.

	- Reversing a Credit requires zero prior consumption (remaining_amount == amount).
	- Reversing a Debit restores remaining_amount onto its original Credit lot and records
	  an auditable Reversal entry without deleting history.
	"""
	if not reference_doctype or not reference_name:
		return []

	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)

	initial_rows = frappe.db.sql(
		"""
		SELECT name, service_contract
		FROM `tabAdvance Ledger Entry`
		WHERE reference_doctype = %s
		  AND reference_name = %s
		  AND movement_type != 'Reversal'
		  AND is_reversed = 0
		ORDER BY posting_datetime ASC, name ASC
		""",
		(reference_doctype, reference_name),
		as_dict=True,
	)
	if not initial_rows:
		return []

	affected_contracts = sorted({r.service_contract for r in initial_rows})
	lock_service_contracts(affected_contracts)

	entries = frappe.db.sql(
		"""
		SELECT
			name, service_contract, entry_kind, movement_type, amount, remaining_amount, balance_type, origin_item,
			authorized_destination, eligible_concepts_json, eligible_concepts_summary,
			estimated_periods_summary, source_credit_entry, origin_payment_receipt,
			debt_ledger_entry, counterparty_contract, is_reversed
		FROM `tabAdvance Ledger Entry`
		WHERE reference_doctype = %s
		  AND reference_name = %s
		  AND movement_type != 'Reversal'
		  AND is_reversed = 0
		ORDER BY posting_datetime ASC, name ASC
		FOR UPDATE
		""",
		(reference_doctype, reference_name),
		as_dict=True,
	)
	if not entries:
		return []

	# Pre-validate all Credits before mutating anything
	for entry in entries:
		if entry.entry_kind == "Credit":
			amt = to_decimal(entry.amount, quantum)
			rem = to_decimal(entry.remaining_amount, quantum)
			if rem != amt:
				consumed = (amt - rem).quantize(quantum)
				frappe.throw(
					_(
						"Cannot reverse {0} {1} because advance credit {2} already has {3} consumed."
					).format(_(reference_doctype), reference_name, entry.name, consumed)
				)

	running_pools = {
		contract: _query_pool_balance_locked(contract, quantum) for contract in affected_contracts
	}
	posting_dt = local_now()
	posting_d = getdate(posting_dt)
	resolved_actor = actor_user or frappe.session.user
	reversal_names: list[str] = []

	# Process Credits first, then Debits (so contract balances stay non-negative and exact)
	credits = [e for e in entries if e.entry_kind == "Credit"]
	debits = [e for e in entries if e.entry_kind == "Debit"]

	for entry in credits:
		amt = to_decimal(entry.amount, quantum)
		new_pool = (running_pools[entry.service_contract] - amt).quantize(quantum)
		if new_pool < zero:
			frappe.throw(
				_("Reversing advance credit {0} would produce a negative pool balance.").format(entry.name)
			)
		running_pools[entry.service_contract] = new_pool

		orig_doc = frappe.get_doc("Advance Ledger Entry", entry.name, for_update=True)
		orig_doc.remaining_amount = 0.0
		orig_doc.is_reversed = 1
		orig_doc.flags._authorized_advance_write = True
		orig_doc.save(ignore_permissions=True)

		rev_doc = frappe.get_doc(
			{
				"doctype": "Advance Ledger Entry",
				"service_contract": entry.service_contract,
				"entry_kind": "Debit",
				"balance_type": entry.balance_type,
				"movement_type": "Reversal",
				"posting_datetime": posting_dt,
				"posting_date": posting_d,
				"period": format_period_mm_yyyy(posting_d),
				"amount": float(amt),
				"remaining_amount": 0.0,
				"pool_balance_after": float(new_pool),
				"authorized_destination": entry.authorized_destination,
				"eligible_concepts_json": entry.eligible_concepts_json,
				"eligible_concepts_summary": entry.eligible_concepts_summary,
				"estimated_periods_summary": entry.estimated_periods_summary,
				"source_credit_entry": entry.name,
				"reverses_entry": entry.name,
				"origin_item": entry.origin_item,
				"origin_payment_receipt": entry.origin_payment_receipt,
				"debt_ledger_entry": entry.debt_ledger_entry,
				"counterparty_contract": entry.counterparty_contract,
				"reference_doctype": reference_doctype,
				"reference_name": reference_name,
				"actor_user": resolved_actor,
				"reason": reason or _("Reversal of {0}").format(entry.name),
				"is_reversed": 0,
			}
		)
		rev_doc.flags._authorized_advance_write = True
		rev_doc.insert(ignore_permissions=True)
		reversal_names.append(rev_doc.name)

	for entry in debits:
		amt = to_decimal(entry.amount, quantum)
		if not entry.source_credit_entry:
			frappe.throw(_("Cannot reverse Debit advance entry {0} without source_credit_entry.").format(entry.name))

		source_credit = frappe.get_doc("Advance Ledger Entry", entry.source_credit_entry, for_update=True)
		if cint(source_credit.is_reversed):
			frappe.throw(
				_("Cannot restore advance debit {0} because source credit {1} is already reversed.").format(
					entry.name, source_credit.name
				)
			)

		restored_rem = (to_decimal(source_credit.remaining_amount, quantum) + amt).quantize(quantum)
		source_amt = to_decimal(source_credit.amount, quantum)
		if restored_rem > source_amt:
			frappe.throw(
				_("Restoring advance debit {0} would exceed source credit {1} amount.").format(
					entry.name, source_credit.name
				)
			)

		source_credit.remaining_amount = float(restored_rem)
		source_credit.flags._authorized_advance_write = True
		source_credit.save(ignore_permissions=True)

		debit_doc = frappe.get_doc("Advance Ledger Entry", entry.name, for_update=True)
		debit_doc.is_reversed = 1
		debit_doc.flags._authorized_advance_write = True
		debit_doc.save(ignore_permissions=True)

		new_pool = (running_pools[entry.service_contract] + amt).quantize(quantum)
		running_pools[entry.service_contract] = new_pool

		rev_doc = frappe.get_doc(
			{
				"doctype": "Advance Ledger Entry",
				"service_contract": entry.service_contract,
				"entry_kind": "Credit",
				"balance_type": entry.balance_type,
				"movement_type": "Reversal",
				"posting_datetime": posting_dt,
				"posting_date": posting_d,
				"period": format_period_mm_yyyy(posting_d),
				"amount": float(amt),
				"remaining_amount": 0.0,
				"pool_balance_after": float(new_pool),
				"authorized_destination": entry.authorized_destination,
				"eligible_concepts_json": entry.eligible_concepts_json,
				"eligible_concepts_summary": entry.eligible_concepts_summary,
				"estimated_periods_summary": entry.estimated_periods_summary,
				"source_credit_entry": entry.source_credit_entry,
				"reverses_entry": entry.name,
				"origin_item": entry.origin_item,
				"origin_payment_receipt": entry.origin_payment_receipt,
				"debt_ledger_entry": entry.debt_ledger_entry,
				"counterparty_contract": entry.counterparty_contract,
				"reference_doctype": reference_doctype,
				"reference_name": reference_name,
				"actor_user": resolved_actor,
				"reason": reason or _("Reversal of {0}").format(entry.name),
				"is_reversed": 0,
			}
		)
		rev_doc.flags._authorized_advance_write = True
		rev_doc.insert(ignore_permissions=True)
		reversal_names.append(rev_doc.name)

	return reversal_names


def evaluate_closure_gate_advances(
	contract_doc,
	method=None,
	*,
	seal,
	contract,
	closing_dt,
	quantum,
	lock: bool = False,
) -> None:
	"""Closure Gate (advances, L5): verify zero remaining Advance Ledger Entry credit lots."""
	for_update = " FOR UPDATE" if lock else ""
	reasons: list[str] = []
	indeterminate = False

	ale_rows = frappe.db.sql(
		f"""
		SELECT name, remaining_amount, balance_type
		FROM `tabAdvance Ledger Entry`
		WHERE service_contract = %s
		  AND entry_kind = 'Credit'
		ORDER BY posting_datetime ASC, name ASC
		{for_update}
		""",
		(contract.name,),
		as_dict=True,
	)
	for row in ale_rows:
		rem = to_decimal(row.remaining_amount, quantum)
		if rem < Decimal("0"):
			indeterminate = True
			reasons.append(_("Negative advance balance detected in {0}.").format(row.name))
		elif rem >= quantum:
			label = _("Available credit") if row.balance_type == "Available Credit" else _("Unused advance")
			reasons.append(_("{0} balance of {1} remains in {2}.").format(label, rem, row.name))

	if not reasons:
		seal.record("advances", ok=True, summary={"status": "passed", "reasons": [], "details": {}})
	else:
		status = "indeterminate" if indeterminate else "impediment"
		seal.record(
			"advances",
			ok=False,
			reason="; ".join(reasons),
			summary={"status": status, "reasons": reasons, "details": {}},
		)


def get_contract_advance_balances_batch(contract_names: list[str]) -> dict[str, dict[str, Decimal]]:
	"""Return Monthly Advance and Available Credit balances for many contracts in a single query."""
	contracts = sorted({c for c in (contract_names or []) if c})
	if not contracts:
		return {}
	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)
	result = {c: {MONTHLY_ADVANCE: zero, AVAILABLE_CREDIT: zero} for c in contracts}
	rows = frappe.db.sql(
		"""
		SELECT service_contract, balance_type, COALESCE(SUM(remaining_amount), 0) AS total_remaining
		FROM `tabAdvance Ledger Entry`
		WHERE service_contract IN %(contracts)s
		  AND entry_kind = 'Credit'
		  AND is_reversed = 0
		  AND remaining_amount > 0
		GROUP BY service_contract, balance_type
		""",
		{"contracts": tuple(contracts)},
		as_dict=True,
	)
	for row in rows:
		btype = row.balance_type or MONTHLY_ADVANCE
		if btype in (MONTHLY_ADVANCE, AVAILABLE_CREDIT) and row.service_contract in result:
			result[row.service_contract][btype] = (
				result[row.service_contract][btype] + to_decimal(row.total_remaining, quantum)
			).quantize(quantum)
	return result


def get_receipt_credit_application_totals(receipt_names: list[str], dle_names: list[str]) -> dict[str, Decimal]:
	"""Return total unreversed Credit Application debit amounts per DLE for the given Payment Receipts."""
	receipts = sorted({r for r in (receipt_names or []) if r})
	dles = sorted({d for d in (dle_names or []) if d})
	if not receipts or not dles:
		return {}
	quantum, _prec = get_currency_quantum()
	rows = frappe.db.sql(
		"""
		SELECT debt_ledger_entry, COALESCE(SUM(amount), 0) AS total_amount
		FROM `tabAdvance Ledger Entry`
		WHERE entry_kind = 'Debit'
		  AND movement_type = 'Credit Application'
		  AND is_reversed = 0
		  AND reference_doctype = 'Payment Receipt'
		  AND reference_name IN %(receipts)s
		  AND debt_ledger_entry IN %(dles)s
		GROUP BY debt_ledger_entry
		""",
		{"receipts": tuple(receipts), "dles": tuple(dles)},
		as_dict=True,
	)
	return {r.debt_ledger_entry: to_decimal(r.total_amount, quantum) for r in rows}

def get_available_advance_totals(quantum) -> dict:
	lots = read_rows("Advance Ledger Entry", ["balance_type", "movement_type", "remaining_amount"], {
		"entry_kind": "Credit", "movement_type": ["!=", "Reversal"], "is_reversed": 0, "remaining_amount": [">", 0],
	}, limit_page_length=0)
	if lots is not None:
		advance_totals = {MONTHLY_ADVANCE: Decimal(0), AVAILABLE_CREDIT: Decimal(0)}
		for lot in lots:
			balance_type = get_ledger_balance_type(lot)
			if balance_type in advance_totals:
				advance_totals[balance_type] += to_decimal(lot.remaining_amount, quantum)
		return dict(monthly_advances=advance_totals[MONTHLY_ADVANCE], available_credit=advance_totals[AVAILABLE_CREDIT])
	return {}



def get_consumed_originating_credit(reference_doctype, reference_name) -> str | None:
	"""Find a credit lot already used downstream while locking its current balance."""
	rows = frappe.db.sql(
		"""
		SELECT name FROM `tabAdvance Ledger Entry`
		WHERE reference_doctype = %s AND reference_name = %s AND entry_kind = 'Credit'
		  AND movement_type != 'Reversal' AND is_reversed = 0 AND remaining_amount < amount
		ORDER BY posting_datetime, name
		LIMIT 1 FOR UPDATE
		""",
		(reference_doctype, reference_name), pluck=True,
	)
	return rows[0] if rows else None


def get_verified_automatic_advance_applications(
	debt_name: str,
	expected_advance_amount: Decimal,
	quantum: Decimal,
	*,
	for_update: bool = False,
) -> tuple[bool, list[dict]]:
	"""Owner verification that an obligation's automatic advance applications map to reversible credit lots."""
	zero = Decimal("0").quantize(quantum)
	rows = frappe.db.sql(
		f"""
		SELECT name, amount, source_credit_entry FROM `tabAdvance Ledger Entry`
		WHERE reference_doctype = 'Debt Ledger Entry' AND reference_name = %s AND debt_ledger_entry = %s
		  AND movement_type = 'Automatic Application' AND entry_kind = 'Debit' AND is_reversed = 0
		ORDER BY name {"FOR UPDATE" if for_update else ""}
		""",
		(debt_name, debt_name),
		as_dict=True,
	)
	total = sum((to_decimal(row.amount, quantum) for row in rows), zero)
	ok = total == to_decimal(expected_advance_amount, quantum) and all(row.source_credit_entry for row in rows)
	return ok, rows


def assert_no_direct_monthly_advance_on_receipt(
	use_available_advance,
	advance_to_apply_amount,
	item_requested_advances,
	quantum: Decimal,
) -> None:
	"""Owner rule requiring monthly advances to be converted to available credit before receipt application."""
	if (
		cint(use_available_advance)
		or to_decimal(advance_to_apply_amount, quantum)
		or any(to_decimal(req, quantum) for req in (item_requested_advances or ()))
	):
		frappe.throw(
			_("Convert monthly advances to available credit before using them on a Payment Receipt.")
		)


def resolve_available_credit_application(
	*,
	total_settled: Decimal,
	available_credit: Decimal,
	application_mode: str | None,
	requested_credit,
	quantum: Decimal,
) -> tuple[Decimal, Decimal]:
	"""Owner calculation of available credit to apply and normalized requested credit."""
	from decimal import InvalidOperation

	zero = Decimal("0").quantize(quantum)
	maximum = min(to_decimal(total_settled, quantum), to_decimal(available_credit, quantum))
	if application_mode == "Automatic":
		return maximum, zero
	try:
		requested = to_decimal(requested_credit, quantum)
	except InvalidOperation:
		requested = Decimal("NaN")
	if not requested.is_finite() or requested < zero or requested > maximum:
		frappe.throw(_("Available credit to apply must be between zero and {0}.").format(maximum))
	return requested, requested


def allocate_receipt_available_credit(
	*,
	applied_credit: Decimal,
	item_amounts: list[Decimal],
	projected_surcharges_total: Decimal,
	quantum: Decimal,
) -> dict:
	"""Owner sequential allocation of applied credit across obligation items, surcharges, and refinancing."""
	credit_left = to_decimal(applied_credit, quantum)
	item_allocations: list[tuple[Decimal, Decimal]] = []
	for raw_amount in item_amounts:
		amount = to_decimal(raw_amount, quantum)
		item_credit = min(amount, credit_left).quantize(quantum)
		item_external = (amount - item_credit).quantize(quantum)
		item_allocations.append((item_credit, item_external))
		credit_left = (credit_left - item_credit).quantize(quantum)

	surcharge_total = to_decimal(projected_surcharges_total, quantum)
	surcharge_credit = min(surcharge_total, credit_left).quantize(quantum)
	refinancing_credit = (credit_left - surcharge_credit).quantize(quantum)
	return {
		"item_allocations": item_allocations,
		"surcharge_credit": surcharge_credit,
		"refinancing_credit": refinancing_credit,
	}


def validate_advance_deposit_destination_and_periods(
	*,
	advance_deposit: Decimal,
	authorized_destination: str | None,
	eligible_concepts,
	selected_periods: list[tuple[str, Decimal]],
	projected_periods: list[dict],
	quantum: Decimal,
) -> None:
	"""Owner validation of monthly advance deposit destination and sequential period estimates."""
	if not selected_periods and not advance_deposit:
		return
	if not selected_periods or advance_deposit < quantum:
		frappe.throw(_("Select future monthly periods to record an advance deposit."))
	if authorized_destination not in (None, "", "Monthly Fee Only") or eligible_concepts:
		frappe.throw(_("Estimated monthly advances must be authorized for monthly fees only."))
	expected = [
		(row["billing_period"], to_decimal(row["amount"], quantum))
		for row in (projected_periods or [])[: len(selected_periods)]
	]
	if selected_periods != expected or sum(amount for _, amount in expected) != advance_deposit:
		frappe.throw(_("Monthly advance estimates changed or are out of sequence. Select the months again."))


def compute_receipt_card_and_advance_attribution(
	*,
	total_settled: Decimal,
	credit_applied: Decimal,
	advance_deposit: Decimal,
	cash_amount: Decimal,
	bank_deposit_amount: Decimal,
	card_amount: Decimal,
	quantum: Decimal,
) -> tuple[Decimal, Decimal]:
	"""Owner attribution order (Cash -> Bank Deposit -> Card) separating settlement vs card-restricted advance."""
	zero = Decimal("0").quantize(quantum)
	s_minus_c = max(zero, (to_decimal(total_settled, quantum) - to_decimal(credit_applied, quantum)).quantize(quantum))
	adv_dec = to_decimal(advance_deposit, quantum)
	cash_dec = to_decimal(cash_amount, quantum)
	bd_dec = to_decimal(bank_deposit_amount, quantum)
	card_dec = to_decimal(card_amount, quantum)

	cash_to_s = min(cash_dec, s_minus_c).quantize(quantum)
	bd_to_s = min(bd_dec, max(zero, (s_minus_c - cash_to_s).quantize(quantum))).quantize(quantum)
	card_to_s = max(zero, (s_minus_c - cash_to_s - bd_to_s).quantize(quantum))
	card_to_a = min(adv_dec, max(zero, (card_dec - card_to_s).quantize(quantum))).quantize(quantum)
	return card_to_s, card_to_a


def record_receipt_advance_deposit_lots(
	*,
	service_contract: str,
	receipt_name: str,
	advance_deposit: Decimal,
	card_to_advance: Decimal,
	estimated_periods: list[str],
	posting_datetime,
	reason: str | None,
	quantum: Decimal,
) -> list[str]:
	"""Owner creation of homogeneous free and Card-restricted Receipt Deposit advance lots."""
	adv_dec = to_decimal(advance_deposit, quantum)
	if adv_dec < quantum:
		return []
	card_adv = min(adv_dec, to_decimal(card_to_advance, quantum)).quantize(quantum)
	free_adv = (adv_dec - card_adv).quantize(quantum)
	eff_reason = reason or _("Advance deposit on Payment Receipt {0}").format(receipt_name)
	created: list[str] = []
	if free_adv >= quantum:
		created.append(
			record_advance_credit(
				service_contract,
				free_adv,
				movement_type="Receipt Deposit",
				reference_doctype="Payment Receipt",
				reference_name=receipt_name,
				estimated_periods=estimated_periods,
				origin_payment_receipt=receipt_name,
				posting_datetime=posting_datetime,
				reason=eff_reason,
				cash_refund_prohibited=0,
			).name
		)
	if card_adv >= quantum:
		created.append(
			record_advance_credit(
				service_contract,
				card_adv,
				movement_type="Receipt Deposit",
				reference_doctype="Payment Receipt",
				reference_name=receipt_name,
				estimated_periods=estimated_periods,
				origin_payment_receipt=receipt_name,
				posting_datetime=posting_datetime,
				reason=eff_reason,
				cash_refund_prohibited=1,
			).name
		)
	return created


def record_receipt_cancellation_credit(
	*,
	service_contract: str,
	receipt_name: str,
	amount: Decimal,
	reason: str | None,
	cash_refund_prohibited: int,
	quantum: Decimal,
) -> str | None:
	"""Owner creation of Receipt Cancellation Credit lot preserving Card cash-refund restriction."""
	amt_dec = to_decimal(amount, quantum)
	if amt_dec < quantum:
		return None
	return record_available_credit(
		service_contract,
		amt_dec,
		movement_type="Receipt Cancellation Credit",
		reference_doctype="Payment Receipt",
		reference_name=receipt_name,
		origin_payment_receipt=receipt_name,
		reason=reason,
		cash_refund_prohibited=cint(cash_refund_prohibited),
	).name


def validate_debt_void(debt):
	if frappe.db.exists("DocType", "Advance Ledger Entry"):
		active_adv = frappe.db.sql(
			"""
			SELECT name
			FROM `tabAdvance Ledger Entry`
			WHERE debt_ledger_entry = %s
			  AND entry_kind = 'Debit'
			  AND is_reversed = 0
			LIMIT 1 LOCK IN SHARE MODE
			""",
			(debt.name,),
		)
		if active_adv:
			frappe.throw(
				_("Cannot void obligation {0} while active Advance Ledger Entry {1} references it.").format(
					debt.name, active_adv[0][0]
				)
			)

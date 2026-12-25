# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Payment Receipt coordinator: debt settlement, credit application, bank deposits, POS card, cash change, and refinancing."""

from __future__ import annotations

import hashlib
import json
import re
from calendar import month_name
from contextvars import ContextVar
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

import frappe
from qota.service_management.doctype.service_contract.service_contract import is_open_contract, is_closed_contract
from frappe import _
from frappe.defaults import get_global_default
from frappe.model import get_permitted_fields
from frappe.model.document import Document
from frappe.query_builder import Case
from frappe.query_builder.functions import Count
from frappe.utils import add_days, add_months, cint, flt, get_datetime, getdate

from qota.billing.doctype.billing_cycle.billing_cycle import (
	project_contract_advance_billing_periods,
)
from qota.billing.doctype.billing_settings.billing_settings import (
	get_currency_quantum,
	get_institutional_currency,
	get_regularization_charge_mode,
)
from qota.billing.doctype.service_charge.service_charge import (
	get_triggered_automatic_surcharge_names,
	materialize_monthly_bill_late_surcharges,
	project_monthly_bill_late_surcharges_batch,
	reverse_triggered_late_surcharges,
)
from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import (
	AVAILABLE_CREDIT,
	MONTHLY_ADVANCE,
	allocate_receipt_available_credit,
	assert_no_direct_monthly_advance_on_receipt,
	compute_receipt_card_and_advance_attribution,
	consume_advance_fifo,
	get_consumed_originating_credit,
	get_contract_balance_breakdown,
	record_receipt_advance_deposit_lots,
	record_receipt_cancellation_credit,
	resolve_available_credit_application,
	reverse_advance_movements_for_reference,
	validate_advance_deposit_destination_and_periods,
)
from qota.collections.doctype.bank_account.bank_account import (
	clean_bank_statement_reference,
	get_authorized_bank_account,
	lock_bank_accounts,
)
from qota.collections.doctype.bank_deposit.bank_deposit import (
	consume_confirmed_balance,
	validate_receipt_application,
	issue_deposit_mutation_claim,
	lock_bank_deposits,
	restore_confirmed_balance,
)
from qota.collections.doctype.collections_settings.collections_settings import get_collections_settings
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	apply_dle_settlement,
	get_collectible_obligations,
	get_monthly_fee_sources,
	reject_unavailable_obligation,
	has_refinancing_exposure,
	lock_contract_obligations_and_sources,
	get_operative_monthly_bill,
	period_sort_key,
	validate_chronological_settlement,
)
from qota.collections.doctype.debt_refinancing.debt_refinancing import (
	assert_emitted_installments_covered,
	execute_capital_payment_from_receipt,
	execute_early_installments_from_receipt,
	execute_early_settlement_from_receipt,
	expire_overdue_proposals,
	formalize_refinancing_from_receipt,
	get_receipt_active_refinancing_context,
	get_receipt_refinancing,
	quote_capital_payment,
	quote_early_full_settlement,
	quote_early_installments,
	reverse_refinancing_formalization,
	reverse_refinancing_operation_from_receipt,
)
from qota.collections.doctype.pos_terminal.pos_terminal import validate_active_terminal_for_payment
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import validate_movement_time
from qota.common.dates import local_now, local_today
from qota.common.events import queue_domain_event
from qota.common.files import validate_private_supporting_attachment
from qota.common.home import read_rows
from qota.common.money import to_decimal
from qota.common.naming import next_document_name
from qota.common.transactions import (
	DocumentWithProtectedChildren,
	assert_execution_capability,
	authorized_execution_plan,
	block_document_rename,
	canonical_payload_digest,
	get_active_capability,
	isolated_savepoint,
	reject_direct_submitted_insert,
	validate_child_row_provenance,
)
from qota.service_management.doctype.service_status_cycle.service_status_cycle import (
	get_uncovered_reconnection_obligations,
	validate_receipt_reconnection_reversal,
)
from qota.treasury.doctype.cash_session.cash_session import (
	get_and_lock_active_cash_session,
	lock_cash_sessions,
	sync_open_session_non_cash_summary,
)
from qota.treasury.doctype.treasury_account.treasury_account import get_authorized_treasury_account
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import (
	get_container_balances,
	record_treasury_movement,
)
from qota.treasury.doctype.treasury_opening_balance.treasury_opening_balance import (
	get_confirmed_bank_opening_balance,
)
from qota.treasury.doctype.treasury_period_lock.treasury_period_lock import assert_period_open
from qota.treasury.doctype.treasury_settings.treasury_settings import (
	assert_treasury_enabled,
	is_treasury_enabled,
)
from qota.common.transactions import block_finalized_document_trash

ALLOWED_MODES_OF_PAYMENT = (
	"Cash",
	"Bank Deposit",
	"Card",
	"Cash and Bank Deposit",
	"Cash and Card",
)
CASH_MODES = ("Cash", "Cash and Bank Deposit", "Cash and Card")
BANK_DEPOSIT_MODES = ("Bank Deposit", "Cash and Bank Deposit")
CARD_MODES = ("Card", "Cash and Card")
LEGACY_BANK_MODES = ("Bank Transfer", "Check")
LEGACY_CARD_MODES = ("Credit Card",)

REFINANCING_OP_TYPES = (
	"None",
	"Down Payment Formalization",
	"Early Installment Payment",
	"Capital Payment",
	"Early Full Settlement",
)

# Desk renders these rows from the actual operation fields. They are excluded
# from settlement and persistence as independent payment items.
OPERATION_DISPLAY_CONCEPTS = {
	"Monthly Advance",
	"Down Payment",
	"Late Payment Surcharge",
	*REFINANCING_OP_TYPES[2:],
}

_RECEIPT_DOCTYPE = "Payment Receipt"
_receipt_command = ContextVar("qota_receipt_command", default=None)
_receipt_persistence = ContextVar("qota_receipt_persistence", default=None)
_TENDER_BREAKDOWN_FIELDS = (
	"receipt_operation_type",
	"cash_portion_total",
	"non_cash_portion_total",
	"bank_deposit_amount",
	"card_amount",
	"mode_of_payment",
	"legacy_mode_of_payment",
	"is_historical_migrated",
	"net_cash_retained",
	"surplus_retained_amount",
	"settlement_snapshot",
	"advance_applied_total",
	"available_credit_applied",
	"total_to_pay",
)


def _parse_cash_amount(value, quantum: Decimal) -> Decimal:
	"""Validate the unrounded amount before Frappe coerces any monetary fields."""
	if isinstance(value, str) and re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]+)?", value):
		try:
			amount = Decimal(value)
			if amount.as_tuple().exponent >= quantum.as_tuple().exponent and to_decimal(float(amount), quantum) == amount:
				return amount.quantize(quantum)
		except (InvalidOperation, OverflowError):
			pass
	frappe.throw(
		_("Enter a valid nonnegative amount using at most {0} decimal places.").format(-quantum.as_tuple().exponent)
	)


def _obligation_key(row):
	return row.get("debt_id") or row.get("debt_ledger_entry")


def _regularization_order_key(entry):
	return (
		period_sort_key(entry.get("billing_period")),
		getdate(entry.get("due_date")) if entry.get("due_date") else date.max,
		str(entry.get("creation") or ""),
		entry.get("debt_id") or entry.get("name") or "",
	)


def _group_receipt_debts(debts: list[dict], quantum: Decimal, charge_mode: str = "Per Period") -> list[dict]:
	"""Return operational collection lines for open monthly bills and (when Consolidated) independent regularizations."""
	bill_groups = {}
	reg_groups = {}
	lines = []
	for debt in debts:
		bill = debt.get("monthly_bill_group")
		if bill:
			if bill not in bill_groups:
				bill_groups[bill] = {
					**debt,
					"debt_id": None,
					"regularization_group": None,
					"payment_concept": "Monthly Fee",
					"amount": Decimal(0),
				}
				lines.append(bill_groups[bill])
			bill_groups[bill]["amount"] += to_decimal(debt.amount, quantum)
			continue
		reg = debt.get("regularization_group")
		if charge_mode == "Consolidated" and reg:
			if reg not in reg_groups:
				reg_groups[reg] = {
					**debt,
					"debt_id": None,
					"monthly_bill_group": None,
					"regularization_group": reg,
					"payment_concept": "Regularization Adjustment",
					"description": _("Billing Adjustment {0}").format(reg),
					"amount": Decimal(0),
					"_periods": [],
					"_due_dates": [],
				}
				lines.append(reg_groups[reg])
			group = reg_groups[reg]
			group["amount"] += to_decimal(debt.amount, quantum)
			if debt.get("billing_period"):
				group["_periods"].append(debt["billing_period"])
			if debt.get("due_date"):
				group["_due_dates"].append(getdate(debt["due_date"]))
			continue
		lines.append({**debt, "regularization_group": None})
	for line in bill_groups.values():
		line["amount"] = float(line["amount"])
	for line in reg_groups.values():
		line["amount"] = float(line["amount"])
		periods = sorted(dict.fromkeys(line.pop("_periods")), key=period_sort_key)
		due_dates = line.pop("_due_dates")
		if len(periods) > 1:
			line["billing_period"] = f"{periods[0]} .. {periods[-1]}"
		elif periods:
			line["billing_period"] = periods[0]
		if due_dates:
			line["due_date"] = min(due_dates)
	return lines


def get_tender_breakdown(receipt, quantum: Decimal) -> dict[str, Decimal | str]:
	"""Return exact external tender components and credit application for a receipt."""
	zero = Decimal("0").quantize(quantum)
	op_type = (receipt.get("receipt_operation_type") or "").strip()
	credit_applied = to_decimal(receipt.get("available_credit_applied"), quantum)
	if op_type == "Credit Application":
		return {
			"operation_type": "Credit Application",
			"cash": zero,
			"bank_deposit": zero,
			"card": zero,
			"legacy_non_cash": zero,
			"non_cash": zero,
			"external_total": zero,
			"credit_applied": credit_applied,
		}

	cash = to_decimal(receipt.get("cash_portion_total"), quantum)
	bd = to_decimal(receipt.get("bank_deposit_amount"), quantum)
	card = to_decimal(receipt.get("card_amount"), quantum)
	recorded_non_cash = to_decimal(receipt.get("non_cash_portion_total"), quantum)
	legacy_non_cash = zero

	mode = (receipt.get("mode_of_payment") or "").strip()
	legacy_mode = (receipt.get("legacy_mode_of_payment") or "").strip()
	tender = to_decimal(receipt.get("net_cash_retained"), quantum)
	if receipt.get("surplus_retained_amount") and mode in ("", "Cash"):
		cash = tender or cash

	if any((cash, bd, card, recorded_non_cash)):
		if bd == zero and card == zero and recorded_non_cash > zero:
			if mode in CARD_MODES or legacy_mode in LEGACY_CARD_MODES:
				card = recorded_non_cash
			elif mode in BANK_DEPOSIT_MODES and not cint(receipt.get("is_historical_migrated")):
				bd = recorded_non_cash
			else:
				legacy_non_cash = recorded_non_cash
		non_cash = (bd + card + legacy_non_cash).quantize(quantum)
	else:
		# Historical fallback when scalar portion fields were not populated
		if (
			not receipt.get("settlement_snapshot")
			and not any((
				tender,
				to_decimal(receipt.get("advance_applied_total"), quantum),
				credit_applied,
			))
		):
			tender = to_decimal(receipt.get("total_to_pay"), quantum)
		eff_mode = legacy_mode or mode
		if eff_mode in LEGACY_CARD_MODES or eff_mode == "Card":
			card = tender
		elif eff_mode in LEGACY_BANK_MODES:
			legacy_non_cash = tender
		elif eff_mode == "Bank Deposit":
			bd = tender
		elif eff_mode in ("", "Cash"):
			cash = tender
		non_cash = (bd + card + legacy_non_cash).quantize(quantum)

	external_total = (cash + non_cash).quantize(quantum)
	resolved_type = "Credit Application" if external_total == zero and credit_applied > zero else "Collection"
	return {
		"operation_type": resolved_type,
		"cash": cash,
		"bank_deposit": bd,
		"card": card,
		"legacy_non_cash": legacy_non_cash,
		"non_cash": non_cash,
		"external_total": external_total,
		"credit_applied": credit_applied,
	}


def get_receipt_tender_breakdown(receipt, quantum: Decimal) -> tuple[Decimal, Decimal, Decimal]:
	"""Read net cash and non-cash tender (3-tuple signature preserved for consumers)."""
	zero = Decimal("0").quantize(quantum)
	parts = get_tender_breakdown(receipt, quantum)
	return parts["cash"], parts["non_cash"], zero


def get_collection_totals(start_date, end_date, quantum: Decimal) -> dict:
	"""Sum paid tender and credit-only applications in the caller's read scope."""
	rows = read_rows(
		_RECEIPT_DOCTYPE, ("payment_date", *_TENDER_BREAKDOWN_FIELDS),
		{"docstatus": 1, "status": "Paid",
		 "payment_date": ["between", [f"{start_date} 00:00:00", f"{end_date} 23:59:59.999999"]]},
		order_by=None, limit_page_length=0,
	)
	if rows is None:
		return {}
	totals = dict(today=Decimal(0), month=Decimal(0), credit_today=Decimal(0), credit_month=Decimal(0))
	for row in rows:
		tender = get_tender_breakdown(row, quantum)
		is_credit = tender["operation_type"] == "Credit Application"
		amount = tender["credit_applied"] if is_credit else tender["external_total"]
		totals["credit_month" if is_credit else "month"] += amount
		if getdate(row.payment_date) == end_date:
			totals["credit_today" if is_credit else "today"] += amount
	return totals


def get_cash_session_non_cash_summaries(
	sessions,
	quantums: dict[str, Decimal],
	visible_bank_accounts=None,
) -> dict[str, dict | None]:
	"""Owner batch projection of informational non-cash tender by Cash Session.

	Preserves native Frappe read/field permissions and bank-account User Permission scoping.
	"""
	if not sessions:
		return {}
	session_map = (
		sessions
		if isinstance(sessions, dict)
		else {str(s): frappe._dict(name=str(s), collection_point=None) for s in sessions if s}
	)
	rows = read_rows(
		_RECEIPT_DOCTYPE,
		("cash_session", "collection_point", "bank_account", *_TENDER_BREAKDOWN_FIELDS),
		{"docstatus": 1, "status": "Paid", "cash_session": ["in", list(session_map)]},
		order_by=None,
		limit_page_length=0,
	)
	if rows is None:
		return dict.fromkeys(session_map, None)

	accum: dict[str, dict[str, Decimal]] = {}
	for sname in session_map:
		q = quantums[sname]
		z = Decimal("0").quantize(q)
		accum[sname] = {
			"total_amount": z,
			"bank_deposit": z,
			"card": z,
			"legacy_non_cash": z,
		}

	for row in rows:
		sname = row.cash_session
		expected_point = getattr(session_map[sname], "collection_point", None)
		if expected_point and row.collection_point != expected_point:
			continue
		if visible_bank_accounts is not None and row.bank_account and row.bank_account not in visible_bank_accounts:
			continue
		q = quantums[sname]
		parts = get_tender_breakdown(row, q)
		acc = accum[sname]
		acc["total_amount"] = (acc["total_amount"] + parts["non_cash"]).quantize(q)
		acc["bank_deposit"] = (acc["bank_deposit"] + parts["bank_deposit"]).quantize(q)
		acc["card"] = (acc["card"] + parts["card"]).quantize(q)
		acc["legacy_non_cash"] = (acc["legacy_non_cash"] + parts["legacy_non_cash"]).quantize(q)

	summaries: dict[str, dict | None] = {}
	for sname, acc in accum.items():
		q = quantums[sname]
		z = Decimal("0").quantize(q)
		by_method: list[dict] = []
		if acc["bank_deposit"] > z:
			by_method.append({"payment_method": "Bank Deposit", "amount": str(acc["bank_deposit"])})
		if acc["card"] > z:
			by_method.append({"payment_method": "Card", "amount": str(acc["card"])})
		if acc["legacy_non_cash"] > z:
			by_method.append({"payment_method": "Legacy Non-Cash", "amount": str(acc["legacy_non_cash"])})
		summaries[sname] = {
			"total_amount": acc["total_amount"],
			"bank_deposit": acc["bank_deposit"],
			"card": acc["card"],
			"legacy_non_cash": acc["legacy_non_cash"],
			"by_method": by_method,
		}
	return summaries


def get_cash_session_non_cash_totals(sessions, quantums, visible_bank_accounts) -> dict:
	"""Read non-cash tender totals by authorized cash session, preserving the bank account scope."""
	summaries = get_cash_session_non_cash_summaries(sessions, quantums, visible_bank_accounts)
	return {
		sname: (None if summary is None else summary["total_amount"])
		for sname, summary in summaries.items()
	}


def _current_non_cash_projection(receipt, quantum: Decimal) -> dict:
	"""Read current tender after serializing with payments and close on this session."""
	sname = receipt.cash_session
	collection_point = receipt.collection_point
	lock_cash_sessions([sname])
	zero = Decimal("0").quantize(quantum)
	rows = frappe.db.get_values(
		_RECEIPT_DOCTYPE,
		{"docstatus": 1, "status": "Paid", "cash_session": sname},
		["collection_point", *_TENDER_BREAKDOWN_FIELDS],
		as_dict=True, for_update=True,
	)
	total_dec = zero
	bd_dec = zero
	card_dec = zero
	legacy_dec = zero
	for row in rows:
		if collection_point and row.get("collection_point") and row["collection_point"] != collection_point:
			continue
		parts = get_tender_breakdown(row, quantum)
		total_dec = (total_dec + parts["non_cash"]).quantize(quantum)
		bd_dec = (bd_dec + parts["bank_deposit"]).quantize(quantum)
		card_dec = (card_dec + parts["card"]).quantize(quantum)
		legacy_dec = (legacy_dec + parts["legacy_non_cash"]).quantize(quantum)
	by_method: list[dict] = []
	if bd_dec > zero:
		by_method.append({"payment_method": "Bank Deposit", "amount": str(bd_dec)})
	if card_dec > zero:
		by_method.append({"payment_method": "Card", "amount": str(card_dec)})
	if legacy_dec > zero:
		by_method.append({"payment_method": "Legacy Non-Cash", "amount": str(legacy_dec)})
	return {"total_amount": str(total_dec), "by_method": by_method}


def _premises_location(premises: str | None, *, translated=True) -> str:
	if not premises:
		return ""
	location = frappe.db.get_value(
		"Premises", premises, ["sector", "block", "house_number", "address_reference"], as_dict=True
	)
	if not location:
		return ""
	parts = []
	if location.sector:
		parts.append((_("Sector {0}") if translated else "Sector {0}").format(location.sector))
	if location.block:
		parts.append((_("Block {0}") if translated else "Block {0}").format(location.block))
	if location.house_number:
		parts.append((_("House Number {0}") if translated else "House Number {0}").format(location.house_number))
	if location.address_reference:
		parts.append(location.address_reference)
	return ", ".join(parts)


def _receipt_replay(doc, raw):
	from qota.common.home import can_read_fields

	result = json.loads(raw) if raw else {"name": doc.name, "status": doc.status}
	if not can_read_fields(doc.doctype, [key for key in result if doc.meta.has_field(key)]):
		raise frappe.PermissionError
	return result


def _check_action_idempotency(
	doc: Document | None,
	action_slot: str,
	request_id: str | None,
	payload_hash: str,
	*, current=False,
) -> dict | None:
	"""Check separate per-action request slot before expected_modified."""
	if not request_id:
		return None
	req_field = f"{action_slot}_request_id"
	hash_field = f"{action_slot}_payload_hash"
	res_field = f"{action_slot}_result_json"

	if doc is not None and not current:
		stored_id = doc.get(req_field)
		if stored_id and stored_id == request_id:
			doc.check_permission("read")
			if doc.get(hash_field) != payload_hash:
				frappe.throw(
					_("Request ID '{0}' was already used on {1} with different parameters.").format(
						request_id, doc.name
					)
				)
			raw = doc.get(res_field)
			return _receipt_replay(doc, raw)

	existing = frappe.db.get_value(
		"Payment Receipt",
		{req_field: request_id},
		["*"],
		as_dict=True, for_update=current,
	)
	if existing:
		winner = frappe.get_doc({"doctype": "Payment Receipt", **existing})
		winner.check_permission("read")
		if action_slot != "create":
			winner.check_permission(action_slot)
		if doc is not None and existing.name != doc.name:
			frappe.throw(
				_("Request ID '{0}' was already used on Payment Receipt {1}.").format(
					request_id, existing.name
				)
			)
		if existing.get(hash_field) != payload_hash:
			frappe.throw(
				_("Request ID '{0}' was already used on {1} with different parameters.").format(
					request_id, existing.name
				)
			)
		raw = existing.get(res_field)
		return _receipt_replay(winner, raw)
	return None


def _recover_receipt_collision(exc, action, request_id, payload_hash, doc=None):
	"""Only recover the winning slot after the entire losing savepoint was unwound."""
	# MariaDB may report either Frappe's field-level index or the named constraint.
	key = str(exc.args[1]).rsplit("for key ", 1)[-1].strip("'`").split(".")[-1] if len(exc.args) > 1 else None
	if not exc.args or exc.args[0] != 1062 or key not in {f"uniq_pr_{action}_req_id", f"{action}_request_id"}:
		raise exc
	result = _check_action_idempotency(doc, action, request_id, payload_hash, current=True)
	if result is None:
		raise exc
	return result


def _require_receipt_request_id(request_id: str | None) -> str:
	value = (request_id or "").strip()
	if not value:
		frappe.throw(_("Request ID is required."))
	return value


def _persist_request_slot(doc: Document, action_slot: str, request_id: str | None, payload_hash: str, result: dict) -> None:
	if not request_id:
		return
	doc._persist_owned_fields(
		{
			f"{action_slot}_request_id": request_id,
			f"{action_slot}_payload_hash": payload_hash,
			f"{action_slot}_result_json": json.dumps(result, sort_keys=True),
		},
	)


def on_doctype_update() -> None:
	frappe.db.add_index(
		"Payment Receipt",
		["service_contract", "docstatus", "status"],
		"pr_contract_status_idx",
	)
	for slot in ("create", "submit", "cancel"):
		frappe.db.add_unique(
			"Payment Receipt",
			[f"{slot}_request_id"],
			f"uniq_pr_{slot}_req_id",
		)


class PaymentReceipt(DocumentWithProtectedChildren):
	"""Coordinate settlement, credit applications, tender and refinancing for one receipt."""

	_execution_issuer = object()

	def onload(self):
		# Match the complete generated location before localizing a historical snapshot.
		if self.docstatus and "Block " in (self.premises_location or "") and self.premises and frappe.has_permission(
			"Premises", "read", doc=self.premises
		):
			if self.premises_location == _premises_location(self.premises, translated=False):
				self.set_onload("localized_location", _premises_location(self.premises))

	def _sync_session_projection(self, quantum):
		action = "submit" if cint(self.docstatus) == 1 else "cancel"
		cap = assert_execution_capability(self, action=action, operation=f"{action}_payment_receipt")
		summary = _current_non_cash_projection(self, quantum)
		with cap.authorize_effect(self, self._execution_issuer, "Cash Session", (self.cash_session, summary)):
			sync_open_session_non_cash_summary(self.cash_session, summary, receipt=self)

	def _post_tender(self, **movement):
		action = "submit" if cint(self.docstatus) == 1 else "cancel"
		cap = assert_execution_capability(self, action=action, operation=f"{action}_payment_receipt")
		effect = tuple(movement.get(field) for field in (
			"movement_type", "container_type", "container_name", "amount", "physical_delta",
			"cash_session", "posting_date", "cash_received", "change_returned",
		))
		with cap.authorize_effect(self, self._execution_issuer, "Treasury Ledger Entry", effect):
			record_treasury_movement(receipt=self, **movement)

	def autoname(self) -> None:
		self.name = next_document_name(self)

	def before_rename(self, *args, **kwargs):
		block_document_rename(self)

	def before_insert(self) -> None:
		reject_direct_submitted_insert(self)
		# A source cancellation checks receipt references under the contract lock.
		# Acquire that lock before the draft and its child rows are inserted.
		if self.service_contract:
			is_treasury_enabled(for_financial_operation=True)
			frappe.db.get_value("Service Contract", self.service_contract, "name", for_update=True)

	def db_insert(self, *args, **kwargs):
		reject_direct_submitted_insert(self)
		return super().db_insert(*args, **kwargs)

	def _submit(self):
		if get_active_capability(self) is not None:
			return super()._submit()
		if getattr(frappe.local, "request", None):
			frappe.throw(
				_("Direct submit on Payment Receipt is not permitted. Use the authorized server operation."),
				frappe.PermissionError,
			)
		# Trusted Python callers use exactly the same persisted draft, permission,
		# version, snapshot and request slot as Desk. Never sign caller-supplied fields.
		if not self.name or not self.modified or self.is_new():
			raise frappe.PermissionError
		submit_payment_receipt(
			self.name, expected_modified=str(self.modified),
			request_id=f"DOCUMENT-SUBMIT:{self.name}:{self.modified}",
			cash_confirmation=self.__dict__.get("__cash_confirmation"),
		)
		self.reload()
		return self

	def _save(self, *args, **kwargs):
		if cint(self.docstatus):
			command = _receipt_command.get()
			cap = get_active_capability(self)
			if not command or command[0] is not self or not cap or cap.payload_digest != canonical_payload_digest(command[1:]):
				raise frappe.PermissionError
		if cint(self.docstatus) == 2:
			assert_execution_capability(
				self, action="cancel", operation="cancel_payment_receipt", expected_to_docstatus=2,
				start=True,
			)
		elif cint(self.docstatus) == 1:
			assert_execution_capability(
				self, action="submit", operation="submit_payment_receipt", expected_to_docstatus=1,
				start=True,
			)
		token = _receipt_persistence.set(self)
		try:
			return super()._save(*args, **kwargs)
		finally:
			_receipt_persistence.reset(token)

	def db_update(self):
		if _receipt_persistence.get() is not self:
			frappe.throw(_("Payment Receipt changes require the document lifecycle."), frappe.PermissionError)
		return super().db_update()

	def db_set(self, *args, **kwargs):
		if cint(frappe.db.get_value(self.doctype, self.name, "docstatus", for_update=True)):
			frappe.throw(_("Submitted Payment Receipts cannot be edited."), frappe.PermissionError)
		return super().db_set(*args, **kwargs)

	def _persist_owned_fields(self, fields, *, update_modified=False):
		return super().db_set(fields, update_modified=update_modified)

	def before_update_after_submit(self) -> None:
		frappe.throw(
			_("Submitted Payment Receipts cannot be edited."),
			frappe.PermissionError,
		)

	def load_from_db(self):
		if self.flags.for_update:
			contract = frappe.db.get_value(self.doctype, self.name, "service_contract")
			if contract:
				is_treasury_enabled(for_financial_operation=True)
				lock_contract_obligations_and_sources(contract)
			result = super().load_from_db()
			if self.service_contract != contract:
				frappe.throw(_("Payment Receipt {0} was modified concurrently. Reload and retry.").format(self.name))
			return result
		return super().load_from_db()

	def load_doc_before_save(self, *, raise_exception: bool = False):
		self.flags.treasury_active = is_treasury_enabled(for_financial_operation=True)
		super().load_doc_before_save(raise_exception=raise_exception)
		previous = self.get_doc_before_save()
		if cint(self.docstatus) in (1, 2) and previous and self.service_contract != previous.service_contract:
			frappe.throw(_("Payment Receipt {0} was modified concurrently. Reload and retry.").format(self.name))

	def _validate_historical_markers(self) -> None:
		if getattr(frappe.flags, "in_patch", False):
			return
		# Release evidence belongs exclusively to historical submitted receipts.
		previous = self.get_doc_before_save()
		if self.is_new() or not previous or not cint(previous.docstatus):
			for item in self.get("payment_items") or []:
				if item.get("legacy_advance_release_from") or flt(item.get("legacy_advance_released_amount")):
					frappe.throw(_("Historical migration fields are immutable."))
		historical_fields = (
			"is_historical_migrated",
			"legacy_mode_of_payment",
			"legacy_origin_evidence",
			"legacy_accreditation_verified",
			"legacy_accreditation_evidence",
			"deposit_application_key",
			"deposit_reversal_key",
			"deposit_application_state",
		)
		if self.is_new() or cint(self.docstatus) == 0:
			for field in historical_fields:
				val = self.get(field)
				if cint(val) if field in ("is_historical_migrated", "legacy_accreditation_verified") else bool((val or "").strip()):
					frappe.throw(
						_("Field '{0}' is system-managed and cannot be set on new or draft Payment Receipts.").format(
							field
						)
					)
			if self.amended_from:
				for field in historical_fields:
					self.set(field, 0 if field in ("is_historical_migrated", "legacy_accreditation_verified") else None)
		else:
			prev = self.get_doc_before_save()
			if prev:
				for field in (
					"is_historical_migrated",
					"legacy_mode_of_payment",
					"legacy_origin_evidence",
					"legacy_accreditation_verified",
					"legacy_accreditation_evidence",
				):
					if prev.get(field) != self.get(field):
						frappe.throw(_("Historical migration fields are immutable."))

	def _historical_bank_origin(self, amount: Decimal, quantum: Decimal) -> dict:
		"""Verify cutover evidence provisioned by migration for a previously formalized receipt."""
		origin = frappe.parse_json(self.legacy_origin_evidence or "{}")
		cutoff = get_global_default("qota_historical_receipt_cutoff")
		if (
			not isinstance(origin, dict)
			or not cutoff
			or not cint(self.is_historical_migrated)
			or self.legacy_mode_of_payment not in LEGACY_BANK_MODES
			or origin.get("receipt") != self.name
			or origin.get("contract") != self.service_contract
			or origin.get("mode") != self.legacy_mode_of_payment
			or cint(origin.get("docstatus")) != 1
			or origin.get("cutoff") != cutoff
			or not origin.get("formalized_at")
			or get_datetime(origin["formalized_at"]) > get_datetime(cutoff)
			or to_decimal(origin.get("amount"), quantum) != amount
			or amount < quantum
		):
			frappe.throw(_("Historical bank receipt {0} lacks verified cutover provenance.").format(self.name))
		return origin

	def _verify_historical_bank_accreditation(self, amount: Decimal, quantum: Decimal) -> None:
		origin = self._historical_bank_origin(amount, quantum)
		evidence = frappe.parse_json(self.legacy_accreditation_evidence or "{}")
		if (
			not cint(self.legacy_accreditation_verified)
			or not isinstance(evidence, dict)
			or evidence.get("origin_digest") != canonical_payload_digest(origin)
			or to_decimal(evidence.get("amount"), quantum) != amount
			or not all(evidence.get(key) for key in (
				"bank_account", "reference", "date", "attachment", "file_digest", "verified_by",
				"verified_at", "verification_note",
			))
		):
			frappe.throw(
				_("Historical bank receipt {0} lacks verified accreditation provenance and evidence.").format(
					self.name
				)
			)
		attachment = validate_private_supporting_attachment(
			evidence["attachment"], field_label=_("Historical Accreditation Attachment")
		)
		if _historical_accreditation_file_digest(attachment) != evidence["file_digest"]:
			frappe.throw(_("Historical accreditation evidence has changed."))

	def validate(self) -> None:
		self._validate_historical_markers()
		prev = self.get_doc_before_save()
		for action in ("create", "submit", "cancel"):
			for suffix in ("request_id", "payload_hash", "result_json"):
				field = f"{action}_{suffix}"
				if (self.get(field) or "") != ((prev.get(field) or "") if prev else ""):
					frappe.throw(_("Payment Receipt request identity is system-managed."), frappe.PermissionError)
		frozen = bool(prev and cint(prev.docstatus) != 0)
		for table_field, child_dt in (
			("payment_items", "Payment Receipt Item"),
			("early_installments", "Payment Receipt Early Installment"),
			("advance_estimated_periods", "Payment Receipt Advance Period"),
			("advance_eligible_concepts", "Payment Receipt Advance Concept"),
		):
			validate_child_row_provenance(self, table_field, child_dt, frozen=frozen)
		submitting = cint(self.docstatus) == 1
		self.flags.treasury_active = is_treasury_enabled(for_financial_operation=True)
		self._validate_contract(for_update=submitting)
		if not submitting:
			if self.flags.treasury_active:
				get_and_lock_active_cash_session(require_current_day=True, current=True)
			self.cash_session = None
			self.collection_point = None
		if submitting and getdate(self.payment_date) > local_today():
			frappe.throw(_("Payment Date cannot be in the future."))
		if submitting:
			expire_overdue_proposals(self.service_contract)
		self._validate_and_compute_all()
		self.status_update()

	def _validate_contract(self, *, for_update: bool = False) -> None:
		if not self.service_contract:
			frappe.throw(_("Service Contract is required."))
		frappe.has_permission("Service Contract", "read", doc=self.service_contract, throw=True)
		sc = frappe.db.get_value(
			"Service Contract",
			self.service_contract,
			["docstatus", "status", "subscriber", "premises", "full_name"],
			as_dict=True,
			for_update=for_update,
		)
		if not is_open_contract(sc):
			frappe.throw(
				_("Service Contract {0} must be submitted and not Closed or Cancelled.").format(
					self.service_contract
				)
			)
		self.subscriber = sc.subscriber
		self.premises = sc.premises
		self.full_name = sc.full_name
		self.premises_location = _premises_location(sc.premises)

	def _validate_and_compute_all(self, *, preview: bool = False) -> bool:
		quantum, _prec = get_currency_quantum()
		zero = Decimal("0").quantize(quantum)
		cfg = get_collections_settings()
		allow_partial = bool(cint(cfg.allow_partial_payments))
		pay_dt = getdate(self.payment_date or local_today())

		ref_op = self.refinancing_operation_type or "None"
		self.refinancing_operation_type = ref_op
		if ref_op not in REFINANCING_OP_TYPES:
			frappe.throw(_("Invalid Refinancing Operation Type '{0}'.").format(ref_op))

		# 1. Resolve and validate payment_items
		self.payment_items = [
			item
			for item in self.payment_items or []
			if item.debt_ledger_entry
			or item.monthly_bill_group
			or item.regularization_group
			or item.payment_concept not in OPERATION_DISPLAY_CONCEPTS
		]
		submitting = cint(self.docstatus) == 1
		charge_mode = get_regularization_charge_mode()
		pending = _read_pending_balances(
			self.service_contract, self.payment_date, lock=submitting, project_late=False
		)
		self.current_debt = float(to_decimal(pending["current_debt"], quantum))
		pending_by_id = {_obligation_key(debt): debt for debt in pending["debts"]}
		self._expand_grouped_selections(pending["debts"], quantum)

		selected_by_concept: dict[str, dict[str, Decimal]] = {}
		selected_by_bill_group: dict[str, Decimal] = {}
		selected_by_reg_group: dict[str, Decimal] = {}
		seen_dles: set[str] = set()
		items_total = zero
		projected_surcharges_total = zero
		late_debts = {}
		fee_sources = get_monthly_fee_sources({
			row.monthly_bill_group for row in pending["debts"] if row.monthly_bill_group
		})

		assert_no_direct_monthly_advance_on_receipt(
			self.use_available_advance,
			self.advance_to_apply_amount,
			[item.requested_advance_amount for item in (self.payment_items or [])],
			quantum,
		)

		for item in self.payment_items or []:
			self.resolve_item_debt(item)
			if not item.debt_ledger_entry:
				frappe.throw(_("Each payment obligation must refer to an eligible Debt Ledger Entry."))
			amt_dec = to_decimal(item.amount, quantum)
			if amt_dec < quantum:
				frappe.throw(_("Every Payment Receipt Item must have an amount greater than zero."))
			item.amount = float(amt_dec)

			selection = pending_by_id.get(item.debt_ledger_entry)
			if not selection:
				reject_unavailable_obligation(self.service_contract, item.debt_ledger_entry)
			dle = selection
			key = dle.name
			if key in seen_dles:
				frappe.throw(_("Duplicate obligation {0} in Payment Items.").format(dle.name))
			seen_dles.add(key)
			out_dec = to_decimal(selection.amount, quantum)
			if out_dec < quantum:
				frappe.throw(_("Obligation {0} is already fully settled.").format(dle.name))
			if amt_dec > out_dec:
				frappe.throw(
					_("Payment amount ({0}) exceeds outstanding balance ({1}) on {2}.").format(
						amt_dec, out_dec, dle.name
					)
				)
			item.payment_concept = dle.entry_type
			item.monthly_bill_group = selection.monthly_bill_group
			item.regularization_group = (
				selection.regularization_group
				if charge_mode == "Consolidated" and selection.regularization_group
				else None
			)
			item.billing_period = selection.billing_period
			item.due_date = selection.due_date
			item.original_outstanding = float(out_dec)
			item.is_partial_payment = 1 if amt_dec < out_dec else 0
			concept = "Monthly Fee" if item.monthly_bill_group else dle.entry_type
			selected_by_concept.setdefault(concept, {})[key] = amt_dec
			if item.monthly_bill_group:
				selected_by_bill_group[item.monthly_bill_group] = (
					selected_by_bill_group.get(item.monthly_bill_group, zero) + amt_dec
				).quantize(quantum)
			if item.regularization_group:
				selected_by_reg_group[item.regularization_group] = (
					selected_by_reg_group.get(item.regularization_group, zero) + amt_dec
				).quantize(quantum)
			items_total = (items_total + amt_dec).quantize(quantum)

			if item.monthly_bill_group:
				late_debt = dle.name if dle.entry_type == "Monthly Fee" else fee_sources.get(item.monthly_bill_group)
				if late_debt:
					late_debts[late_debt] = (item.monthly_bill_group, item.billing_period)

		late_quotes = []
		late_lines = []
		quotes = project_monthly_bill_late_surcharges_batch(late_debts, pay_dt)
		for debt in sorted(late_debts):
			closed_amount = zero
			for charge in quotes.get(debt, []):
				closed_amount += to_decimal(charge["amount"], quantum)
			if closed_amount:
				bill, period = late_debts[debt]
				late_quotes.append((debt, str(closed_amount)))
				late_lines.append({"bill": bill, "period": period, "amount": float(closed_amount)})
				projected_surcharges_total += closed_amount
		self.flags.late_charge_debts = sorted(late_debts)
		self.flags.late_surcharge_lines = late_lines
		self.late_surcharge_breakdown = json.dumps(late_lines) if late_lines else None

		for concept, payments in selected_by_concept.items():
			validate_chronological_settlement(
				self.service_contract, concept, payments, quantum, for_update=submitting
			)

		self.validate_reconnection_fee_eligibility(quantum)

		# 2. Validate Refinancing Operation (if selected)
		ref_op_amount = zero
		if ref_op != "None":
			ref_op_amount = self._validate_refinancing_operation(quantum, pay_dt)
		else:
			self.debt_refinancing = None
			self.refinancing_operation_amount = 0.0
			self.early_installments = []

		# 3. Validate Advance Deposit (A)
		adv_deposit = to_decimal(self.advance_deposit_amount or 0, quantum)
		if adv_deposit < zero:
			frappe.throw(_("Advance Deposit Amount cannot be negative."))
		self.advance_deposit_amount = float(adv_deposit)
		self._validate_estimated_periods(adv_deposit, quantum, pay_dt)

		if not preview and not self.payment_items and ref_op == "None" and adv_deposit < quantum:
			frappe.throw(
				_("Add at least one obligation, advance deposit, or refinancing operation to the Payment Receipt.")
			)

		# 4. Economic quadrature: S = O + M + R; 0 <= C <= min(S, avail_credit); E = S - C + A
		balances = get_contract_balance_breakdown(self.service_contract, lock=submitting)
		avail_adv, avail_credit = balances[MONTHLY_ADVANCE], balances[AVAILABLE_CREDIT]
		self.available_advance_balance = float(avail_adv)
		self.available_credit_balance = float(avail_credit)
		self.unclassified_balance = float(balances[None])
		self.available_credit_application = cfg.available_credit_application
		total_settled = (items_total + projected_surcharges_total + ref_op_amount).quantize(quantum)
		credit = self._available_credit_to_apply(total_settled, avail_credit, quantum)
		total_obligation_external = (total_settled - credit).quantize(quantum)
		if not allow_partial and total_obligation_external > zero:
			for item in self.payment_items or []:
				if cint(item.is_partial_payment):
					frappe.throw(
						_(
							"Partial payments are disabled in Collections Settings. "
							"Obligation {0} requires full settlement ({1}) when paying with external funds."
						).format(item.debt_ledger_entry, item.original_outstanding)
					)
			for bill, paid_sum in selected_by_bill_group.items():
				expected_sum = sum(
					(to_decimal(d.amount, quantum) for d in pending["debts"] if d.monthly_bill_group == bill),
					zero,
				).quantize(quantum)
				if paid_sum < expected_sum:
					frappe.throw(
						_(
							"Partial payments are disabled in Collections Settings. "
							"Monthly Bill {0} requires full settlement ({1}) when paying with external funds."
						).format(bill, expected_sum)
					)
			for reg, paid_sum in selected_by_reg_group.items():
				expected_sum = sum(
					(to_decimal(d.amount, quantum) for d in pending["debts"] if d.regularization_group == reg),
					zero,
				).quantize(quantum)
				if paid_sum < expected_sum:
					frappe.throw(
						_(
							"Partial payments are disabled in Collections Settings. "
							"Billing Adjustment {0} requires full settlement ({1}) when paying with external funds."
						).format(reg, expected_sum)
					)

		credit_alloc = allocate_receipt_available_credit(
			applied_credit=credit,
			item_amounts=[to_decimal(item.amount, quantum) for item in (self.payment_items or [])],
			projected_surcharges_total=projected_surcharges_total,
			quantum=quantum,
		)
		for item, (item_credit, item_external) in zip(
			self.payment_items or [], credit_alloc["item_allocations"], strict=True
		):
			item.advance_portion = 0.0
			item.available_credit_portion = float(item_credit)
			item.cash_portion = float(item_external)

		self.surcharge_credit_applied = float(credit_alloc["surcharge_credit"])
		self.refinancing_credit_applied = float(credit_alloc["refinancing_credit"])
		self.available_credit_applied = float(credit)
		self.remaining_available_credit = float(avail_credit - credit)

		self.projected_late_surcharges_total = float(projected_surcharges_total)
		self.advance_applied_total = 0.0
		self.selected_obligations_total = float(items_total)

		external_required = (total_settled - credit + adv_deposit).quantize(quantum)
		self.total_settled = float(total_settled)
		self.total_to_pay = float((total_settled + adv_deposit).quantize(quantum))

		# Strict lock order on submit: acquire L10 (Cash Session / Collection Point) BEFORE L11a/L11b/L12a (Bank/POS/Deposit).
		session_doc = None
		if submitting and self.flags.treasury_active:
			session_doc = get_and_lock_active_cash_session(require_current_day=True, current=True)
			self.cash_session = session_doc.name
			self.collection_point = session_doc.collection_point
		elif submitting:
			self.cash_session = None
			self.collection_point = None

		cash_portion, bd_portion, card_portion = self._validate_and_normalize_payment_methods(
			external_required,
			quantum,
			preview=preview,
			submitting=submitting,
		)
		non_cash_portion = (bd_portion + card_portion).quantize(quantum)

		cash_confirmation_required = bool(
			cint(cfg.get("enable_change_calculation")) and cash_portion > zero
		)
		self._validate_cash_confirmation(cash_portion, quantum, cash_confirmation_required)
		self.net_cash_retained = float(cash_portion)
		if submitting:
			if cash_portion > zero:
				self.net_cash_retained = float(
					to_decimal(self.cash_received_amount, quantum)
					- to_decimal(self.change_returned_amount, quantum)
				)
			else:
				self.net_cash_retained = 0.0

		if submitting and session_doc is not None and cash_portion > zero:
			validate_movement_time(
				assert_treasury_enabled(), "Collection Point", session_doc.collection_point, getdate(self.payment_date),
				effective_at=self.payment_date, session=session_doc.name, label=_("Payment Date"),
			)
			change_dec = to_decimal(self.change_returned_amount, quantum)
			if change_dec > zero:
				cp_balances = get_container_balances(
					"Collection Point",
					session_doc.collection_point,
					session_doc.enablement_cycle,
					for_update=True,
				)
				cash_available = cp_balances["available_balance"] + to_decimal(self.cash_received_amount, quantum)
				if cash_available < change_dec:
					frappe.throw(
						_(
							"Insufficient available cash in Collection Point {0} ({1}) to return change of {2}."
						).format(session_doc.collection_point, cash_available, change_dec)
					)

		self.registered_at = local_now() if submitting else None
		self.unallocated_amount = self.new_advance_total = float(adv_deposit)
		self.remaining_advance_balance = float(avail_adv + adv_deposit)
		self._validate_settlement_snapshot(
			pending_by_id,
			late_quotes,
			charge_mode,
			quantum,
			cash_portion=cash_portion,
			bd_portion=bd_portion,
			card_portion=card_portion,
			non_cash_portion=non_cash_portion,
		)

		applied_to_current_debt = zero
		remaining_map = {k: to_decimal(v["amount"], quantum) for k, v in pending_by_id.items()}
		for item in self.payment_items or []:
			if (key := _obligation_key(item)) in remaining_map:
				out = remaining_map[key]
				app = min(to_decimal(item.amount, quantum), out).quantize(quantum)
				remaining_map[key] = (out - app).quantize(quantum)
				applied_to_current_debt = (applied_to_current_debt + app).quantize(quantum)

		self.total_pending = float(
			max(zero, (to_decimal(self.current_debt, quantum) - applied_to_current_debt).quantize(quantum))
		)

		return bool(cash_confirmation_required)

	def _expand_grouped_selections(self, debts: list[dict], quantum: Decimal) -> None:
		bill_groups = {}
		reg_groups = {}
		for entry in debts:
			if entry.monthly_bill_group:
				bill_groups.setdefault(entry.monthly_bill_group, []).append(entry)
			elif entry.regularization_group:
				reg_groups.setdefault(entry.regularization_group, []).append(entry)
		rows = list(self.payment_items or [])
		self.payment_items = []
		previous = self.get_doc_before_save()
		previous_items = {_obligation_key(item): item for item in previous.payment_items or []} if previous else {}
		for row in rows:
			if row.debt_ledger_entry or (not row.monthly_bill_group and not row.regularization_group):
				self.append("payment_items", row)
				continue
			requested = to_decimal(row.amount, quantum)
			remaining = requested
			if requested < quantum:
				frappe.throw(_("Every Payment Receipt Item must have an amount greater than zero."))
			if row.monthly_bill_group:
				components = sorted(
					bill_groups.get(row.monthly_bill_group, []),
					key=lambda entry: entry.payment_concept != "Monthly Fee",
				)
				for entry in components:
					paid = min(remaining, to_decimal(entry.amount, quantum))
					if paid < quantum:
						break
					item = self.append("payment_items", previous_items.get(_obligation_key(entry)) or {})
					item.debt_ledger_entry = entry.debt_id
					item.monthly_bill_group = entry.monthly_bill_group
					item.regularization_group = None
					item.amount = float(paid)
					item.description = entry.description
					remaining -= paid
				if remaining:
					frappe.throw(
						_("The selected monthly bill balance changed. Review the amount before confirming.")
					)
			else:
				components = sorted(
					reg_groups.get(row.regularization_group, []), key=_regularization_order_key
				)
				for entry in components:
					paid = min(remaining, to_decimal(entry.amount, quantum))
					if paid < quantum:
						break
					item = self.append("payment_items", previous_items.get(_obligation_key(entry)) or {})
					item.debt_ledger_entry = entry.debt_id
					item.monthly_bill_group = None
					item.regularization_group = row.regularization_group
					item.amount = float(paid)
					item.description = entry.description
					remaining -= paid
				if remaining:
					frappe.throw(
						_("The selected regularization balance changed. Review the amount before confirming.")
					)
		for index, row in enumerate(self.payment_items, 1):
			row.idx = index

	def _available_credit_to_apply(self, total: Decimal, available: Decimal, quantum: Decimal) -> Decimal:
		applied, normalized_requested = resolve_available_credit_application(
			total_settled=total,
			available_credit=available,
			application_mode=self.available_credit_application,
			requested_credit=self.requested_available_credit,
			quantum=quantum,
		)
		if self.available_credit_application == "Automatic":
			self.requested_available_credit = float(normalized_requested)
		return applied

	def _validate_and_normalize_payment_methods(
		self,
		external_required: Decimal,
		quantum: Decimal,
		*,
		preview: bool = False,
		submitting: bool = False,
	) -> tuple[Decimal, Decimal, Decimal]:
		zero = Decimal("0").quantize(quantum)

		# Full credit application (zero external tender)
		if external_required < quantum:
			self.receipt_operation_type = "Credit Application"
			self.mode_of_payment = ""
			self.bank_deposit = None
			self.bank_account = None
			self.bank_deposit_amount = 0.0
			self.pos_terminal = None
			self.card_amount = 0.0
			self.pos_reference = None
			self.reference_no = None
			self.supporting_attachment = None
			self.cash_portion_total = 0.0
			self.non_cash_portion_total = 0.0
			return zero, zero, zero

		self.receipt_operation_type = "Collection"
		mode = (self.mode_of_payment or "Cash").strip()
		if mode not in ALLOWED_MODES_OF_PAYMENT:
			frappe.throw(
				_("Invalid Mode of Payment '{0}'. Allowed modes: {1}.").format(
					mode, ", ".join(ALLOWED_MODES_OF_PAYMENT)
				)
			)
		self.mode_of_payment = mode

		# Reject cross-mode conflicting inputs explicitly
		if mode not in BANK_DEPOSIT_MODES and (
			(self.bank_deposit or "").strip() or to_decimal(self.bank_deposit_amount, quantum) >= quantum
		):
			if not preview:
				frappe.throw(
					_("Bank Deposit details cannot be combined with Mode of Payment '{0}'.").format(_(mode))
				)
			self.bank_deposit = None
			self.bank_deposit_amount = 0.0
		if mode not in CARD_MODES and (
			(self.pos_terminal or "").strip()
			or to_decimal(self.card_amount, quantum) >= quantum
			or (self.pos_reference or "").strip()
		):
			if not preview:
				frappe.throw(
					_("Card / POS details cannot be combined with Mode of Payment '{0}'.").format(_(mode))
				)
			self.pos_terminal = None
			self.card_amount = 0.0
			self.pos_reference = None

		cash_dec = zero
		bd_dec = zero
		card_dec = zero

		if mode == "Cash":
			cash_dec = external_required
			self.bank_deposit = None
			self.bank_account = None
			self.bank_deposit_amount = 0.0
			self.pos_terminal = None
			self.card_amount = 0.0
			self.pos_reference = None
			self.supporting_attachment = None
		elif mode == "Bank Deposit":
			bd_dec = external_required
			self.bank_deposit_amount = float(bd_dec)
			self.pos_terminal = None
			self.card_amount = 0.0
			self.pos_reference = None
			self.supporting_attachment = None
		elif mode == "Card":
			card_dec = external_required
			self.card_amount = float(card_dec)
			self.bank_deposit = None
			self.bank_deposit_amount = 0.0
		elif mode == "Cash and Bank Deposit":
			bd_dec = to_decimal(self.bank_deposit_amount, quantum)
			if not preview and (bd_dec < quantum or bd_dec >= external_required):
				frappe.throw(
					_(
						"For 'Cash and Bank Deposit', Bank Deposit Amount ({0}) must be greater than zero and less than total external payment ({1})."
					).format(bd_dec, external_required)
				)
			bd_dec = min(max(bd_dec, zero), external_required).quantize(quantum)
			cash_dec = (external_required - bd_dec).quantize(quantum)
			self.bank_deposit_amount = float(bd_dec)
			self.pos_terminal = None
			self.card_amount = 0.0
			self.pos_reference = None
			self.supporting_attachment = None
		elif mode == "Cash and Card":
			card_dec = to_decimal(self.card_amount, quantum)
			if not preview and (card_dec < quantum or card_dec >= external_required):
				frappe.throw(
					_(
						"For 'Cash and Card', Card Amount ({0}) must be greater than zero and less than total external payment ({1})."
					).format(card_dec, external_required)
				)
			card_dec = min(max(card_dec, zero), external_required).quantize(quantum)
			cash_dec = (external_required - card_dec).quantize(quantum)
			self.card_amount = float(card_dec)
			self.bank_deposit = None
			self.bank_deposit_amount = 0.0

		# Validate Bank Deposit leg (L11a -> L12a on submit; drafts never reserve balance)
		if mode in BANK_DEPOSIT_MODES:
			bd_name = (self.bank_deposit or "").strip()
			if not bd_name:
				if not preview:
					frappe.throw(_("Bank Deposit is required for Mode of Payment '{0}'.").format(_(mode)))
				self.bank_account = None
			else:
				self.bank_account = validate_receipt_application(bd_name, bd_dec, quantum, submitting=submitting)


		# Validate POS Card leg (L11a -> L11b on submit; zero Treasury Ledger Entry at sale)
		if mode in CARD_MODES:
			term_name = (self.pos_terminal or "").strip()
			if not term_name:
				if not preview:
					frappe.throw(_("POS Terminal is required for Mode of Payment '{0}'.").format(_(mode)))
				self.bank_account = None
			else:
				term = validate_active_terminal_for_payment(term_name, lock=submitting)
				self.bank_account = term["bank_account"]
			raw_pos_ref = (self.pos_reference or "").strip()
			if not raw_pos_ref:
				if not preview:
					frappe.throw(_("POS Authorization Reference is required for Card payments."))
				self.pos_reference = None
			else:
				self.pos_reference = clean_bank_statement_reference(raw_pos_ref)
			if self.supporting_attachment:
				self.supporting_attachment = validate_private_supporting_attachment(
					self.supporting_attachment,
					field_label=_("Supporting Attachment"),
				)

		if (cash_dec + bd_dec + card_dec).quantize(quantum) != external_required:
			frappe.throw(
				_("External payment legs ({0}) must equal net external amount due ({1}).").format(
					(cash_dec + bd_dec + card_dec).quantize(quantum), external_required
				)
			)

		self.cash_portion_total = float(cash_dec)
		self.non_cash_portion_total = float((bd_dec + card_dec).quantize(quantum))
		return cash_dec, bd_dec, card_dec

	def _build_settlement_snapshot_payload(
		self,
		pending_by_id: dict,
		late_quotes: list,
		charge_mode: str,
		quantum: Decimal,
		*,
		cash_portion: Decimal,
		bd_portion: Decimal,
		card_portion: Decimal,
		non_cash_portion: Decimal,
	) -> str:
		selected_bills = {item.monthly_bill_group for item in self.payment_items or [] if item.monthly_bill_group}
		selected_regs = {item.regularization_group for item in self.payment_items or [] if item.regularization_group}
		selected_debts = {_obligation_key(item) for item in self.payment_items or []}
		touched_debts = sorted(
			(
				_obligation_key(entry),
				str(to_decimal(entry.adjustment_credit_amount, quantum)),
				str(to_decimal(entry.waived_amount, quantum)),
			)
			for entry in pending_by_id.values()
			if _obligation_key(entry) in selected_debts
			or entry.monthly_bill_group in selected_bills
			or entry.regularization_group in selected_regs
		)
		items = [
			(_obligation_key(item), str(to_decimal(item.amount, quantum)))
			for item in self.payment_items or []
		]
		payload_obj = {
			"service_contract": self.service_contract,
			"effective_payment_date": str(get_datetime(self.payment_date)),
			"charge_mode": charge_mode,
			"receipt_operation_type": self.receipt_operation_type,
			"items": items,
			"touched_debts": touched_debts,
			"late_quotes": late_quotes,
			"debt_refinancing": self.debt_refinancing,
			"refinancing_operation_type": self.refinancing_operation_type,
			"refinancing_operation_amount": str(to_decimal(self.refinancing_operation_amount, quantum)),
			"capital_recalculation_mode": self.capital_recalculation_mode,
			"early_installments": [cint(row.installment_number) for row in self.early_installments or []],
			"advance_estimated_periods": [
				[row.period, str(to_decimal(row.estimated_amount, quantum))]
				for row in self.advance_estimated_periods or []
			],
			"available_credit_application": self.available_credit_application,
			"available_credit_applied": str(to_decimal(self.available_credit_applied, quantum)),
			"net_cash_retained": str((cash_portion + non_cash_portion).quantize(quantum)),
			"cash_portion_total": str(cash_portion),
			"non_cash_portion_total": str(non_cash_portion),
			"bank_deposit": self.bank_deposit or "",
			"bank_deposit_amount": str(bd_portion),
			"pos_terminal": self.pos_terminal or "",
			"card_amount": str(card_portion),
			"pos_reference": self.pos_reference or "",
			"mode_of_payment": self.mode_of_payment or "",
		}
		canonical_json = json.dumps(payload_obj, sort_keys=True, separators=(",", ":"))
		digest = hashlib.sha256(canonical_json.encode()).hexdigest()
		payload_obj["digest"] = digest
		return json.dumps(payload_obj, sort_keys=True, separators=(",", ":"))

	def _validate_settlement_snapshot(
		self,
		pending_by_id: dict,
		late_quotes: list,
		charge_mode: str,
		quantum: Decimal,
		*,
		cash_portion: Decimal,
		bd_portion: Decimal,
		card_portion: Decimal,
		non_cash_portion: Decimal,
	) -> None:
		snapshot_json = self._build_settlement_snapshot_payload(
			pending_by_id,
			late_quotes,
			charge_mode,
			quantum,
			cash_portion=cash_portion,
			bd_portion=bd_portion,
			card_portion=card_portion,
			non_cash_portion=non_cash_portion,
		)
		previous = self.get_doc_before_save()
		if (
			cint(self.docstatus) == 1
			and previous
			and previous.settlement_snapshot
			and previous.settlement_snapshot != snapshot_json
		):
			frappe.throw(_("The receipt changed. Save and review the draft before submitting it again."))
		self.settlement_snapshot = snapshot_json

	def _validate_cash_confirmation(self, required: Decimal, quantum: Decimal, enabled: bool) -> None:
		confirmation = self.__dict__.pop("__cash_confirmation", None)
		self.cash_received_amount = 0
		self.change_returned_amount = 0
		self.surplus_action = ""
		self.subscriber_surplus_authorization = 0
		self.surplus_amount = 0
		self.surplus_retained_amount = 0
		if cint(self.docstatus) != 1:
			return
		if not enabled:
			if required >= quantum:
				self.cash_received_amount = float(required)
			return

		if not isinstance(confirmation, dict):
			frappe.throw(_("Confirm the amount received before submitting this cash receipt."))
		expected = _parse_cash_amount(confirmation.get("required"), quantum)
		if expected != required:
			frappe.throw(_("The amount due changed. Review the receipt and confirm the cash payment again."))
		tendered = _parse_cash_amount(confirmation.get("received"), quantum)
		if tendered < required:
			frappe.throw(_("Amount Short: {0}").format(required - tendered))
		self.cash_received_amount = float(tendered)
		self.change_returned_amount = float(tendered - required)

	def _validate_estimated_periods(self, deposit: Decimal, quantum: Decimal, pay_dt: date) -> None:
		periods = self.advance_estimated_periods or []
		if not periods and not deposit:
			return
		quotes = _monthly_advance_projection(self.service_contract, evaluation_date=pay_dt)["periods"]
		validate_advance_deposit_destination_and_periods(
			advance_deposit=deposit,
			authorized_destination=self.advance_authorized_destination,
			eligible_concepts=self.advance_eligible_concepts,
			selected_periods=[(row.period, to_decimal(row.estimated_amount, quantum)) for row in periods],
			projected_periods=quotes,
			quantum=quantum,
		)

	def _validate_refinancing_operation(self, quantum: Decimal, pay_dt: date) -> Decimal:
		zero = Decimal("0").quantize(quantum)
		op = self.refinancing_operation_type
		purpose = "down_payment" if op == "Down Payment Formalization" else "active"
		submitting = cint(self.docstatus) == 1
		agreement = get_receipt_refinancing(self.service_contract, purpose, ["name"], for_update=submitting)
		if not agreement or (self.debt_refinancing and self.debt_refinancing != agreement.name):
			status = _("Pending Down Payment") if purpose == "down_payment" else _("Active")
			frappe.throw(
				_("No matching {0} refinancing agreement is available for this operation.").format(status)
			)
		self.debt_refinancing = agreement.name
		ref_doc = frappe.get_doc("Debt Refinancing", agreement.name, for_update=submitting)

		if op == "Down Payment Formalization":
			if ref_doc.status != "Pending Down Payment":
				frappe.throw(
					_("Debt Refinancing {0} must be in 'Pending Down Payment' status (currently '{1}').").format(
						ref_doc.name, _(ref_doc.status)
					)
				)
			amt = to_decimal(ref_doc.down_payment, quantum)
			if amt < quantum:
				frappe.throw(_("Debt Refinancing {0} has no positive down payment to collect.").format(ref_doc.name))
			self.refinancing_operation_amount = float(amt)
			return amt

		if ref_doc.status != "Active":
			frappe.throw(
				_("Debt Refinancing {0} must be Active for operation '{1}'.").format(ref_doc.name, _(op))
			)

		selected = {item.debt_ledger_entry: to_decimal(item.amount, quantum) for item in self.payment_items or []}
		assert_emitted_installments_covered(ref_doc.name, selected, _(op), quantum)

		if op == "Early Installment Payment":
			if not self.early_installments:
				frappe.throw(_("Select at least one future installment in Early Installments."))
			by_number = {
				cint(item["row"].installment_number): item
				for item in quote_early_installments(
					ref_doc, [row.installment_number for row in self.early_installments], pay_dt, quantum
				)
			}
			total_early = zero
			for row in self.early_installments:
				item = by_number[cint(row.installment_number)]
				row.scheduled_generation_date = item["row"].scheduled_generation_date
				row.principal_amount = float(item["principal"])
				row.non_capitalized_interest_amount = float(item["non_capitalized"])
				row.early_payable_amount = float(item["amount"])
				total_early += item["amount"]
			self.refinancing_operation_amount = float(total_early)
			return total_early

		if op == "Capital Payment":
			cap = to_decimal(self.refinancing_operation_amount, quantum)
			quote_capital_payment(ref_doc, cap, self.capital_recalculation_mode or "Reduce Term", pay_dt, quantum)
			self.refinancing_operation_amount = float(cap)
			return cap

		if op == "Early Full Settlement":
			settlement_quote = quote_early_full_settlement(ref_doc, pay_dt, quantum)
			total_settle = settlement_quote["unissued_total_decimal"]
			if total_settle < quantum:
				frappe.throw(
					_("Debt Refinancing {0} has no remaining unissued balance to settle.").format(ref_doc.name)
				)
			quoted_amount = to_decimal(self.refinancing_operation_amount, quantum)
			if submitting and quoted_amount >= quantum and quoted_amount != total_settle:
				frappe.throw(
					_("Refinancing settlement amount changed. Recalculate the settlement before confirming.")
				)
			self.refinancing_operation_amount = float(total_settle)
			return total_settle

		return zero

	def validate_reconnection_fee_eligibility(self, quantum: Decimal) -> None:
		reconn_items = [d for d in (self.payment_items or []) if d.payment_concept == "Reconnection Fee"]
		if not reconn_items:
			return

		allocations: dict[str, Decimal] = {}
		for row in self.payment_items or []:
			if row.debt_ledger_entry:
				key = _obligation_key(row)
				allocations[key] = (
					allocations.get(key, Decimal("0").quantize(quantum)) + to_decimal(row.amount, quantum)
				).quantize(quantum)

		for item in reconn_items:
			cycle_name, uncovered = get_uncovered_reconnection_obligations(item.debt_ledger_entry, allocations, quantum)
			if uncovered:
				details = ", ".join(
					f"{d.billing_period or d.entry_type} ({frappe.utils.fmt_money(d.outstanding_amount)})"
					for d in uncovered[:5]
				)
				frappe.throw(
					_("Cannot pay the Reconnection Fee while captured obligations of {0} remain unpaid: {1}.").format(
						cycle_name, frappe.bold(details)
					)
				)

	def resolve_item_debt(self, item) -> None:
		if not item.debt_ledger_entry and item.billing_period and item.payment_concept == "Monthly Fee":
			item.debt_ledger_entry = next((
				row.name for row in get_collectible_obligations(self.service_contract)
				if row.entry_type == "Monthly Fee" and row.billing_period == item.billing_period
			), None)

	def status_update(self) -> None:
		if self.docstatus == 0:
			self.status = "Draft"
		elif self.docstatus == 1:
			self.status = "Paid"
		elif self.docstatus == 2:
			self.status = "Cancelled"

	def _apply_bank_deposit_cas(self, bd_dec: Decimal) -> None:
		"""Atomically claim Bank Deposit consumption via single-row CAS and single-use claim."""
		app_key = f"PR-APPLY:{self.name}:{self.bank_deposit}"
		lock_bank_accounts([self.bank_account])
		lock_bank_deposits([self.bank_deposit])
		claim = issue_deposit_mutation_claim(
			owner=self,
			source_doctype="Payment Receipt",
			source_name=self.name,
			action="APPLY",
			mutation_key=app_key,
			bank_account=self.bank_account,
			bank_deposit=self.bank_deposit,
			amount=bd_dec,
		)
		frappe.db.sql(
			"""
			UPDATE `tabPayment Receipt`
			SET deposit_application_key = %s,
				deposit_application_state = 'Applied'
			WHERE name = %s
			  AND docstatus = 1
			  AND COALESCE(deposit_application_state, '') = ''
			  AND deposit_application_key IS NULL
			  AND deposit_reversal_key IS NULL
			""",
			(app_key, self.name),
		)
		affected = cint(frappe.db.sql("SELECT ROW_COUNT()")[0][0])
		if affected != 1:
			frappe.throw(
				_("Bank Deposit application on Payment Receipt {0} could not be claimed atomically.").format(
					self.name
				)
			)
		consume_confirmed_balance(claim)
		self.deposit_application_key = app_key
		self.deposit_application_state = "Applied"

	def _restore_bank_deposit_cas(self) -> None:
		"""Atomically restore Bank Deposit balance once via single-row CAS and single-use claim."""
		original = self.get_doc_before_save()
		quantum, _precision = get_currency_quantum()
		amount = to_decimal(original.bank_deposit_amount, quantum)
		app_key = f"PR-APPLY:{original.name}:{original.bank_deposit}"
		rev_key = f"PR-REV:{original.name}:{original.bank_deposit}"
		lock_bank_accounts([original.bank_account])
		lock_bank_deposits([original.bank_deposit])
		claim = issue_deposit_mutation_claim(
			owner=self,
			source_doctype="Payment Receipt",
			source_name=self.name,
			action="RESTORE",
			mutation_key=rev_key,
			bank_account=original.bank_account,
			bank_deposit=original.bank_deposit,
			amount=amount,
		)
		frappe.db.sql(
			"""
			UPDATE `tabPayment Receipt`
			SET deposit_reversal_key = %s,
				deposit_application_state = 'Restored'
			WHERE name = %s
			  AND docstatus = 2
			  AND deposit_application_state = 'Applied'
			  AND deposit_application_key = %s
			  AND bank_account = %s
			  AND bank_deposit = %s
			  AND bank_deposit_amount = %s
			  AND deposit_reversal_key IS NULL
			""",
			(rev_key, self.name, app_key, original.bank_account, original.bank_deposit, amount),
		)
		affected = cint(frappe.db.sql("SELECT ROW_COUNT()")[0][0])
		if affected != 1:
			frappe.throw(
				_("Bank Deposit balance for Payment Receipt {0} has already been restored or was never applied.").format(
					self.name
				)
			)
		restore_confirmed_balance(claim)
		self.deposit_reversal_key = rev_key
		self.deposit_application_state = "Restored"

	def on_submit(self) -> None:
		assert_execution_capability(
			self, action="submit", operation="submit_payment_receipt", expected_to_docstatus=1,
		)
		quantum, _prec = get_currency_quantum()
		cash_portion = to_decimal(self.cash_portion_total, quantum)
		bd_portion = to_decimal(self.bank_deposit_amount, quantum)
		treasury_active = self.flags.treasury_active

		# 1. Execute contractual debt, credit, surcharge, refinancing, and advance settlement
		self._execute_financial_settlement()

		# 2. Consume confirmed Bank Deposit balance atomically (zero Treasury Ledger Entry at application)
		if bd_portion >= quantum:
			self._apply_bank_deposit_cas(bd_portion)

		# 3. Record physical Cash movement only when Treasury is enabled and physical Cash > 0
		if treasury_active and cash_portion >= quantum:
			self._post_tender(
				container_type="Collection Point",
				container_name=self.collection_point,
				movement_category="Collection",
				movement_type="Payment Receipt Cash",
				amount=cash_portion,
				physical_delta=cash_portion,
				reference_doctype="Payment Receipt",
				reference_name=self.name,
				idempotency_key=f"PREC-CASH:{self.name}",
				cash_session=self.cash_session,
				cash_received=to_decimal(self.cash_received_amount, quantum),
				change_returned=to_decimal(self.change_returned_amount, quantum),
				remarks=_("Cash payment on {0}").format(self.name),
			)

		self._persist_owned_fields({"status": "Paid"}, update_modified=True)
		if self.cash_session:
			self._sync_session_projection(quantum)
		assert_execution_capability(self, action="submit", consume=True)
		self._queue_payment_confirmed_event()

	def _execute_financial_settlement(self) -> None:
		quantum, _prec = get_currency_quantum()
		zero = Decimal("0").quantize(quantum)
		pay_dt = getdate(self.payment_date or local_today())

		# Determine exact Card portion funding S - C vs new advance A (delegated to Advance Ledger Entry)
		adv_deposit = to_decimal(self.advance_deposit_amount or 0, quantum)
		card_to_s, card_to_a = compute_receipt_card_and_advance_attribution(
			total_settled=to_decimal(self.total_settled, quantum),
			credit_applied=to_decimal(self.available_credit_applied, quantum),
			advance_deposit=adv_deposit,
			cash_amount=to_decimal(self.cash_portion_total, quantum),
			bank_deposit_amount=to_decimal(self.bank_deposit_amount, quantum),
			card_amount=to_decimal(self.card_amount, quantum),
			quantum=quantum,
		)
		remaining_card_for_s = card_to_s

		late_debts = list(self.flags.late_charge_debts or [])
		if not late_debts:
			bills = {row.monthly_bill_group for row in self.payment_items or [] if row.monthly_bill_group}
			late_debts = sorted(get_monthly_fee_sources(bills).values())

		charges = [
			charge
			for debt in late_debts
			for charge in materialize_monthly_bill_late_surcharges(debt, pay_dt, "Payment Receipt", self.name)
			if charge.get("debt_ledger_entry")
		]
		materialized_surcharge_total = sum((to_decimal(charge["amount"], quantum) for charge in charges), zero)
		if materialized_surcharge_total != to_decimal(self.projected_late_surcharges_total, quantum):
			frappe.throw(
				_("Late payment charges changed. Reload the receipt and review the amount before confirming.")
			)

		for item in self.payment_items or []:
			consumptions = self._consume_available_credit(
				item.available_credit_portion, item.debt_ledger_entry, item.name
			)
			credit_restricted = sum(
				(c["amount"] for c in consumptions if cint(c.get("cash_refund_prohibited"))), zero
			).quantize(quantum)
			item_ext = to_decimal(item.cash_portion, quantum)
			item_card = min(item_ext, remaining_card_for_s).quantize(quantum)
			remaining_card_for_s = (remaining_card_for_s - item_card).quantize(quantum)
			item_restricted = (credit_restricted + item_card).quantize(quantum)

			apply_dle_settlement(
				item.debt_ledger_entry,
				paid_delta=to_decimal(item.amount, quantum),
				restricted_delta=item_restricted,
				trigger={"doctype": "Payment Receipt", "name": self.name},
				effective_date=pay_dt,
			)
			self._persist_child_fields(item, {
				"balance": 0.0,
				"restricted_settled_portion": float(item_restricted),
			})

		credit_left = to_decimal(self.surcharge_credit_applied, quantum)
		for charge in charges:
			amount = to_decimal(charge["amount"], quantum)
			credit = min(amount, credit_left)
			consumptions = self._consume_available_credit(credit, charge["debt_ledger_entry"])
			credit_restricted = sum(
				(c["amount"] for c in consumptions if cint(c.get("cash_refund_prohibited"))), zero
			).quantize(quantum)
			charge_ext = (amount - credit).quantize(quantum)
			charge_card = min(charge_ext, remaining_card_for_s).quantize(quantum)
			remaining_card_for_s = (remaining_card_for_s - charge_card).quantize(quantum)
			charge_restricted = (credit_restricted + charge_card).quantize(quantum)
			credit_left -= credit
			apply_dle_settlement(
				charge["debt_ledger_entry"],
				paid_delta=amount,
				restricted_delta=charge_restricted,
				trigger={"doctype": "Payment Receipt", "name": self.name},
				effective_date=pay_dt,
			)

		# 2. Execute Refinancing Operation (if selected)
		ref_op = self.refinancing_operation_type or "None"
		refinancing_credit = self._consume_available_credit(
			self.refinancing_credit_applied, origin_item=self.debt_refinancing,
		)
		restricted_refinancing = remaining_card_for_s + sum(
			(move["amount"] for move in refinancing_credit if cint(move.get("cash_refund_prohibited"))), zero,
		)
		actual_refinancing_amount = zero
		if ref_op == "Down Payment Formalization":
			result = formalize_refinancing_from_receipt(
				self.debt_refinancing,
				self.name,
				to_decimal(self.refinancing_operation_amount, quantum),
				pay_dt,
				restricted_amount=restricted_refinancing,
			)
			actual_refinancing_amount = result["down_payment_paid"]
		elif ref_op == "Early Installment Payment":
			nums = [cint(r.installment_number) for r in (self.early_installments or [])]
			result = execute_early_installments_from_receipt(
				self.debt_refinancing, nums, self.name, pay_dt, restricted_amount=restricted_refinancing,
			)
			actual_refinancing_amount = result["total_charged"]
		elif ref_op == "Capital Payment":
			result = execute_capital_payment_from_receipt(
				self.debt_refinancing,
				to_decimal(self.refinancing_operation_amount, quantum),
				self.capital_recalculation_mode or "Reduce Term",
				self.name,
				pay_dt,
				restricted_amount=restricted_refinancing,
			)
			actual_refinancing_amount = result["capital_paid"]
		elif ref_op == "Early Full Settlement":
			result = execute_early_settlement_from_receipt(
				self.debt_refinancing, self.name, pay_dt, restricted_amount=restricted_refinancing,
			)
			actual_refinancing_amount = result["settlement_total"]
		if to_decimal(actual_refinancing_amount, quantum) != to_decimal(self.refinancing_operation_amount, quantum):
			frappe.throw(_("Refinancing amount changed. Reload the receipt and review the amount before confirming."))

		# 3. Record homogeneous advance deposit lots (delegated to Advance Ledger Entry)
		estimated_periods = [r.period for r in (self.advance_estimated_periods or []) if r.period]
		record_receipt_advance_deposit_lots(
			service_contract=self.service_contract,
			receipt_name=self.name,
			advance_deposit=adv_deposit,
			card_to_advance=card_to_a,
			estimated_periods=estimated_periods,
			posting_datetime=self.payment_date,
			reason=self.remarks,
			quantum=quantum,
		)

	def _queue_payment_confirmed_event(self) -> None:
		ref_op = self.refinancing_operation_type or "None"
		queue_domain_event(
			"payment_confirmed",
			{
				"service_contract": self.service_contract,
				"payment_receipt": self.name,
				"receipt_operation_type": self.receipt_operation_type,
				"total_to_pay": float(self.total_to_pay),
				"net_cash_retained": float(self.net_cash_retained),
				"bank_deposit_amount": float(self.bank_deposit_amount or 0),
				"card_amount": float(self.card_amount or 0),
				"advance_applied_total": float(self.advance_applied_total),
				"available_credit_applied": float(self.available_credit_applied),
				"refinancing_operation_type": ref_op,
			},
			source_doctype="Payment Receipt",
			source_name=self.name,
			verify_state={"docstatus": 1, "status": "Paid"},
		)

	def _consume_available_credit(self, amount, debt: str | None = None, origin_item: str | None = None) -> list[dict]:
		if amount:
			return consume_advance_fifo(
				self.service_contract,
				amount,
				"Credit Application",
				"Payment Receipt",
				self.name,
				debt_ledger_entry=debt,
				origin_item=origin_item,
				posting_datetime=self.payment_date,
			)
		return []

	def before_cancel(self) -> None:
		assert_execution_capability(
			self, action="cancel", operation="cancel_payment_receipt", expected_to_docstatus=2,
		)
		quantum, _prec = get_currency_quantum()

		if not (self.cancellation_reason or "").strip():
			frappe.throw(_("Cancellation Reason is required to cancel a Payment Receipt."))

		if is_closed_contract(self.service_contract, lock=True):
			frappe.throw(
				_("Cannot cancel Payment Receipt {0} because Service Contract {1} is Closed.").format(
					self.name, self.service_contract
				)
			)

		# Block if an active Payment Receipt Adjustment exists
		adj = frappe.db.get_value(
			"Payment Receipt Adjustment",
			{"payment_receipt": self.name, "docstatus": 1},
			"name",
			for_update=True,
		)
		if adj:
			frappe.throw(
				_("Cannot cancel Payment Receipt {0} while submitted Payment Receipt Adjustment {1} exists.").format(
					self.name, adj
				)
			)

		consumed_credit = get_consumed_originating_credit(self.doctype, self.name)
		if consumed_credit:
			frappe.throw(
				_(
					"Cannot cancel Payment Receipt {0} because advance credit {1} has already been consumed or transferred."
				).format(self.name, consumed_credit)
			)

		debt_names = [item.debt_ledger_entry for item in self.payment_items or [] if item.debt_ledger_entry]
		triggered_scs = get_triggered_automatic_surcharge_names("Payment Receipt", self.name)
		if triggered_scs:
			debt_names.extend(
				frappe.get_all(
					"Debt Ledger Entry",
					filters={
						"reference_doctype": "Service Charge",
						"reference_name": ["in", triggered_scs],
						"docstatus": ["!=", 2],
					},
					pluck="name",
				)
			)
		self.run_method("validate_settlement_reversal", debt_names=debt_names)

		# Block if any settled obligation was later refinanced/reserved or enabled reconnection
		for item in self.payment_items or []:
			if not item.debt_ledger_entry:
				continue
			dle = frappe.db.get_value(
				"Debt Ledger Entry",
				item.debt_ledger_entry,
				[
					"name",
					"refinanced_amount",
					"is_reserved",
					"reserved_by_refinancing",
					"reference_doctype",
					"reference_name",
				],
				as_dict=True,
				for_update=True,
			)
			if not dle:
				continue
			if has_refinancing_exposure(dle, quantum):
				frappe.throw(
					_(
						"Cannot cancel Payment Receipt {0} because settled obligation {1} is refinanced or reserved."
					).format(self.name, dle.name)
				)
			validate_receipt_reconnection_reversal(self.name, dle, item.monthly_bill_group)

		# Validate per-leg cancellation dispositions and acquire L10 -> L11a -> L12a -> L14 locks
		self._validate_cancellation_dispositions(quantum)

	def _validate_cancellation_dispositions(self, quantum: Decimal) -> None:
		parts = get_tender_breakdown(self, quantum)
		cash_dec: Decimal = parts["cash"]
		bd_dec: Decimal = parts["bank_deposit"]
		card_dec: Decimal = parts["card"]
		legacy_bank_dec: Decimal = parts["legacy_non_cash"]
		treasury_active = bool(self.flags.treasury_active)

		# 1. Cash leg disposition (lock L10 before L11a/L14 if refunding from Collection Point)
		if cash_dec >= quantum:
			cash_disp = (self.cash_cancellation_disposition or "").strip() or "Cash Refund"
			if cash_disp not in ("Cash Refund", "Convert to Available Credit"):
				frappe.throw(
					_(
						"Invalid Cash Cancellation Disposition '{0}'. Choose 'Cash Refund' or 'Convert to Available Credit'."
					).format(cash_disp)
				)
			self.cash_cancellation_disposition = cash_disp
			if cash_disp == "Cash Refund" and treasury_active:
				src_type = (self.refund_source_type or "").strip()
				src_name = (self.refund_source_name or "").strip()
				if src_type not in ("Collection Point", "Treasury Account") or not src_name:
					frappe.throw(
						_("Specify Refund Source Type and Refund Source to execute a Cash Refund on {0}.").format(
							self.name
						)
					)
				if src_type == "Collection Point":
					frappe.has_permission("Collection Point", "read", doc=src_name, throw=True)
					session_doc = get_and_lock_active_cash_session(require_current_day=True, current=True)
					if session_doc.collection_point != src_name:
						frappe.throw(
							_("Your active Cash Session belongs to Collection Point {0}, not {1}.").format(
								session_doc.collection_point, src_name
							)
						)
					balances = get_container_balances(
						"Collection Point", src_name, session_doc.enablement_cycle, for_update=True
					)
					if balances["available_balance"] < cash_dec:
						frappe.throw(
							_("Insufficient available cash in Collection Point {0} ({1} < {2}) for refund.").format(
								src_name, balances["available_balance"], cash_dec
							)
						)
					self.refund_collection_point = src_name
					self.refund_cash_session = session_doc.name
					self.refund_treasury_account = None
				else:
					# Defer Treasury Account (L14) validation until after L11a/L12a locks below
					self.refund_treasury_account = src_name
					self.refund_collection_point = None
					self.refund_cash_session = None
			else:
				self.refund_source_type = None
				self.refund_source_name = None
				self.refund_treasury_account = None
				self.refund_collection_point = None
				self.refund_cash_session = None
		else:
			self.cash_cancellation_disposition = None
			self.refund_source_type = None
			self.refund_source_name = None
			self.refund_treasury_account = None
			self.refund_collection_point = None
			self.refund_cash_session = None

		# 2. Card leg disposition (strictly forbids Cash Refund)
		if card_dec >= quantum:
			card_disp = (self.card_cancellation_disposition or "").strip()
			if card_disp not in ("POS Reversal", "Convert to Available Credit"):
				frappe.throw(
					_(
						"Card payments cannot be refunded in cash. Select 'POS Reversal' or 'Convert to Available Credit' to cancel {0}."
					).format(self.name)
				)
			self.card_cancellation_disposition = card_disp
			if card_disp == "POS Reversal":
				rev_ref = clean_bank_statement_reference(self.card_reversal_reference)
				if self.pos_reference and rev_ref == clean_bank_statement_reference(self.pos_reference):
					frappe.throw(_("POS Reversal Reference must differ from the original POS Authorization Reference."))
				self.card_reversal_reference = rev_ref
			else:
				self.card_reversal_reference = None
		else:
			self.card_cancellation_disposition = None
			self.card_reversal_reference = None

		# 3. Bank Deposit leg (L11a -> L12a pre-validation)
		if bd_dec >= quantum:
			if not self.bank_deposit or not self.bank_account:
				frappe.throw(_("Bank Deposit reference is missing on Payment Receipt {0}.").format(self.name))
			lock_bank_accounts([self.bank_account])
			lock_bank_deposits([self.bank_deposit])
			if self.deposit_application_state != "Applied" or self.deposit_reversal_key:
				frappe.throw(
					_("Bank Deposit balance for Payment Receipt {0} has already been restored or was never applied.").format(
						self.name
					)
				)

		# 4. Historical Bank Receipt leg (conjunctive accreditation proof required)
		if legacy_bank_dec >= quantum:
			self._verify_historical_bank_accreditation(legacy_bank_dec, quantum)
			hist_disp = (self.historical_bank_disposition or "").strip()
			if hist_disp not in ("Bank Refund", "Convert to Available Credit"):
				frappe.throw(
					_(
						"Select Historical Bank Disposition ('Bank Refund' or 'Convert to Available Credit') to cancel historical receipt {0}."
					).format(self.name)
				)
			self.historical_bank_disposition = hist_disp
			if hist_disp == "Bank Refund":
				ba_name = (self.refund_bank_account or "").strip()
				if not ba_name:
					frappe.throw(_("Refund Bank Account is required for a Historical Bank Refund."))
				lock_bank_accounts([ba_name])
				get_authorized_bank_account(ba_name, ptype="read", require_enabled=True, for_update=True)
				self.historical_refund_reference = clean_bank_statement_reference(self.historical_refund_reference)
				if not self.historical_refund_date:
					frappe.throw(_("Historical Refund Date is required for a Historical Bank Refund."))
				ref_dt = getdate(self.historical_refund_date)
				if ref_dt > local_today():
					frappe.throw(_("Historical Refund Date cannot be in the future."))
				if not (self.historical_refund_attachment or "").strip():
					frappe.throw(_("Historical Refund Attachment is required for a Historical Bank Refund."))
				self.historical_refund_attachment = validate_private_supporting_attachment(
					self.historical_refund_attachment,
					field_label=_("Historical Refund Attachment"),
				)
				if treasury_active:
					cycle = assert_treasury_enabled()
					assert_period_open(ref_dt)
					tob = get_confirmed_bank_opening_balance(ba_name, cycle["name"])
					if not tob:
						frappe.throw(
							_(
								"Bank Account {0} has no confirmed Treasury Opening Balance for active cycle {1}."
							).format(ba_name, cycle["name"])
						)
					cutoff_dt = getdate(tob["cutoff_date"])
					if ref_dt < cutoff_dt:
						frappe.throw(
							_("Historical Refund Date ({0}) cannot precede Bank Account opening cutoff date ({1}).").format(
								ref_dt, cutoff_dt
							)
						)
					if ref_dt == cutoff_dt:
						if (self.historical_same_day_cutoff_classification or "").strip() != "After Cutoff":
							frappe.throw(
								_(
									"Same-day historical bank refunds on cutoff date {0} require explicit 'After Cutoff' classification."
								).format(cutoff_dt)
							)
						if not (self.historical_cutoff_determination_note or "").strip():
							frappe.throw(_("Cutoff Determination Note is required for a same-day historical bank refund."))
					balances = get_container_balances("Bank Account", ba_name, cycle["name"], for_update=True)
					if balances["available_balance"] < legacy_bank_dec:
						frappe.throw(
							_("Insufficient available balance in Bank Account {0} ({1} < {2}) for historical bank refund.").format(
								ba_name, balances["available_balance"], legacy_bank_dec
							)
						)
			else:
				self.refund_bank_account = None
				self.historical_refund_reference = None
				self.historical_refund_date = None
				self.historical_refund_attachment = None
				self.historical_same_day_cutoff_classification = None
				self.historical_cutoff_determination_note = None
		else:
			self.historical_bank_disposition = None
			self.refund_bank_account = None
			self.historical_refund_reference = None
			self.historical_refund_date = None
			self.historical_refund_attachment = None
			self.historical_same_day_cutoff_classification = None
			self.historical_cutoff_determination_note = None

		# 5. Acquire L14 (Treasury Account) last if Cash Refund draws from Main Cash
		if (
			cash_dec >= quantum
			and self.cash_cancellation_disposition == "Cash Refund"
			and treasury_active
			and self.refund_source_type == "Treasury Account"
		):
			src_name = self.refund_treasury_account
			get_authorized_treasury_account(src_name, ptype="read", require_enabled=True, for_update=True)
			cycle = assert_treasury_enabled()
			balances = get_container_balances("Treasury Account", src_name, cycle["name"], for_update=True)
			if balances["available_balance"] < cash_dec:
				frappe.throw(
					_("Insufficient available balance in Treasury Account {0} ({1} < {2}) for refund.").format(
						src_name, balances["available_balance"], cash_dec
					)
				)

	def on_cancel(self) -> None:
		assert_execution_capability(
			self, action="cancel", operation="cancel_payment_receipt", expected_to_docstatus=2,
		)
		quantum, _prec = get_currency_quantum()
		frappe.db.sql(
			"SELECT name FROM `tabService Contract` WHERE name = %s FOR UPDATE",
			(self.service_contract,),
		)

		# 1. Reverse refinancing operations first (validates no downstream installments/revisions)
		ref_op = self.refinancing_operation_type or "None"
		if ref_op == "Down Payment Formalization" and self.debt_refinancing:
			reverse_refinancing_formalization(self.debt_refinancing, self.name, reason=self.cancellation_reason)
		elif ref_op in ("Early Installment Payment", "Capital Payment", "Early Full Settlement") and self.debt_refinancing:
			reverse_refinancing_operation_from_receipt(self.debt_refinancing, self.name, reason=self.cancellation_reason)

		# 2. Reverse settlements on payment_items (including restricted_settled_portion)
		for item in self.payment_items or []:
			if not item.debt_ledger_entry:
				continue
			cash_dec = to_decimal(item.cash_portion, quantum)
			adv_dec = to_decimal(item.advance_portion, quantum)
			credit_dec = to_decimal(item.available_credit_portion, quantum)
			rest_dec = to_decimal(item.get("restricted_settled_portion"), quantum)
			if not any((cash_dec, adv_dec, credit_dec)):
				cash_dec = to_decimal(item.amount, quantum) - to_decimal(item.balance, quantum)
			if any((cash_dec, adv_dec, credit_dec)):
				apply_dle_settlement(
					item.debt_ledger_entry,
					paid_delta=-(cash_dec + credit_dec),
					advance_delta=-adv_dec,
					restricted_delta=-rest_dec,
					trigger={"doctype": "Payment Receipt", "name": self.name},
				)

		# 3. Reverse materialized late surcharges triggered by this receipt
		triggered_scs = get_triggered_automatic_surcharge_names("Payment Receipt", self.name)
		for sc_name in triggered_scs:
			s_dle = frappe.db.get_value(
				"Debt Ledger Entry",
				{"reference_doctype": "Service Charge", "reference_name": sc_name, "docstatus": ["!=", 2]},
				["name", "paid_amount", "restricted_settled_amount"],
				as_dict=True,
			)
			if s_dle and to_decimal(s_dle.paid_amount, quantum) > 0:
				apply_dle_settlement(
					s_dle.name,
					paid_delta=-to_decimal(s_dle.paid_amount, quantum),
					restricted_delta=-to_decimal(s_dle.get("restricted_settled_amount"), quantum),
					trigger={"doctype": "Payment Receipt", "name": self.name},
				)
		reverse_triggered_late_surcharges("Payment Receipt", self.name)

		# 4. Reverse all prior Advance Ledger Entry movements for this receipt BEFORE recording any new cancellation credit
		reverse_advance_movements_for_reference(
			"Payment Receipt",
			self.name,
			actor_user=frappe.session.user,
			reason=self.cancellation_reason,
		)

		# 5. Execute per-leg fund dispositions
		parts = get_tender_breakdown(self, quantum)
		cash_dec: Decimal = parts["cash"]
		bd_dec: Decimal = parts["bank_deposit"]
		card_dec: Decimal = parts["card"]
		legacy_bank_dec: Decimal = parts["legacy_non_cash"]
		treasury_active = bool(self.flags.treasury_active)

		# 5a. Bank Deposit leg: exact one-time restoration via CAS
		if bd_dec >= quantum:
			self._restore_bank_deposit_cas()

		# 5b. Cash leg
		if cash_dec >= quantum:
			if self.cash_cancellation_disposition == "Convert to Available Credit":
				record_receipt_cancellation_credit(
					service_contract=self.service_contract,
					receipt_name=self.name,
					amount=cash_dec,
					reason=self.cancellation_reason,
					cash_refund_prohibited=0,
					quantum=quantum,
				)
			elif self.cash_cancellation_disposition == "Cash Refund" and treasury_active:
				self._post_tender(
					container_type=self.refund_source_type,
					container_name=self.refund_source_name,
					movement_category="Refund",
					movement_type="Receipt Cancellation Refund",
					amount=cash_dec,
					physical_delta=-cash_dec,
					reference_doctype="Payment Receipt",
					reference_name=self.name,
					idempotency_key=f"PREC-CANCEL-REF:{self.name}",
					cash_session=self.refund_cash_session if self.refund_source_type == "Collection Point" else None,
					is_reversal=1,
					remarks=self.cancellation_reason,
				)

		# 5c. Card leg (POS Reversal = 0 TLE; Convert to Available Credit = restricted lot!)
		if card_dec >= quantum and self.card_cancellation_disposition == "Convert to Available Credit":
			record_receipt_cancellation_credit(
				service_contract=self.service_contract,
				receipt_name=self.name,
				amount=card_dec,
				reason=self.cancellation_reason,
				cash_refund_prohibited=1,
				quantum=quantum,
			)

		# 5d. Historical Bank leg (Option A: Bank Refund; Option B: Convert to Available Credit)
		if legacy_bank_dec >= quantum:
			if self.historical_bank_disposition == "Convert to Available Credit":
				record_receipt_cancellation_credit(
					service_contract=self.service_contract,
					receipt_name=self.name,
					amount=legacy_bank_dec,
					reason=self.cancellation_reason,
					cash_refund_prohibited=0,
					quantum=quantum,
				)
			elif self.historical_bank_disposition == "Bank Refund" and treasury_active:
				self._post_tender(
					container_type="Bank Account",
					container_name=self.refund_bank_account,
					movement_category="Refund",
					movement_type="Historical Bank Receipt Refund",
					amount=legacy_bank_dec,
					physical_delta=-legacy_bank_dec,
					posting_date=getdate(self.historical_refund_date),
					reference_doctype="Payment Receipt",
					reference_name=self.name,
					idempotency_key=f"PREC-HIST-BANK-REF:{self.name}",
					is_reversal=1,
					remarks=self.cancellation_reason,
				)

		now_ts = local_now()
		self._persist_owned_fields(
			{
				"status": "Cancelled",
				"cancelled_by": frappe.session.user,
				"cancelled_at": now_ts,
				"cancellation_reason": self.cancellation_reason,
				"cash_cancellation_disposition": self.cash_cancellation_disposition,
				"refund_source_type": self.refund_source_type,
				"refund_source_name": self.refund_source_name,
				"refund_treasury_account": self.refund_treasury_account,
				"refund_collection_point": self.refund_collection_point,
				"refund_cash_session": self.refund_cash_session,
				"card_cancellation_disposition": self.card_cancellation_disposition,
				"card_reversal_reference": self.card_reversal_reference,
				"historical_bank_disposition": self.historical_bank_disposition,
				"refund_bank_account": self.refund_bank_account,
				"historical_refund_reference": self.historical_refund_reference,
				"historical_refund_date": self.historical_refund_date,
				"historical_refund_attachment": self.historical_refund_attachment,
				"historical_same_day_cutoff_classification": self.historical_same_day_cutoff_classification,
				"historical_cutoff_determination_note": self.historical_cutoff_determination_note,
			},
			update_modified=False,
		)
		if self.cash_session:
			self._sync_session_projection(quantum)
		assert_execution_capability(self, action="cancel", consume=True)

		queue_domain_event(
			"payment_reversed",
			{
				"service_contract": self.service_contract,
				"payment_receipt": self.name,
				"cancelled_by": frappe.session.user,
				"cancellation_reason": self.cancellation_reason,
			},
			source_doctype="Payment Receipt",
			source_name=self.name,
			verify_state={"docstatus": 2, "status": "Cancelled"},
		)

	@staticmethod
	def get_next_billing_advances(
		contract_name: str, qty: int = 12, ignore_existing: bool = False, evaluation_date: str | None = None
	) -> list[dict]:
		frappe.has_permission("Service Contract", "read", doc=contract_name, throw=True)
		return _monthly_advance_projection(
			contract_name, qty=qty, ignore_existing=bool(cint(ignore_existing)), evaluation_date=evaluation_date
		)["periods"]

	def on_trash(self):
		block_finalized_document_trash(self)


def _monthly_advance_projection(contract_name, *, qty=12, ignore_existing=False, evaluation_date=None):
	"""Delegate future billing period advance projection to Billing Cycle."""
	return project_contract_advance_billing_periods(
		contract_name,
		qty=qty,
		ignore_existing=ignore_existing,
		evaluation_date=evaluation_date,
	)


@frappe.whitelist(methods=["GET", "POST"])
def get_coupon_book_advances(contract_name: str) -> list[dict]:
	return PaymentReceipt.get_next_billing_advances(contract_name, qty=12, ignore_existing=True)


@frappe.whitelist(methods=["GET", "POST"])
def get_monthly_advance_periods(contract_name: str, evaluation_date: str | None = None) -> dict:
	frappe.has_permission("Service Contract", "read", doc=contract_name, throw=True)
	if not (frappe.has_permission("Payment Receipt", "create") or frappe.has_permission("Payment Receipt", "write")):
		frappe.throw(_("Not permitted to prepare a Payment Receipt."), frappe.PermissionError)
	return _monthly_advance_projection(contract_name, evaluation_date=evaluation_date)


@frappe.whitelist(methods=["GET", "POST"])
def get_pending_balances(contract: str, evaluation_date: str | None = None) -> dict:
	"""Fetch non-reserved pending obligations, projected late surcharges, and available advance balance."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	frappe.has_permission("Service Contract", "read", doc=contract, throw=True)
	if not (
		frappe.has_permission("Payment Receipt", "read")
		or frappe.has_permission("Debt Ledger Entry", "read")
	):
		frappe.throw(_("Not permitted to view contract balances."), frappe.PermissionError)

	return _read_pending_balances(contract, evaluation_date)


def _read_pending_balances(
	contract: str, evaluation_date=None, *, lock: bool = False, project_late: bool = True
) -> dict:
	eval_dt = getdate(evaluation_date or local_today())
	quantum, _prec = get_currency_quantum()

	debts = get_collectible_obligations(contract, lock=lock)
	for debt in debts:
		debt.debt_id, debt.payment_concept = debt.name, debt.entry_type
	debts.sort(
		key=lambda debt: (
			getdate(debt.due_date) if debt.due_date else date.max,
			period_sort_key(debt.billing_period) if debt.entry_type == "Regularization Adjustment" else (0, 0),
			str(debt.creation or ""),
			debt.debt_id,
		)
	)
	surcharges_by_dle: dict[str, float] = {}
	by_source = {}
	bills = {bill for debt in debts if (bill := get_operative_monthly_bill(debt))} if project_late else set()
	sources = get_monthly_fee_sources(bills)
	for debt in debts:
		debt.amount = debt.outstanding_amount
		bill = get_operative_monthly_bill(debt)
		debt["monthly_bill_group"] = bill
		debt["regularization_group"] = (
			debt.reference_name
			if debt.payment_concept == "Regularization Adjustment"
			and not bill
			and debt.reference_doctype == "Billing Regularization"
			and debt.reference_name
			else None
		)
		debt["days_diff"] = frappe.utils.date_diff(debt.due_date, eval_dt) if debt.due_date else 0
		debt["projected_late_surcharge"] = 0.0
		if not bill or not project_late:
			continue
		if source := sources.get(bill):
			by_source.setdefault(source, debt)
	quotes = project_monthly_bill_late_surcharges_batch(by_source, eval_dt)
	for source, debt in by_source.items():
		projections = quotes.get(source, [])
		amount = sum((to_decimal(part["amount"], quantum) for part in projections), Decimal(0))
		debt.projected_late_surcharge = float(amount)
		surcharges_by_dle[source] = float(amount)
	surcharges_by_dle = {name: amount for name, amount in surcharges_by_dle.items() if amount}

	pending_ref = get_receipt_refinancing(
		contract,
		"down_payment",
		["name", "down_payment", "down_payment_expires_at"],
	)
	active_ref = get_receipt_refinancing(
		contract,
		"active",
		["name", "unissued_principal", "interest_modality", "annual_interest_rate"],
	)

	balances = get_contract_balance_breakdown(contract)
	return {
		"debts": debts,
		"current_debt": float(
			sum((to_decimal(d["amount"], quantum) for d in debts), Decimal("0").quantize(quantum))
		),
		"available_advance_balance": float(balances[MONTHLY_ADVANCE]),
		"available_credit_balance": float(balances[AVAILABLE_CREDIT]),
		"unclassified_balance": float(balances[None]),
		"projected_late_surcharges": surcharges_by_dle,
		"pending_down_payment_refinancing": pending_ref,
		"active_refinancing": active_ref,
	}


@frappe.whitelist(methods=["GET", "POST"])
def get_receipt_context(contract: str, evaluation_date: str | None = None) -> dict:
	"""Return the current collection choices for a contract without expiring or reserving debt."""
	data = get_pending_balances(contract, evaluation_date)
	quantum, _precision = get_currency_quantum()
	amounts = {_obligation_key(row): to_decimal(row.amount, quantum) for row in data["debts"]}
	debts = []
	blocked_reconnection = False
	for row in data["debts"]:
		if row.payment_concept == "Reconnection Fee":
			if blocked_reconnection:
				continue
			_cycle, uncovered = get_uncovered_reconnection_obligations(row.debt_id, amounts, quantum)
			if uncovered:
				blocked_reconnection = True
				continue
		debts.append(row)
	charge_mode = get_regularization_charge_mode()
	data["debts"] = debts
	data["regularization_charge_mode"] = charge_mode
	data["payment_lines"] = _group_receipt_debts(debts, quantum, charge_mode)

	contract_info = frappe.db.get_value(
		"Service Contract", contract, ["subscriber", "full_name", "premises"], as_dict=True
	)
	if contract_info:
		contract_info["location"] = _premises_location(contract_info.premises)
	data["contract"] = contract_info
	settings = get_collections_settings()
	data["allow_partial_payments"] = cint(settings.allow_partial_payments)
	data["available_credit_application"] = settings.available_credit_application
	active = data["active_refinancing"]
	ref_ctx = get_receipt_active_refinancing_context(
		active,
		data["debts"],
		evaluation_date or local_today(),
		quantum,
	)
	data["future_installments"] = ref_ctx["future_installments"]
	if ref_ctx["refinancing_installment_debts"] or active:
		data["refinancing_installment_debts"] = ref_ctx["refinancing_installment_debts"]
	data["settlement_quote"] = ref_ctx["settlement_quote"]
	return data


@frappe.whitelist(methods=["POST"])
def preview_receipt_capital_payment(
	contract: str,
	amount: float,
	mode: str,
	evaluation_date: str | None = None,
) -> dict:
	"""Project the active agreement's recalculated balance and installments without saving."""
	frappe.has_permission("Service Contract", "read", doc=contract, throw=True)
	if not (frappe.has_permission("Payment Receipt", "create") or frappe.has_permission("Payment Receipt", "write")):
		frappe.throw(_("Not permitted to prepare a Payment Receipt."), frappe.PermissionError)
	agreement = get_receipt_refinancing(contract, "active", ["name"])
	if not agreement:
		frappe.throw(_("No matching {0} refinancing agreement is available for this operation.").format(_("Active")))
	quantum, _precision = get_currency_quantum()
	principal, schedule, _interest_reduction = quote_capital_payment(
		frappe.get_doc("Debt Refinancing", agreement.name),
		amount,
		mode,
		getdate(evaluation_date or local_today()),
		quantum,
	)
	return {
		"projected_principal": float(principal),
		"projected_installments": len(schedule),
		"projected_installment_amount": float(schedule[0]["installment_amount"]),
		"projected_final_due_date": schedule[-1]["due_date"],
	}


@frappe.whitelist(methods=["POST"])
def preview_payment_receipt(receipt: str | dict, for_submission: bool = False) -> dict:
	"""Recalculate the proposed draft without saving it or touching financial records."""
	values = frappe.parse_json(receipt)
	if not isinstance(values, dict):
		frappe.throw(_("A Payment Receipt draft is required."))
	if values.get("name"):
		saved = frappe.get_doc("Payment Receipt", values["name"])
		saved.check_permission("submit" if cint(for_submission) else "write")
		if cint(saved.docstatus) != 0:
			frappe.throw(_("Only draft receipts can be previewed."))
	else:
		frappe.has_permission("Payment Receipt", "create", throw=True)
		if cint(for_submission):
			frappe.has_permission("Payment Receipt", "submit", throw=True)
	if cint(for_submission) and (
		values.get("mode_of_payment") not in CASH_MODES
		or not cint(get_collections_settings().get("enable_change_calculation"))
	):
		return {}
	doc = frappe.new_doc("Payment Receipt")
	draft_fields = (
		"service_contract",
		"payment_date",
		"mode_of_payment",
		"bank_deposit",
		"bank_deposit_amount",
		"pos_terminal",
		"card_amount",
		"pos_reference",
		"supporting_attachment",
		"payment_items",
		"advance_deposit_amount",
		"advance_authorized_destination",
		"advance_eligible_concepts",
		"advance_estimated_periods",
		"refinancing_operation_type",
		"debt_refinancing",
		"refinancing_operation_amount",
		"capital_recalculation_mode",
		"early_installments",
		"advance_to_apply_amount",
		"use_available_advance",
		"requested_available_credit",
	)
	for field in draft_fields:
		if field in values:
			doc.set(field, values[field])
	doc._validate_contract()
	requires_confirmation = doc._validate_and_compute_all(preview=True)
	if cint(for_submission):
		quantum, precision = get_currency_quantum()
		return (
			{
				"required": format(to_decimal(doc.cash_portion_total, quantum), "f"),
				"precision": precision,
			}
			if requires_confirmation
			else {}
		)
	keys = (
		"receipt_operation_type",
		"mode_of_payment",
		"bank_account",
		"bank_deposit_amount",
		"card_amount",
		"total_to_pay",
		"current_debt",
		"total_pending",
		"net_cash_retained",
		"advance_applied_total",
		"projected_late_surcharges_total",
		"new_advance_total",
		"remaining_advance_balance",
		"refinancing_operation_amount",
		"selected_obligations_total",
		"available_credit_balance",
		"available_credit_applied",
		"remaining_available_credit",
		"total_settled",
		"requested_available_credit",
		"unclassified_balance",
		"cash_portion_total",
		"non_cash_portion_total",
	)
	return {
		**{key: doc.get(key) for key in keys},
		"late_surcharge_lines": doc.flags.late_surcharge_lines or [],
		"quoted_installments": [
			{
				"installment_number": row.installment_number,
				"scheduled_generation_date": row.scheduled_generation_date,
				"early_payable_amount": row.early_payable_amount,
			}
			for row in doc.early_installments or []
		],
	}


@frappe.whitelist(methods=["POST"])
def create_payment_receipt(
	receipt: str | dict,
	request_id: str | None = None,
) -> dict:
	"""Create a Payment Receipt draft idempotently."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	frappe.has_permission("Payment Receipt", "create", throw=True)
	import copy

	values = frappe.parse_json(receipt) if isinstance(receipt, str) else copy.deepcopy(dict(receipt or {}))
	if not isinstance(values, dict):
		frappe.throw(_("Invalid Payment Receipt payload."))
	req_id = _require_receipt_request_id(request_id)
	payload_hash = canonical_payload_digest({"actor": frappe.session.user, "action": "create", "values": values})
	sc_name = (values.get("service_contract") or "").strip()
	is_treasury_enabled(for_financial_operation=True)
	if sc_name:
		frappe.db.sql(
			"SELECT name FROM `tabService Contract` WHERE name = %s FOR UPDATE",
			(sc_name,),
		)
	if req_id:
		replay = _check_action_idempotency(None, "create", req_id, payload_hash)
		if replay is not None:
			return replay
	doc = frappe.new_doc("Payment Receipt")
	for key, val in values.items():
		if key != "status" and doc.meta.has_field(key):
			doc.set(key, val)

	try:
		with isolated_savepoint("pr_create_req_id"):
			doc.insert()
			result = {"name": doc.name, "status": doc.status, "modified": str(doc.modified)}
			_persist_request_slot(doc, "create", req_id, payload_hash, result)
	except Exception as exc:
		return _recover_receipt_collision(exc, "create", req_id, payload_hash)
	return result


@frappe.whitelist(methods=["POST"])
def submit_payment_receipt(
	receipt_name: str,
	cash_confirmation: str | dict | None = None,
	expected_modified: str | None = None,
	request_id: str | None = None,
) -> dict:
	"""Submit a draft Payment Receipt under canonical locks with request_id idempotency."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	req_id = _require_receipt_request_id(request_id)
	conf = frappe.parse_json(cash_confirmation) if isinstance(cash_confirmation, str) else cash_confirmation
	payload_hash = canonical_payload_digest(
		{"actor": frappe.session.user, "action": "submit", "name": receipt_name,
		 "expected_modified": str(expected_modified or ""), "cash_confirmation": conf}
	)
	frappe.has_permission("Payment Receipt", "submit", doc=receipt_name, throw=True)
	probe = frappe.db.get_value("Payment Receipt", receipt_name, ["name", "service_contract"], as_dict=True)
	if not probe:
		frappe.throw(_("Payment Receipt {0} does not exist.").format(receipt_name), frappe.DoesNotExistError)
	is_treasury_enabled(for_financial_operation=True)
	lock_contract_obligations_and_sources(probe.service_contract)
	doc = frappe.get_doc("Payment Receipt", receipt_name, for_update=True)
	doc.check_permission("submit")
	if doc.service_contract != probe.service_contract:
		frappe.throw(_("Payment Receipt {0} was modified concurrently. Reload and retry.").format(doc.name))
	if req_id:
		replay = _check_action_idempotency(doc, "submit", req_id, payload_hash)
		if replay is not None:
			return replay
	if expected_modified and str(doc.modified) != str(expected_modified):
		frappe.throw(_("Payment Receipt {0} was modified concurrently. Reload and retry.").format(doc.name))
	if isinstance(conf, dict):
		doc.__dict__["__cash_confirmation"] = conf
	token = _receipt_command.set((doc, req_id, payload_hash))
	try:
		with isolated_savepoint("pr_submit_req_id"):
			with authorized_execution_plan(
				doc,
				issuer=PaymentReceipt._execution_issuer,
				operation="submit_payment_receipt",
				action="submit",
				from_docstatus=0,
				to_docstatus=1,
				from_status="Draft",
				expected_modified=str(doc.modified),
				payload=(req_id, payload_hash),
			):
				doc.submit()
			result = {
				"name": doc.name,
				"status": doc.status,
				"receipt_operation_type": doc.receipt_operation_type,
				"total_to_pay": flt(doc.total_to_pay),
				"modified": str(doc.modified),
			}
			_persist_request_slot(doc, "submit", req_id, payload_hash, result)
	except Exception as exc:
		return _recover_receipt_collision(exc, "submit", req_id, payload_hash, doc)
	finally:
		_receipt_command.reset(token)
	return result


def desk_savedocs_submit(parsed: dict, action: str):
	from frappe.desk.form.save import run_onload, send_updated_docs

	name = parsed.get("name")
	modified = parsed.get("modified")
	submit_payment_receipt(
		name,
		cash_confirmation=parsed.get("__cash_confirmation"),
		expected_modified=modified,
		request_id=f"DESK-SUBMIT:{name}:{modified}",
	)
	doc = frappe.get_doc("Payment Receipt", name)
	run_onload(doc)
	send_updated_docs(doc)
	frappe.msgprint(_("Submitted"), indicator="green", alert=True)
	return doc


def _historical_accreditation_file_digest(attachment: str) -> str:
	path = Path(frappe.get_site_path("private", "files", Path(attachment).name))
	return hashlib.sha256(path.read_bytes()).hexdigest()


@frappe.whitelist(methods=["POST"])
def accredit_historical_bank_receipt(
	receipt_name: str,
	bank_account: str,
	accreditation_date: str,
	bank_reference: str,
	amount,
	attachment: str,
	verification_note: str,
	expected_modified: str,
	request_id: str,
) -> dict:
	"""Record authorized review of bank evidence for an eligible cutover receipt."""
	frappe.only_for(("Collections Manager", "System Manager"))
	doc = frappe.get_doc("Payment Receipt", receipt_name, for_update=True)
	doc.check_permission("write")
	quantum, _precision = get_currency_quantum()
	recorded_amount = get_tender_breakdown(doc, quantum)["legacy_non_cash"]
	origin = doc._historical_bank_origin(recorded_amount, quantum)
	req_id = _require_receipt_request_id(request_id)
	if cint(doc.docstatus) != 1 or to_decimal(amount, quantum) != recorded_amount:
		frappe.throw(_("Accreditation must match the original amount of a submitted historical bank receipt."))
	note = (verification_note or "").strip()
	if not accreditation_date or not note or not attachment:
		frappe.throw(_("Accreditation date, private attachment and verification note are required."))
	date_verified = getdate(accreditation_date)
	if date_verified > local_today():
		frappe.throw(_("The accreditation date cannot be in the future."))
	get_authorized_bank_account(bank_account, ptype="read", require_enabled=False)
	file_url = validate_private_supporting_attachment(
		attachment, field_label=_("Historical Accreditation Attachment")
	)
	evidence = {
		"origin_digest": canonical_payload_digest(origin),
		"bank_account": bank_account,
		"reference": clean_bank_statement_reference(bank_reference),
		"date": str(date_verified),
		"amount": str(recorded_amount),
		"attachment": file_url,
		"file_digest": _historical_accreditation_file_digest(file_url),
		"verification_note": note,
		"verified_by": frappe.session.user,
		"request_id": req_id,
		"expected_modified": str(expected_modified),
	}
	digest = canonical_payload_digest(evidence)
	existing = frappe.parse_json(doc.legacy_accreditation_evidence or "{}")
	if cint(doc.legacy_accreditation_verified):
		if isinstance(existing, dict) and existing.get("request_digest") == digest:
			return {"name": receipt_name, "verified": True, "modified": existing["modified"]}
		frappe.throw(_("Accreditation has already been recorded for this Payment Receipt."))
	if str(doc.modified) != str(expected_modified):
		frappe.throw(_("Payment Receipt {0} was modified concurrently. Reload and retry.").format(doc.name))
	verified_at = local_now()
	evidence.update(request_digest=digest, verified_at=str(verified_at), modified=str(verified_at))
	# The receipt is already finalized. Write only the authenticated evidence and its audit version.
	frappe.db.set_value(doc.doctype, doc.name, {
		"legacy_accreditation_verified": 1,
		"legacy_accreditation_evidence": json.dumps(evidence, sort_keys=True),
	}, modified=verified_at)
	return {"name": receipt_name, "verified": True, "modified": str(verified_at)}


@frappe.whitelist(methods=["POST"])
def cancel_payment_receipt_with_reason(
	receipt_name: str,
	cancellation_reason: str,
	cash_cancellation_disposition: str | None = None,
	refund_source_type: str | None = None,
	refund_source_name: str | None = None,
	card_cancellation_disposition: str | None = None,
	card_reversal_reference: str | None = None,
	historical_bank_disposition: str | None = None,
	refund_bank_account: str | None = None,
	historical_refund_reference: str | None = None,
	historical_refund_date: str | None = None,
	historical_refund_attachment: str | None = None,
	historical_same_day_cutoff_classification: str | None = None,
	historical_cutoff_determination_note: str | None = None,
	container_type: str | None = None,
	container_name: str | None = None,
	expected_modified: str | None = None,
	request_id: str | None = None,
) -> dict:
	"""Controlled cancellation helper recording mandatory reason and per-leg dispositions before cancel."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	clean_reason = (cancellation_reason or "").strip()
	if not clean_reason:
		frappe.throw(_("Cancellation Reason is required."))

	eff_source_type = (refund_source_type or container_type or "").strip() or None
	eff_source_name = (refund_source_name or container_name or "").strip() or None
	req_id = _require_receipt_request_id(request_id)
	payload_hash = canonical_payload_digest({
		"actor": frappe.session.user,
		"action": "cancel",
		"name": receipt_name,
		"expected_modified": str(expected_modified or ""),
		"cancellation_reason": clean_reason,
		"cash_cancellation_disposition": (cash_cancellation_disposition or "").strip(),
		"refund_source_type": eff_source_type or "",
		"refund_source_name": eff_source_name or "",
		"card_cancellation_disposition": (card_cancellation_disposition or "").strip(),
		"card_reversal_reference": (card_reversal_reference or "").strip(),
		"historical_bank_disposition": (historical_bank_disposition or "").strip(),
		"refund_bank_account": (refund_bank_account or "").strip(),
		"historical_refund_reference": (historical_refund_reference or "").strip(),
		"historical_refund_date": str(historical_refund_date or ""),
		"historical_refund_attachment": (historical_refund_attachment or "").strip(),
		"historical_same_day_cutoff_classification": (historical_same_day_cutoff_classification or "").strip(),
		"historical_cutoff_determination_note": (historical_cutoff_determination_note or "").strip(),
	})

	frappe.has_permission("Payment Receipt", "cancel", doc=receipt_name, throw=True)
	probe = frappe.db.get_value("Payment Receipt", receipt_name, ["name", "service_contract"], as_dict=True)
	if not probe:
		frappe.throw(_("Payment Receipt {0} does not exist.").format(receipt_name), frappe.DoesNotExistError)
	treasury_active = is_treasury_enabled(for_financial_operation=True)
	lock_contract_obligations_and_sources(probe.service_contract)
	doc = frappe.get_doc("Payment Receipt", receipt_name, for_update=True)
	doc.check_permission("cancel")
	if doc.service_contract != probe.service_contract:
		frappe.throw(_("Payment Receipt {0} was modified concurrently. Reload and retry.").format(doc.name))
	if req_id:
		replay = _check_action_idempotency(doc, "cancel", req_id, payload_hash)
		if replay is not None:
			return replay
	if expected_modified and str(doc.modified) != str(expected_modified):
		frappe.throw(_("Payment Receipt {0} was modified concurrently. Reload and retry.").format(doc.name))

	doc.flags.treasury_active = treasury_active
	doc.cancellation_reason = clean_reason
	if cash_cancellation_disposition:
		doc.cash_cancellation_disposition = cash_cancellation_disposition
	if eff_source_type:
		doc.refund_source_type = eff_source_type
	if eff_source_name:
		doc.refund_source_name = eff_source_name
	if card_cancellation_disposition:
		doc.card_cancellation_disposition = card_cancellation_disposition
	if card_reversal_reference is not None:
		doc.card_reversal_reference = card_reversal_reference
	if historical_bank_disposition:
		doc.historical_bank_disposition = historical_bank_disposition
	if refund_bank_account:
		doc.refund_bank_account = refund_bank_account
	if historical_refund_reference is not None:
		doc.historical_refund_reference = historical_refund_reference
	if historical_refund_date:
		doc.historical_refund_date = historical_refund_date
	if historical_refund_attachment:
		doc.historical_refund_attachment = historical_refund_attachment
	if historical_same_day_cutoff_classification:
		doc.historical_same_day_cutoff_classification = historical_same_day_cutoff_classification
	if historical_cutoff_determination_note is not None:
		doc.historical_cutoff_determination_note = historical_cutoff_determination_note

	token = _receipt_command.set((doc, req_id, payload_hash))
	try:
		with isolated_savepoint("pr_cancel_req_id"):
			with authorized_execution_plan(
				doc,
				issuer=PaymentReceipt._execution_issuer,
				operation="cancel_payment_receipt",
				action="cancel",
				from_docstatus=1,
				to_docstatus=2,
				from_status="Paid",
				expected_modified=str(doc.modified),
				payload=(req_id, payload_hash),
			):
				doc.cancel()
			result = {
				"name": doc.name,
				"status": doc.status,
				"cash_cancellation_disposition": doc.cash_cancellation_disposition,
				"card_cancellation_disposition": doc.card_cancellation_disposition,
				"historical_bank_disposition": doc.historical_bank_disposition,
				"deposit_application_state": doc.deposit_application_state,
			}
			_persist_request_slot(doc, "cancel", req_id, payload_hash, result)
	except Exception as exc:
		return _recover_receipt_collision(exc, "cancel", req_id, payload_hash, doc)
	finally:
		_receipt_command.reset(token)
	return result


def _receipt_list_scope(filters, fields):
	return frappe.get_list(
		_RECEIPT_DOCTYPE,
		filters=filters,
		fields=["name", *fields],
		distinct=True,
		order_by="name",
		run=False,
	).as_("receipts")


def _count_receipts_when(condition, alias):
	return Count(Case().when(condition, 1)).as_(alias)


def _receipt_quick_filter_counts(filters, start, end, permitted):
	scope = _receipt_list_scope(filters, [])
	rows = frappe.qb.DocType(_RECEIPT_DOCTYPE)
	query = frappe.qb.from_(scope).join(rows).on(rows.name == scope.name).select(Count(rows.name).as_("count"))
	if "creation" in permitted:
		query = query.select(_count_receipts_when((rows.creation >= start) & (rows.creation < end), "today"))
	if "docstatus" in permitted:
		query = query.select(_count_receipts_when(rows.docstatus == 0, "drafts"))
	if {"docstatus", "status"} <= permitted:
		paid = (rows.docstatus == 1) & (rows.status == "Paid")
		query = query.select(_count_receipts_when(paid, "paid"))
	if {"docstatus", "status", "receipt_operation_type"} <= permitted:
		credit_app = (
			(rows.docstatus == 1)
			& (rows.status == "Paid")
			& (rows.receipt_operation_type == "Credit Application")
		)
		query = query.select(_count_receipts_when(credit_app, "credit_applications"))
	return query.run(as_dict=True)[0]


def _receipt_list_daily(start, end, quantum, permitted):
	daily: dict = {}
	if "creation" in permitted:
		registered = _receipt_list_scope([["creation", ">=", start], ["creation", "<", end]], [])
		daily["registered_count"] = frappe.qb.from_(registered).select(Count(registered.name)).run()[0][0]
	if {"docstatus", "status", "payment_date", *_TENDER_BREAKDOWN_FIELDS} <= permitted:
		receipts = frappe.get_list(
			_RECEIPT_DOCTYPE,
			filters=[
				["docstatus", "=", 1],
				["status", "=", "Paid"],
				["payment_date", ">=", start],
				["payment_date", "<", end],
			],
			fields=list(_TENDER_BREAKDOWN_FIELDS),
			order_by=None,
		)
		confirmed = {
			key: {"amount": Decimal(0), "count": 0}
			for key in ("total", "cash", "bank", "card", "credit_application")
		}
		for receipt in receipts:
			parts = get_tender_breakdown(receipt, quantum)
			if parts["operation_type"] == "Credit Application":
				if parts["credit_applied"] > 0:
					confirmed["credit_application"]["amount"] += parts["credit_applied"]
					confirmed["credit_application"]["count"] += 1
				continue
			bank_val = (parts["bank_deposit"] + parts["legacy_non_cash"]).quantize(quantum)
			for key, amount in (
				("total", parts["external_total"]),
				("cash", parts["cash"]),
				("bank", bank_val),
				("card", parts["card"]),
			):
				if amount > 0:
					confirmed[key]["amount"] += amount
					confirmed[key]["count"] += 1
		daily.update(confirmed)
	return daily


@frappe.whitelist(methods=["POST"])
@frappe.read_only()
def get_payment_receipt_list_summary(filters=None, include_daily=False):
	"""Read the List View population and institutional daily amounts under native permissions."""
	frappe.has_permission(_RECEIPT_DOCTYPE, "read", throw=True)
	filters = frappe.parse_json(filters) if filters else []
	permitted = set(get_permitted_fields(_RECEIPT_DOCTYPE, permission_type="read", ignore_virtual=True))
	today = str(local_today())
	start, end = f"{today} 00:00:00", f"{add_days(today, 1)} 00:00:00"
	currency = get_institutional_currency()
	quantum, precision = get_currency_quantum(currency)
	result = {
		"today": today,
		"currency": currency,
		"precision": precision,
		"quick_counts": _receipt_quick_filter_counts(filters, start, end, permitted),
	}
	if cint(include_daily):
		result["daily"] = _receipt_list_daily(start, end, quantum, permitted)
	return result


def on_pos_terminal_identity_change(doc, method=None) -> None:
	"""Veto changing Bank Account or Terminal Identifier on a POS Terminal used by any Payment Receipt."""
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabPayment Receipt`
		WHERE pos_terminal = %s
		LIMIT 1 LOCK IN SHARE MODE
		""",
		(doc.name,),
	)
	if rows:
		frappe.throw(
			_("Cannot modify Bank Account or Terminal Identifier on POS Terminal {0} because it is referenced by Payment Receipt {1}.").format(
				doc.name, rows[0][0]
			)
		)


def on_pos_terminal_trash(doc, method=None) -> None:
	"""Veto deleting a POS Terminal referenced by any Payment Receipt."""
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabPayment Receipt`
		WHERE pos_terminal = %s
		LIMIT 1 LOCK IN SHARE MODE
		""",
		(doc.name,),
	)
	if rows:
		frappe.throw(
			_("Cannot delete POS Terminal {0} because it is referenced by Payment Receipt {1}.").format(
				doc.name, rows[0][0]
			)
		)


def get_legacy_unmigrated_advance_balances(contract_names: list[str]) -> dict[str, Decimal]:
	"""Return remaining legacy Payment Receipt Item advance balances grouped by Service Contract."""
	contracts = sorted({c for c in (contract_names or []) if c})
	if not contracts:
		return {}
	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)
	rows = frappe.db.sql(
		"""
		SELECT pr.service_contract, COALESCE(SUM(pri.balance), 0) AS bal
		FROM `tabPayment Receipt Item` pri
		INNER JOIN `tabPayment Receipt` pr ON pr.name = pri.parent
		WHERE pr.service_contract IN %(contracts)s
		  AND pr.docstatus = 1
		  AND pri.balance > 0
		GROUP BY pr.service_contract
		""",
		{"contracts": tuple(contracts)},
		as_dict=True,
	)
	result = {c: zero for c in contracts}
	for row in rows:
		result[row.service_contract] = to_decimal(row.bal, quantum)
	return result


def on_regularization_dependency_validation(
	doc,
	method=None,
	*,
	seal=None,
	check_mode: str = "bill_replacement",
	debt_names=(),
	monthly_bill: str | None = None,
	lock: bool = False,
) -> None:
	"""Owner dependency gate blocking Bill Replacement when any obligation is referenced by a submitted receipt."""
	message = regularization_blocker(debt_names, monthly_bill, check_mode=check_mode, lock=lock)
	seal.record("Payment Receipt", ok=not message, reason=message or "")


def regularization_blocker(debt_names, monthly_bill, *, check_mode="bill_replacement", lock=False):
	names = tuple(sorted({str(d).strip() for d in (debt_names or ()) if d and str(d).strip()}))
	if check_mode == "bill_replacement" and names:
		lock_clause = " LOCK IN SHARE MODE" if lock else ""
		referenced = bool(
			frappe.db.sql(
				f"""
				SELECT name
				FROM `tabPayment Receipt Item`
				WHERE debt_ledger_entry IN %(debts)s
				  AND docstatus = 1
				LIMIT 1{lock_clause}
				""",
				{"debts": names},
			)
		)
		if referenced:
			msg = _("Monthly Bill {0} is referenced by a submitted receipt.").format(
				monthly_bill or names[0]
			)
			return msg
	return None



def evaluate_closure_gate_receipt_advances(
	contract_doc,
	method=None,
	*,
	seal,
	contract,
	closing_dt,
	quantum,
	lock: bool = False,
) -> None:
	"""Closure Gate (receipt_advances, L7): verify zero legacy unmigrated advance balances on submitted Payment Receipts."""
	for_update = " FOR UPDATE" if lock else ""
	submitted = frappe.db.sql(
		f"""
		SELECT name
		FROM `tabPayment Receipt`
		WHERE service_contract = %s
		  AND docstatus = 1
		ORDER BY name ASC
		{for_update}
		""",
		(contract.name,),
		as_dict=True,
	)
	reasons: list[str] = []
	indeterminate = False
	submitted_names = tuple(r.name for r in submitted)
	if submitted_names:
		items = frappe.db.sql(
			f"""
			SELECT parent, name, amount, balance
			FROM `tabPayment Receipt Item`
			WHERE parent IN %s
			ORDER BY parent ASC, idx ASC
			{for_update}
			""",
			(submitted_names,),
			as_dict=True,
		)
		for item in items:
			amt = to_decimal(item.amount, quantum)
			bal = to_decimal(item.balance, quantum)
			if bal < Decimal("0") or bal > amt:
				indeterminate = True
				reasons.append(
					_("Payment Receipt {0} has inconsistent advance item balance ({1}).").format(
						item.parent, bal
					)
				)
			elif bal >= quantum:
				reasons.append(
					_("Unused advance balance of {0} remains on Payment Receipt {1}.").format(
						bal, item.parent
					)
				)
	if not reasons:
		seal.record("receipt_advances", ok=True, summary={"status": "passed", "reasons": [], "details": {}})
	else:
		status = "indeterminate" if indeterminate else "impediment"
		seal.record(
			"receipt_advances",
			ok=False,
			reason="; ".join(reasons),
			summary={"status": status, "reasons": reasons, "details": {}},
		)


def validate_debt_void(debt, method=None):
	if frappe.db.exists("DocType", "Payment Receipt Item"):
		active_receipt = frappe.db.sql(
			"""
			SELECT pr.name
			FROM `tabPayment Receipt Item` pri
			INNER JOIN `tabPayment Receipt` pr ON pr.name = pri.parent
			WHERE pri.debt_ledger_entry = %s
			  AND pr.docstatus = 1
			  AND pr.status != 'Cancelled'
			LIMIT 1 LOCK IN SHARE MODE
			""",
			(debt.name,),
		)
		if active_receipt:
			frappe.throw(
				_("Cannot void obligation {0} because submitted Payment Receipt {1} references it.").format(
					debt.name, active_receipt[0][0]
				)
			)


def on_treasury_transition_validation(doc, method=None, *, active_cycle_name=None, seal):
	count = frappe.db.sql(
		"""SELECT COUNT(*) FROM `tabPayment Receipt`
		WHERE docstatus = 0 AND cash_portion_total > 0
		LOCK IN SHARE MODE""",
	)[0][0]
	reason = _("Pending cash receipts ({0})").format(count)
	seal.record("Payment Receipt", ok=not count, reason=reason)

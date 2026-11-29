# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Payment Receipt coordinator: debt settlement, partial payments, monthly advance deposits, cash change, and refinancing."""

from __future__ import annotations

import hashlib
import json
import re
from calendar import month_name
from datetime import date
from decimal import Decimal, InvalidOperation

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, add_months, cint, flt, get_datetime, getdate

from qota.billing.doctype.billing_settings.billing_settings import get_regularization_charge_mode
from qota.billing.doctype.monthly_bill.monthly_bill import get_pending_billing_periods, project_monthly_billing_breakdown
from qota.billing.doctype.service_charge.service_charge import (
	materialize_monthly_bill_late_surcharges,
	project_monthly_bill_late_surcharges,
	reverse_triggered_late_surcharges,
)
from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import (
	AVAILABLE_CREDIT,
	MONTHLY_ADVANCE,
	consume_advance_fifo,
	get_contract_balance_breakdown,
	record_advance_credit,
	reverse_advance_movements_for_reference,
)
from qota.collections.doctype.collections_settings.collections_settings import get_collections_settings
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	apply_dle_settlement,
	get_operative_monthly_bill,
	get_uncovered_reconnection_obligations,
	period_sort_key,
	validate_chronological_settlement,
)
from qota.collections.doctype.debt_refinancing.debt_refinancing import (
	compute_proportional_accrued_interest,
	execute_capital_payment_from_receipt,
	execute_early_installments_from_receipt,
	execute_early_settlement_from_receipt,
	expire_overdue_proposals,
	formalize_refinancing_from_receipt,
	quote_capital_payment,
	quote_early_installments,
	reverse_refinancing_formalization,
	reverse_refinancing_operation_from_receipt,
)
from qota.common.dates import local_now, local_today
from qota.common.events import queue_domain_event
from qota.common.money import get_currency_quantum, to_decimal


REFINANCING_OP_TYPES = (
	"None",
	"Down Payment Formalization",
	"Early Installment Payment",
	"Capital Payment",
	"Early Full Settlement",
)

# Desk renders these rows from the actual operation fields. They are excluded
# from settlement and persistence as independent payment items.
OPERATION_DISPLAY_CONCEPTS = {"Monthly Advance", "Down Payment", "Late Payment Surcharge", *REFINANCING_OP_TYPES[2:]}


def _parse_cash_amount(value, quantum: Decimal) -> Decimal:
	"""Validate the unrounded amount before Frappe coerces any monetary fields."""
	# A Frappe Currency column is DECIMAL(21,9).
	if isinstance(value, str) and re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]+)?", value):
		try:
			amount = Decimal(value)
			if amount.as_tuple().exponent >= quantum.as_tuple().exponent and to_decimal(float(amount), quantum) == amount:
				return amount.quantize(quantum)
		except (InvalidOperation, OverflowError):
			pass
	frappe.throw(_("Enter a valid nonnegative amount using at most {0} decimal places.").format(-quantum.as_tuple().exponent))


def _late_charge_debt(monthly_bill: str) -> str | None:
	return frappe.db.get_value("Debt Ledger Entry", {
		"reference_doctype": "Monthly Bill", "reference_name": monthly_bill,
		"entry_type": "Monthly Fee", "docstatus": ["!=", 2],
	}, "name")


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
					**debt, "debt_id": None, "regularization_group": None,
					"payment_concept": "Monthly Fee", "amount": Decimal(0),
				}
				lines.append(bill_groups[bill])
			bill_groups[bill]["amount"] += to_decimal(debt.amount, quantum)
			continue
		reg = debt.get("regularization_group")
		if charge_mode == "Consolidated" and reg:
			if reg not in reg_groups:
				reg_groups[reg] = {
					**debt, "debt_id": None, "monthly_bill_group": None,
					"regularization_group": reg, "payment_concept": "Regularization Adjustment",
					"description": _("Billing Adjustment {0}").format(reg),
					"amount": Decimal(0), "_periods": [], "_due_dates": [],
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


def _find_receipt_refinancing(contract, status, fields, *, for_update=False):
	filters = {"service_contract": contract, "docstatus": 1, "status": status}
	if status == "Pending Down Payment":
		filters["down_payment_expires_at"] = [">=", local_now()]
	agreements = frappe.get_all("Debt Refinancing", filters=filters, fields=fields, limit=2)
	if len(agreements) > 1:
		frappe.throw(
			_("Service Contract {0} has multiple refinancing agreements in status {1}.").format(contract, _(status))
		)
	if not agreements:
		return None
	if for_update:
		return frappe.db.get_value(
			"Debt Refinancing", agreements[0].name, fields, as_dict=True, for_update=True
		)
	return agreements[0]


def _assert_cash_session_not_closed(cash_session: str | None) -> None:
	if not cash_session or not frappe.db.exists("DocType", "Cash Session"):
		return
	if frappe.db.get_value("Cash Session", cash_session, "status") == "Closed":
		frappe.throw(
			_("Cash Session {0} is Closed. Reversing or modifying receipts in closed sessions is prohibited.").format(
				cash_session
			)
		)


def _premises_location(premises: str | None) -> str:
	if not premises:
		return ""
	location = frappe.db.get_value(
		"Premises", premises, ["sector", "block", "house_number", "address_reference"], as_dict=True
	)
	if not location:
		return ""
	parts = []
	if location.sector:
		parts.append(_("Sector {0}").format(location.sector))
	if location.block:
		parts.append(_("Block {0}").format(location.block))
	if location.house_number:
		parts.append(_("House Number {0}").format(location.house_number))
	if location.address_reference:
		parts.append(location.address_reference)
	return ", ".join(parts)


class PaymentReceipt(Document):
	"""Submittable payment receipt coordinating debt settlements, monthly advance deposits, cash change, and refinancing."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF
		from qota.collections.doctype.payment_receipt_advance_concept.payment_receipt_advance_concept import PaymentReceiptAdvanceConcept
		from qota.collections.doctype.payment_receipt_advance_period.payment_receipt_advance_period import PaymentReceiptAdvancePeriod
		from qota.collections.doctype.payment_receipt_early_installment.payment_receipt_early_installment import PaymentReceiptEarlyInstallment
		from qota.collections.doctype.payment_receipt_item.payment_receipt_item import PaymentReceiptItem

		advance_applied_total: DF.Currency
		advance_authorized_destination: DF.Literal["Monthly Fee Only", "Selected Concepts", "Any Authorized Concept"]
		advance_deposit_amount: DF.Currency
		advance_eligible_concepts: DF.Table[PaymentReceiptAdvanceConcept]
		advance_estimated_periods: DF.Table[PaymentReceiptAdvancePeriod]
		advance_to_apply_amount: DF.Currency
		amended_from: DF.Link | None
		available_advance_balance: DF.Currency
		cancellation_reason: DF.SmallText | None
		cancelled_at: DF.Datetime | None
		cancelled_by: DF.Link | None
		capital_recalculation_mode: DF.Literal["Reduce Term", "Reduce Installment"]
		cash_received_amount: DF.Currency
		cash_session: DF.Data | None
		change_returned_amount: DF.Currency
		current_debt: DF.Currency
		debt_refinancing: DF.Link | None
		early_installments: DF.Table[PaymentReceiptEarlyInstallment]
		edit_posting_date: DF.Check
		full_name: DF.Data | None
		mode_of_payment: DF.Literal["Cash", "Bank Transfer", "Check", "Credit Card"]
		net_cash_retained: DF.Currency
		new_advance_total: DF.Currency
		payment_date: DF.Datetime
		payment_items: DF.Table[PaymentReceiptItem]
		pending_down_payment_amount: DF.Currency
		premises: DF.Link | None
		premises_location: DF.SmallText | None
		projected_late_surcharges_total: DF.Currency
		reference_no: DF.Data | None
		refinancing_operation_amount: DF.Currency
		refinancing_operation_type: DF.Literal["None", "Down Payment Formalization", "Early Installment Payment", "Capital Payment", "Early Full Settlement"]
		remaining_advance_balance: DF.Currency
		remarks: DF.SmallText | None
		selected_obligations_total: DF.Currency
		service_contract: DF.Link
		status: DF.Literal["Draft", "Paid", "Cancelled"]
		subscriber: DF.Link | None
		subscriber_surplus_authorization: DF.Check
		surplus_action: DF.Literal["", "Return Change", "Retain as Advance"]
		surplus_amount: DF.Currency
		surplus_retained_amount: DF.Currency
		total_pending: DF.Currency
		total_to_pay: DF.Currency
		unallocated_amount: DF.Currency
		use_available_advance: DF.Check
	# end: auto-generated types

	def load_doc_before_save(self, *, raise_exception: bool = False):
		# Contract closure locks this receipt after the contract. Take the
		# contract lock before Frappe loads and locks an existing receipt.
		if self.service_contract:
			frappe.db.get_value("Service Contract", self.service_contract, "name", for_update=True)
		return super().load_doc_before_save(raise_exception=raise_exception)

	def validate(self) -> None:
		submitting = cint(self.docstatus) == 1
		self._validate_contract(for_update=True)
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
		if not sc or cint(sc.docstatus) != 1 or sc.status in ("Closed", "Cancelled"):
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
			item for item in self.payment_items or []
			if item.debt_ledger_entry or item.monthly_bill_group or item.regularization_group
			or item.payment_concept not in OPERATION_DISPLAY_CONCEPTS
		]
		submitting = cint(self.docstatus) == 1
		charge_mode = get_regularization_charge_mode()
		pending = _read_pending_balances(self.service_contract, self.payment_date, lock=submitting, project_late=False)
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

		if cint(self.use_available_advance) or to_decimal(self.advance_to_apply_amount, quantum):
			frappe.throw(_("Convert monthly advances to available credit before using them on a Payment Receipt."))

		for item in self.payment_items or []:
			if to_decimal(item.requested_advance_amount, quantum):
				frappe.throw(_("Convert monthly advances to available credit before using them on a Payment Receipt."))
			self.resolve_item_debt(item)
			if not item.debt_ledger_entry:
				frappe.throw(_("Each payment obligation must refer to an eligible Debt Ledger Entry."))
			amt_dec = to_decimal(item.amount, quantum)
			if amt_dec < quantum:
				frappe.throw(_("Every Payment Receipt Item must have an amount greater than zero."))
			item.amount = float(amt_dec)

			dle = frappe.db.get_value(
				"Debt Ledger Entry",
				item.debt_ledger_entry,
				[
					"name",
					"docstatus",
					"service_contract",
					"entry_type",
					"billing_period",
					"due_date",
					"outstanding_amount",
					"is_reserved",
					"reserved_by_refinancing",
					"reserved_until",
					"description",
					"reference_doctype",
					"reference_name",
					"monthly_bill",
					"is_independent_charge",
				],
				as_dict=True,
				for_update=cint(self.docstatus) == 1,
			)
			if not dle or cint(dle.docstatus) == 2 or dle.service_contract != self.service_contract:
				frappe.throw(_("Invalid Debt Ledger Entry {0} for this contract.").format(item.debt_ledger_entry))
			if cint(dle.is_reserved) and (
				not dle.reserved_until or get_datetime(dle.reserved_until) >= local_now()
			):
				frappe.throw(
					_(
						"Obligation {0} is reserved by Debt Refinancing {1} and cannot be paid directly on an ordinary receipt."
					).format(dle.name, dle.reserved_by_refinancing)
				)
			selection = pending_by_id.get(dle.name)
			if not selection:
				frappe.throw(_("Obligation {0} is already fully settled.").format(dle.name))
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
				late_debt = dle.name if dle.entry_type == "Monthly Fee" else _late_charge_debt(item.monthly_bill_group)
				if late_debt:
					late_debts[late_debt] = (item.monthly_bill_group, item.billing_period)
		late_quotes = []
		late_lines = []
		for debt in sorted(late_debts):
			closed_amount = zero
			for charge in project_monthly_bill_late_surcharges(debt, pay_dt):
				closed_amount += to_decimal(charge["amount"], quantum)
			if closed_amount:
				bill, period = late_debts[debt]
				late_quotes.append((debt, str(closed_amount)))
				late_lines.append({"bill": bill, "period": period, "amount": float(closed_amount)})
				projected_surcharges_total += closed_amount
		self.flags.late_charge_debts = sorted(late_debts)
		self.flags.late_surcharge_lines = late_lines
		self.late_surcharge_breakdown = json.dumps(late_lines) if late_lines else None
		# Validate chronological order per concept
		for concept, payments in selected_by_concept.items():
			validate_chronological_settlement(
				self.service_contract, concept, payments, quantum, for_update=cint(self.docstatus) == 1
			)

		# Validate Reconnection Fee eligibility
		self.validate_reconnection_fee_eligibility(quantum)

		# 2. Validate Refinancing Operation (if selected)
		ref_op_amount = zero
		if ref_op != "None":
			ref_op_amount = self._validate_refinancing_operation(quantum, pay_dt)
		else:
			self.debt_refinancing = None
			self.refinancing_operation_amount = 0.0
			self.early_installments = []

		# 3. Validate Advance Deposit
		adv_deposit = to_decimal(self.advance_deposit_amount or 0, quantum)
		if adv_deposit < zero:
			frappe.throw(_("Advance Deposit Amount cannot be negative."))
		self.advance_deposit_amount = float(adv_deposit)
		self._validate_estimated_periods(adv_deposit, quantum, pay_dt)

		if not preview and not self.payment_items and ref_op == "None" and adv_deposit < quantum:
			frappe.throw(
				_("Add at least one obligation, advance deposit, or refinancing operation to the Payment Receipt.")
			)

		balances = get_contract_balance_breakdown(self.service_contract, lock=submitting)
		avail_adv, avail_credit = balances[MONTHLY_ADVANCE], balances[AVAILABLE_CREDIT]
		self.available_advance_balance = float(avail_adv)
		self.available_credit_balance = float(avail_credit)
		self.unclassified_balance = float(balances[None])
		self.available_credit_application = cfg.available_credit_application
		total_settled = (items_total + projected_surcharges_total + ref_op_amount).quantize(quantum)
		credit = self._available_credit_to_apply(total_settled, avail_credit, quantum)
		total_obligation_cash = (total_settled - credit).quantize(quantum)
		if not allow_partial and total_obligation_cash > zero:
			for item in self.payment_items or []:
				if cint(item.is_partial_payment):
					frappe.throw(
						_(
							"Partial cash payments are disabled in Collections Settings. "
							"Obligation {0} requires full settlement ({1}) when paying with cash."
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
							"Partial cash payments are disabled in Collections Settings. "
							"Monthly Bill {0} requires full settlement ({1}) when paying with cash."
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
							"Partial cash payments are disabled in Collections Settings. "
							"Billing Adjustment {0} requires full settlement ({1}) when paying with cash."
						).format(reg, expected_sum)
					)

		credit_left = credit
		for item in self.payment_items or []:
			item.advance_portion = 0.0
			amount = to_decimal(item.amount, quantum)
			item_credit = min(amount, credit_left)
			item.available_credit_portion = float(item_credit)
			item.cash_portion = float(amount - item_credit)
			credit_left -= item_credit

		surcharge_credit = min(projected_surcharges_total, credit_left)
		self.surcharge_credit_applied = float(surcharge_credit)
		self.refinancing_credit_applied = float(credit_left - surcharge_credit)
		self.available_credit_applied = float(credit)
		self.remaining_available_credit = float(avail_credit - credit)

		self.projected_late_surcharges_total = float(projected_surcharges_total)
		self.advance_applied_total = 0.0
		self.selected_obligations_total = float(items_total)

		total_required_cash = (total_settled - credit + adv_deposit).quantize(quantum)
		self.total_settled = float(total_settled)
		self.total_to_pay = float(total_settled + adv_deposit)
		self.net_cash_retained = float(total_required_cash)
		cash_confirmation_required = (
			cint(cfg.get("enable_change_calculation")) and self.mode_of_payment == "Cash" and total_required_cash > zero
		)
		self._validate_cash_confirmation(total_required_cash, quantum, bool(cash_confirmation_required))

		self.unallocated_amount = self.new_advance_total = float(adv_deposit)
		self.remaining_advance_balance = float(avail_adv + adv_deposit)
		self._validate_settlement_snapshot(pending_by_id, late_quotes, charge_mode, quantum)

		# Compute informational snapshot total_pending (bounded applications on current_debt)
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
					bill_groups.get(row.monthly_bill_group, []), key=lambda entry: entry.payment_concept != "Monthly Fee",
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
					frappe.throw(_("The selected monthly bill balance changed. Review the amount before confirming."))
			else:
				components = sorted(
					reg_groups.get(row.regularization_group, []), key=_regularization_order_key,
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
					frappe.throw(_("The selected regularization balance changed. Review the amount before confirming."))
		for index, row in enumerate(self.payment_items, 1):
			row.idx = index

	def _available_credit_to_apply(self, total: Decimal, available: Decimal, quantum: Decimal) -> Decimal:
		maximum = min(total, available)
		if self.available_credit_application == "Automatic":
			self.requested_available_credit = 0
			return maximum
		try:
			requested = to_decimal(self.requested_available_credit, quantum)
		except InvalidOperation:
			requested = Decimal("NaN")
		if not requested.is_finite() or requested < 0 or requested > maximum:
			frappe.throw(_("Available credit to apply must be between zero and {0}.").format(maximum))
		return requested

	def _validate_settlement_snapshot(
		self, pending_by_id: dict, late_quotes: list, charge_mode: str, quantum: Decimal
	) -> None:
		selected_bills = {item.monthly_bill_group for item in self.payment_items or [] if item.monthly_bill_group}
		selected_regs = {item.regularization_group for item in self.payment_items or [] if item.regularization_group}
		selected_debts = {_obligation_key(item) for item in self.payment_items or []}
		touched_debts = sorted(
			(_obligation_key(entry), str(to_decimal(entry.adjustment_credit_amount, quantum)),
			 str(to_decimal(entry.waived_amount, quantum)))
			for entry in pending_by_id.values()
			if _obligation_key(entry) in selected_debts
			or entry.monthly_bill_group in selected_bills
			or entry.regularization_group in selected_regs
		)
		items = [
			(_obligation_key(item), str(to_decimal(item.amount, quantum)))
			for item in self.payment_items or []
		]
		snapshot = json.dumps([
			self.service_contract, str(get_datetime(self.payment_date)), charge_mode, items, touched_debts, late_quotes,
			self.debt_refinancing, self.refinancing_operation_type, self.refinancing_operation_amount,
			self.capital_recalculation_mode, [row.installment_number for row in self.early_installments or []],
			[(row.period, row.estimated_amount) for row in self.advance_estimated_periods or []],
			self.available_credit_application, self.available_credit_applied, self.net_cash_retained,
		])
		self.settlement_snapshot = hashlib.sha256(snapshot.encode()).hexdigest()
		previous = self.get_doc_before_save()
		if cint(self.docstatus) == 1 and previous and previous.settlement_snapshot != self.settlement_snapshot:
			frappe.throw(_("The receipt changed. Save and review the draft before submitting it again."))

	def _validate_cash_confirmation(self, required: Decimal, quantum: Decimal, enabled: bool) -> None:
		# The Desk submits the confirmation with the native Submit request.
		# It is transient, including when a draft is saved or an amendment is created.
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
			if self.mode_of_payment == "Cash":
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
		if not periods or deposit < quantum:
			frappe.throw(_("Select future monthly periods to record an advance deposit."))
		if self.advance_authorized_destination not in (None, "", "Monthly Fee Only") or self.advance_eligible_concepts:
			frappe.throw(_("Estimated monthly advances must be authorized for monthly fees only."))

		quotes = _monthly_advance_projection(self.service_contract, evaluation_date=pay_dt)["periods"]
		expected = [(row["billing_period"], to_decimal(row["amount"], quantum)) for row in quotes[:len(periods)]]
		selected = [(row.period, to_decimal(row.estimated_amount, quantum)) for row in periods]
		if selected != expected or sum(amount for _, amount in expected) != deposit:
			frappe.throw(_("Monthly advance estimates changed or are out of sequence. Select the months again."))

	def _validate_refinancing_operation(self, quantum: Decimal, pay_dt: date) -> Decimal:
		zero = Decimal("0").quantize(quantum)
		op = self.refinancing_operation_type
		status = "Pending Down Payment" if op == "Down Payment Formalization" else "Active"
		submitting = cint(self.docstatus) == 1
		agreement = _find_receipt_refinancing(self.service_contract, status, ["name"], for_update=submitting)
		if not agreement or (self.debt_refinancing and self.debt_refinancing != agreement.name):
			frappe.throw(_("No matching {0} refinancing agreement is available for this operation.").format(_(status)))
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

		# Priority guard: emitted pending Refinancing Installments must be settled before early operations
		pending_emitted = frappe.get_all(
			"Debt Ledger Entry",
			filters={
				"reference_doctype": "Debt Refinancing",
				"reference_name": ref_doc.name,
				"entry_type": "Refinancing Installment",
				"outstanding_amount": [">", 0],
				"docstatus": ["!=", 2],
			},
			fields=["name", "outstanding_amount"],
		)
		selected = {item.debt_ledger_entry: to_decimal(item.amount, quantum) for item in self.payment_items or []}
		unpaid = next(
			(row for row in pending_emitted if selected.get(row.name, zero) < to_decimal(row.outstanding_amount, quantum)),
			None,
		)
		if unpaid:
			frappe.throw(
				_(
					"Settle pending emitted Refinancing Installment ({0}) before executing '{1}' on {2}."
				).format(unpaid.name, _(op), ref_doc.name)
			)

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
			unissued_p = to_decimal(ref_doc.unissued_principal, quantum)
			unissued_nc = to_decimal(ref_doc.unissued_non_capitalized_interest, quantum)
			accrued_i = compute_proportional_accrued_interest(ref_doc, pay_dt, quantum)
			total_settle = (unissued_p + unissued_nc + accrued_i).quantize(quantum)
			if total_settle < quantum:
				frappe.throw(_("Debt Refinancing {0} has no remaining unissued balance to settle.").format(ref_doc.name))
			quoted_amount = to_decimal(self.refinancing_operation_amount, quantum)
			if submitting and quoted_amount >= quantum and quoted_amount != total_settle:
				frappe.throw(_("Refinancing settlement amount changed. Recalculate the settlement before confirming."))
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
					allocations.get(key, Decimal("0").quantize(quantum))
					+ to_decimal(row.amount, quantum)
				).quantize(quantum)

		for item in reconn_items:
			cycle_name, uncovered = get_uncovered_reconnection_obligations(item.debt_ledger_entry, allocations, quantum)
			if uncovered:
				details = ", ".join(
					f"{d.billing_period or d.entry_type} ({frappe.utils.fmt_money(d.outstanding_amount)})"
					for d in uncovered[:5]
				)
				frappe.throw(
					_(
						"Cannot pay the Reconnection Fee while captured obligations of {0} remain unpaid: {1}."
					).format(cycle_name, frappe.bold(details))
				)

	def resolve_item_debt(self, item) -> None:
		if not item.debt_ledger_entry and item.billing_period and item.payment_concept == "Monthly Fee":
			item.debt_ledger_entry = frappe.db.get_value(
				"Debt Ledger Entry",
				{
					"service_contract": self.service_contract,
					"billing_period": item.billing_period,
					"entry_type": "Monthly Fee",
					"docstatus": ["!=", 2],
					"outstanding_amount": [">", 0],
				},
				"name",
			)

	def status_update(self) -> None:
		if self.docstatus == 0:
			self.status = "Draft"
		elif self.docstatus == 1:
			self.status = "Paid"
		elif self.docstatus == 2:
			self.status = "Cancelled"

	def on_submit(self) -> None:
		quantum, _prec = get_currency_quantum()
		zero = Decimal("0").quantize(quantum)
		pay_dt = getdate(self.payment_date or local_today())

		charges = [
			charge
			for debt in self.flags.late_charge_debts or []
			for charge in materialize_monthly_bill_late_surcharges(debt, pay_dt, "Payment Receipt", self.name)
			if charge.get("debt_ledger_entry")
		]
		materialized_surcharge_total = sum((to_decimal(charge["amount"], quantum) for charge in charges), zero)
		if materialized_surcharge_total != to_decimal(self.projected_late_surcharges_total, quantum):
			frappe.throw(_("Late payment charges changed. Reload the receipt and review the amount before confirming."))

		for item in self.payment_items or []:
			self._consume_available_credit(item.available_credit_portion, item.debt_ledger_entry, item.name)
			apply_dle_settlement(
				item.debt_ledger_entry,
				paid_delta=to_decimal(item.amount, quantum),
				trigger={"doctype": "Payment Receipt", "name": self.name},
			)
			item.db_set("balance", 0.0)

		credit_left = to_decimal(self.surcharge_credit_applied, quantum)
		for charge in charges:
			amount = to_decimal(charge["amount"], quantum)
			credit = min(amount, credit_left)
			self._consume_available_credit(credit, charge["debt_ledger_entry"])
			credit_left -= credit
			apply_dle_settlement(
				charge["debt_ledger_entry"], paid_delta=amount,
				trigger={"doctype": "Payment Receipt", "name": self.name},
			)

		# 2. Execute Refinancing Operation (if selected)
		ref_op = self.refinancing_operation_type or "None"
		self._consume_available_credit(self.refinancing_credit_applied, origin_item=self.debt_refinancing)
		actual_refinancing_amount = zero
		if ref_op == "Down Payment Formalization":
			result = formalize_refinancing_from_receipt(
				self.debt_refinancing,
				self.name,
				to_decimal(self.refinancing_operation_amount, quantum),
				pay_dt,
			)
			actual_refinancing_amount = result["down_payment_paid"]
		elif ref_op == "Early Installment Payment":
			nums = [cint(r.installment_number) for r in (self.early_installments or [])]
			result = execute_early_installments_from_receipt(self.debt_refinancing, nums, self.name, pay_dt)
			actual_refinancing_amount = result["total_charged"]
		elif ref_op == "Capital Payment":
			result = execute_capital_payment_from_receipt(
				self.debt_refinancing,
				to_decimal(self.refinancing_operation_amount, quantum),
				self.capital_recalculation_mode or "Reduce Term",
				self.name,
				pay_dt,
			)
			actual_refinancing_amount = result["capital_paid"]
		elif ref_op == "Early Full Settlement":
			result = execute_early_settlement_from_receipt(self.debt_refinancing, self.name, pay_dt)
			actual_refinancing_amount = result["settlement_total"]
		if to_decimal(actual_refinancing_amount, quantum) != to_decimal(self.refinancing_operation_amount, quantum):
			frappe.throw(_("Refinancing amount changed. Reload the receipt and review the amount before confirming."))

		# 3. Record explicitly selected advance deposits
		adv_deposit = to_decimal(self.advance_deposit_amount or 0, quantum)
		estimated_periods = [r.period for r in (self.advance_estimated_periods or []) if r.period]

		if adv_deposit >= quantum:
			record_advance_credit(
				self.service_contract,
				adv_deposit,
				movement_type="Receipt Deposit",
				reference_doctype="Payment Receipt",
				reference_name=self.name,
				estimated_periods=estimated_periods,
				origin_payment_receipt=self.name,
				posting_datetime=self.payment_date,
				reason=self.remarks or _("Advance deposit on Payment Receipt {0}").format(self.name),
			)

		self.db_set("status", "Paid")
		queue_domain_event(
			"payment_confirmed",
			{
				"service_contract": self.service_contract,
				"payment_receipt": self.name,
				"total_to_pay": float(self.total_to_pay),
				"net_cash_retained": float(self.net_cash_retained),
				"advance_applied_total": float(self.advance_applied_total),
				"available_credit_applied": float(self.available_credit_applied),
				"refinancing_operation_type": ref_op,
			},
			source_doctype="Payment Receipt",
			source_name=self.name,
			verify_state={"docstatus": 1, "status": "Paid"},
		)

	def _consume_available_credit(self, amount, debt: str | None = None, origin_item: str | None = None) -> None:
		if amount:
			consume_advance_fifo(
				self.service_contract, amount, "Credit Application", "Payment Receipt", self.name,
				debt_ledger_entry=debt, origin_item=origin_item, posting_datetime=self.payment_date,
			)

	def before_cancel(self) -> None:
		quantum, _prec = get_currency_quantum()
		_assert_cash_session_not_closed(self.cash_session)

		if not (self.cancellation_reason or "").strip():
			frappe.throw(_("Cancellation Reason is required to cancel a Payment Receipt."))

		sc_status = frappe.db.get_value("Service Contract", self.service_contract, "status", for_update=True)
		if sc_status == "Closed":
			frappe.throw(_("Cannot cancel Payment Receipt {0} because Service Contract {1} is Closed.").format(
				self.name, self.service_contract
			))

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

		# Block if any advance credit originated by this receipt was consumed/transferred/refunded/renounced
		consumed_credit = frappe.db.sql(
			"""
			SELECT name, amount, remaining_amount
			FROM `tabAdvance Ledger Entry`
			WHERE reference_doctype = 'Payment Receipt'
			  AND reference_name = %s
			  AND entry_kind = 'Credit'
			  AND movement_type != 'Reversal'
			  AND is_reversed = 0
			  AND remaining_amount < amount
			LIMIT 1
			FOR UPDATE
			""",
			(self.name,),
			as_dict=True,
		)
		if consumed_credit:
			frappe.throw(
				_(
					"Cannot cancel Payment Receipt {0} because advance credit {1} has already been consumed or transferred."
				).format(self.name, consumed_credit[0].name)
			)

		from qota.billing.doctype.billing_regularization.billing_regularization import validate_receipt_reversal

		debt_names = [item.debt_ledger_entry for item in self.payment_items or [] if item.debt_ledger_entry]
		debt_names.extend(
			frappe.db.sql(
				"""
				SELECT d.name
				FROM `tabDebt Ledger Entry` d
				INNER JOIN `tabService Charge` c ON d.reference_doctype = 'Service Charge' AND d.reference_name = c.name
				WHERE c.trigger_doctype = 'Payment Receipt' AND c.trigger_name = %s AND c.docstatus = 1
				AND c.is_automatic_late_surcharge = 1 AND d.docstatus != 2
				""",
				(self.name,), pluck=True,
			)
		)
		validate_receipt_reversal(debt_names)

		# Block if any settled obligation was later refinanced/reserved or enabled an executed/scheduled reconnection
		for item in self.payment_items or []:
			if not item.debt_ledger_entry:
				continue
			dle = frappe.db.get_value(
				"Debt Ledger Entry",
				item.debt_ledger_entry,
				["name", "refinanced_amount", "is_reserved", "reserved_by_refinancing", "reference_doctype", "reference_name"],
				as_dict=True,
				for_update=True,
			)
			if not dle:
				continue
			if to_decimal(dle.refinanced_amount, quantum) >= quantum or cint(dle.is_reserved):
				frappe.throw(
					_(
						"Cannot cancel Payment Receipt {0} because settled obligation {1} is refinanced or reserved."
					).format(self.name, dle.name)
				)
			if dle.reference_doctype == "Service Status Cycle":
				ssc_status = frappe.db.get_value("Service Status Cycle", dle.reference_name, "status", for_update=True)
				if ssc_status in ("Reconnection Scheduled", "Completed"):
					frappe.throw(
						_(
							"Cannot cancel Payment Receipt {0} because Service Status Cycle {1} is already '{2}'."
						).format(self.name, dle.reference_name, _(ssc_status))
					)
			captured_reconn = frappe.db.sql(
				"""
				SELECT ssc.name, ssc.status
				FROM `tabService Status Cycle` ssc
				INNER JOIN `tabService Status Cycle Obligation` ob ON ob.parent = ssc.name
				INNER JOIN `tabDebt Ledger Entry` captured ON captured.name = ob.debt_ledger_entry
				WHERE (
					ob.debt_ledger_entry = %s
					OR (%s IS NOT NULL AND (
						(captured.entry_type = 'Monthly Fee' AND captured.reference_doctype = 'Monthly Bill' AND captured.reference_name = %s)
						OR (captured.entry_type = 'Regularization Adjustment' AND COALESCE(captured.is_independent_charge, 0) = 0 AND captured.monthly_bill = %s)
					))
				)
				  AND ssc.docstatus = 1
				  AND ssc.status IN ('Reconnection Scheduled', 'Completed')
				LIMIT 1
				FOR UPDATE
				""",
				(dle.name, item.monthly_bill_group or None, item.monthly_bill_group, item.monthly_bill_group),
				as_dict=True,
			)
			if captured_reconn:
				frappe.throw(
					_(
						"Cannot cancel Payment Receipt {0} because obligation {1} enabled reconnection on {2} ({3})."
					).format(self.name, dle.name, captured_reconn[0].name, _(captured_reconn[0].status))
				)

	def on_cancel(self) -> None:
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

		# 2. Reverse settlements on payment_items
		for item in self.payment_items or []:
			if not item.debt_ledger_entry:
				continue
			cash_dec = to_decimal(item.cash_portion, quantum)
			adv_dec = to_decimal(item.advance_portion, quantum)
			credit_dec = to_decimal(item.available_credit_portion, quantum)
			# Legacy compatibility if cash_portion/advance_portion were not populated on historical receipts
			if not any((cash_dec, adv_dec, credit_dec)):
				cash_dec = to_decimal(item.amount, quantum) - to_decimal(item.balance, quantum)
			if any((cash_dec, adv_dec, credit_dec)):
				apply_dle_settlement(
					item.debt_ledger_entry,
					paid_delta=-(cash_dec + credit_dec),
					advance_delta=-adv_dec,
				)

		# 3. Reverse materialized late surcharges triggered by this receipt
		triggered_scs = frappe.get_all(
			"Service Charge",
			filters={
				"docstatus": 1,
				"is_automatic_late_surcharge": 1,
				"trigger_doctype": "Payment Receipt",
				"trigger_name": self.name,
			},
			pluck="name",
		)
		for sc_name in triggered_scs:
			s_dle = frappe.db.get_value(
				"Debt Ledger Entry",
				{"reference_doctype": "Service Charge", "reference_name": sc_name, "docstatus": ["!=", 2]},
				["name", "paid_amount"],
				as_dict=True,
			)
			if s_dle and to_decimal(s_dle.paid_amount, quantum) > 0:
				apply_dle_settlement(s_dle.name, paid_delta=-to_decimal(s_dle.paid_amount, quantum))
		reverse_triggered_late_surcharges("Payment Receipt", self.name)

		# 4. Reverse all Advance Ledger Entry movements for this receipt
		reverse_advance_movements_for_reference(
			"Payment Receipt",
			self.name,
			actor_user=frappe.session.user,
			reason=self.cancellation_reason,
		)

		now_ts = local_now()
		self.db_set("status", "Cancelled")
		self.db_set("cancelled_by", frappe.session.user)
		self.db_set("cancelled_at", now_ts)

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


def _monthly_advance_projection(contract_name, *, qty=12, ignore_existing=False, evaluation_date=None):
	"""Use the established cycles and project additional periods within open billing years."""
	contract = frappe.get_doc("Service Contract", contract_name)
	as_of = getdate(evaluation_date or local_today())
	dated_years = frappe.get_all(
		"Billing Year", filters={"is_closed": 0}, fields=["name", "year_name", "start_date", "end_date"],
		order_by="year_name asc",
	)
	if not dated_years:
		return {"periods": [], "status": "no_periods"}

	cycles = {
		(row.fiscal_year, row.fiscal_month): row
		for row in frappe.get_all(
			"Billing Cycle",
			filters={"fiscal_year": ["in", [year.name for year in dated_years]], "docstatus": ["!=", 2]},
			fields=["name", "start_date", "end_date", "fiscal_year", "fiscal_month"],
			order_by="start_date asc, name asc",
		)
	}
	if not ignore_existing and (cint(contract.docstatus) != 1 or contract.status in ("Closed", "Cancelled")):
		return {"periods": [], "status": "no_periods"}

	start_day = cint(frappe.db.get_single_value("Billing Settings", "cycle_start_day")) or 1
	contract_start = getdate(contract.start_date)
	contract_end = getdate(contract.end_date) if contract.end_date else None
	candidates = []
	for year in dated_years:
		year_number = int(year.year_name)
		for number in range(1, 13):
			month = month_name[number]
			period = f"{number:02d}-{year_number:04d}"
			cycle = cycles.get((year.name, month))
			start = getdate(cycle.start_date) if cycle else date(year_number, number, start_day)
			end = getdate(cycle.end_date) if cycle else add_days(add_months(start, 1), -1)
			if not ignore_existing and (
				start <= as_of or end < contract_start or (contract_end and start > contract_end)
				or (year.start_date and start < getdate(year.start_date))
				or (year.end_date and start > getdate(year.end_date))
			):
				continue
			candidates.append((start, end, month, period, year.name, cycle.name if cycle else None))

	if candidates and not ignore_existing:
		pending = get_pending_billing_periods(contract_name, candidates)
		candidates = [period for period in candidates if period[3] in pending]
	if not candidates:
		return {"periods": [], "status": "no_periods"}
	if not ignore_existing and not frappe.db.exists("Contract Service", {"service_contract": contract_name}):
		return {"periods": [], "status": "no_services"}

	quantum, precision = get_currency_quantum()
	advances = []
	incomplete = False
	for start, end, month, period, year_name, cycle_name in sorted(candidates):
		if len(advances) >= min(max(cint(qty), 0), 36):
			break
		breakdown = project_monthly_billing_breakdown(
			contract_name, month, year_name, start, end, billing_cycle=cycle_name
		)
		issue = breakdown.get("projection_issue")
		if not ignore_existing and issue and issue != "NO_BILLABLE_DAYS":
			incomplete = True
			break
		amount = to_decimal(breakdown.get("total_to_bill"), quantum)
		if not ignore_existing and amount < quantum:
			continue
		number, year_number = (int(part) for part in period.split("-"))
		advances.append({
			"billing_period": period,
			"month_num": number,
			"month_label": f"{_(month)} {year_number}",
			"year": year_number,
			"due_date": as_of,
			"amount": float(amount),
			"discount_amount": flt(breakdown.get("discount_amount")),
			"description": _("Estimated Future Period: {0}").format(f"{_(month)} {year_number}"),
			"billing_details": list(breakdown.get("detailed_items") or []),
			"currency_precision": precision,
			"is_rate_adjustment": False,
		})
	status = "incomplete" if incomplete else "available" if advances else "no_periods"
	return {"periods": advances, "status": status}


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


def _read_pending_balances(contract: str, evaluation_date=None, *, lock: bool = False, project_late: bool = True) -> dict:
	eval_dt = getdate(evaluation_date or local_today())
	now_ts = local_now()
	quantum, _prec = get_currency_quantum()

	index_hint = "FORCE INDEX (debt_contract_chronology)" if lock else ""
	lock_clause = "FOR UPDATE" if lock else ""
	debts = frappe.db.sql(
		f"""
		SELECT name AS debt_id, entry_type AS payment_concept, entry_type, outstanding_amount,
			due_date, creation, description, billing_period, reference_doctype, reference_name, monthly_bill,
			is_independent_charge, adjustment_credit_amount, waived_amount
		FROM `tabDebt Ledger Entry` {index_hint}
		WHERE service_contract = %s AND outstanding_amount > 0 AND docstatus != 2
		  AND (COALESCE(is_reserved, 0) = 0 OR reserved_until < %s)
		ORDER BY due_date ASC, creation ASC, name ASC
		{lock_clause}
		""",
		(contract, now_ts), as_dict=True,
	)

	debts.sort(
		key=lambda debt: (
			getdate(debt.due_date) if debt.due_date else date.max,
			period_sort_key(debt.billing_period) if debt.entry_type == "Regularization Adjustment" else (0, 0),
			str(debt.creation or ""),
			debt.debt_id,
		)
	)
	surcharges_by_dle: dict[str, float] = {}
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
		source = debt.debt_id if debt.payment_concept == "Monthly Fee" else _late_charge_debt(bill)
		if not source or source in surcharges_by_dle:
			continue
		projections = project_monthly_bill_late_surcharges(source, eval_dt)
		amount = sum((to_decimal(part["amount"], quantum) for part in projections), Decimal(0))
		debt.projected_late_surcharge = float(amount)
		surcharges_by_dle[source] = float(amount)
	surcharges_by_dle = {name: amount for name, amount in surcharges_by_dle.items() if amount}

	pending_ref = _find_receipt_refinancing(
		contract,
		"Pending Down Payment",
		["name", "down_payment", "down_payment_expires_at"],
	)
	active_ref = _find_receipt_refinancing(
		contract,
		"Active",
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
	data["future_installments"] = []
	data["settlement_quote"] = None
	active = data["active_refinancing"]
	if not active:
		return data
	agreement = frappe.get_doc("Debt Refinancing", active.name)
	active["reserved_by_restructuring"] = agreement.reserved_by_restructuring
	if agreement.reserved_by_restructuring:
		return data
	pay_dt = getdate(evaluation_date or local_today())
	pending = sorted(
		(row for row in agreement.amortization_schedule or [] if row.status == "Pending Generation"),
		key=lambda row: cint(row.installment_number),
	)
	if not pending:
		return data
	quote = quote_early_installments(agreement, [row.installment_number for row in pending], pay_dt, quantum)
	for item in quote:
		row = item["row"]
		data["future_installments"].append({
			"installment_number": row.installment_number,
			"scheduled_date": row.scheduled_generation_date,
			"due_date": row.due_date,
			"principal": float(item["principal"]),
			"interest": float(item["ordinary_interest"] + item["non_capitalized"]),
			"amount": float(item["amount"]),
		})
	emitted = frappe.get_all(
		"Debt Ledger Entry",
		filters={
			"reference_doctype": "Debt Refinancing", "reference_name": active.name,
			"entry_type": "Refinancing Installment", "docstatus": ["!=", 2], "outstanding_amount": [">", 0],
		},
		pluck="name",
	)
	data["refinancing_installment_debts"] = [row for row in data["debts"] if row.debt_id in emitted]
	ordinary_interest = compute_proportional_accrued_interest(agreement, pay_dt, quantum)
	principal = to_decimal(agreement.unissued_principal, quantum)
	non_capitalized = to_decimal(agreement.unissued_non_capitalized_interest, quantum)
	data["settlement_quote"] = {
		"unissued_principal": float(principal),
		"accrued_interest": float(ordinary_interest),
		"non_capitalized_interest": float(non_capitalized),
		"excluded_future_interest": float(max(
			sum(to_decimal(row.interest_amount, quantum) for row in pending) - ordinary_interest, Decimal("0")
		)),
		"unissued_total": float(principal + ordinary_interest + non_capitalized),
	}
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
	agreement = _find_receipt_refinancing(contract, "Active", ["name"])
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
		values.get("mode_of_payment") != "Cash" or not cint(get_collections_settings().get("enable_change_calculation"))
	):
		return {}
	doc = frappe.new_doc("Payment Receipt")
	draft_fields = (
		"service_contract", "payment_date", "mode_of_payment", "payment_items", "advance_deposit_amount",
		"advance_authorized_destination", "advance_eligible_concepts", "advance_estimated_periods",
		"refinancing_operation_type", "debt_refinancing", "refinancing_operation_amount",
		"capital_recalculation_mode", "early_installments", "advance_to_apply_amount", "use_available_advance",
		"requested_available_credit",
	)
	for field in draft_fields:
		if field in values:
			doc.set(field, values[field])
	doc._validate_contract()
	requires_confirmation = doc._validate_and_compute_all(preview=True)
	if cint(for_submission):
		quantum, precision = get_currency_quantum()
		return {
			"required": format(to_decimal(doc.net_cash_retained, quantum), "f"),
			"precision": precision,
		} if requires_confirmation else {}
	keys = (
		"total_to_pay", "current_debt", "total_pending", "net_cash_retained", "advance_applied_total",
		"projected_late_surcharges_total",
		"new_advance_total", "remaining_advance_balance", "refinancing_operation_amount",
		"selected_obligations_total", "available_credit_balance", "available_credit_applied",
		"remaining_available_credit", "total_settled", "requested_available_credit", "unclassified_balance",
	)
	return {
		**{key: doc.get(key) for key in keys},
		"late_surcharge_lines": doc.flags.late_surcharge_lines or [],
		"quoted_installments": [
			{"installment_number": row.installment_number, "scheduled_generation_date": row.scheduled_generation_date,
			 "early_payable_amount": row.early_payable_amount}
			for row in doc.early_installments or []
		],
	}


@frappe.whitelist(methods=["POST"])
def cancel_payment_receipt_with_reason(receipt_name: str, cancellation_reason: str) -> dict:
	"""Controlled Desk cancellation helper recording mandatory cancellation_reason before cancel."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	doc = frappe.get_doc("Payment Receipt", receipt_name)
	doc.check_permission("cancel")
	clean_reason = (cancellation_reason or "").strip()
	if not clean_reason:
		frappe.throw(_("Cancellation Reason is required."))
	frappe.db.get_value("Service Contract", doc.service_contract, "name", for_update=True)
	doc = frappe.get_doc("Payment Receipt", receipt_name, for_update=True)
	doc.check_permission("cancel")
	doc.cancellation_reason = clean_reason
	doc.cancel()
	return {"name": doc.name, "status": doc.status}

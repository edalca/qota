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
from uuid import UUID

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
from qota.collections.doctype.collections_settings.collections_settings import (
	get_collections_settings,
	is_payment_verification_required,
)
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	apply_dle_settlement,
	assert_no_pending_contract_payment_verification,
	get_operative_monthly_bill,
	get_uncovered_reconnection_obligations,
	period_sort_key,
	release_dles_verification_reservation,
	reserve_dles_for_verification,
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
from qota.collections.naming import next_collections_document_name
from qota.common.dates import local_now, local_today
from qota.common.events import queue_domain_event
from qota.common.files import validate_private_supporting_attachment
from qota.common.money import get_currency_quantum, to_decimal
from qota.treasury.doctype.cash_session.cash_session import get_and_lock_active_cash_session
from qota.treasury.doctype.collection_point.collection_point import lock_collection_points
from qota.treasury.doctype.treasury_account.treasury_account import get_authorized_treasury_account
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import (
	get_container_balances,
	record_treasury_movement,
)
from qota.treasury.doctype.treasury_settings.treasury_settings import assert_treasury_enabled, is_treasury_enabled


SINGLE_PAYMENT_METHODS = (
	"Cash",
	"Bank Transfer",
	"Bank Deposit",
	"Card",
	"Check",
)
NON_CASH_PAYMENT_METHODS = (
	"Bank Transfer",
	"Bank Deposit",
	"Card",
	"Check",
)
ALLOWED_MODES_OF_PAYMENT = (*SINGLE_PAYMENT_METHODS, "Combined")
ALLOWED_LINE_PAYMENT_METHODS = (*SINGLE_PAYMENT_METHODS, "Custodial Reapplication")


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


def get_receipt_tender_breakdown(receipt, quantum: Decimal) -> tuple[Decimal, Decimal, Decimal]:
	"""Read net cash, non-cash tender and custody, including historical single-method receipts."""
	cash = to_decimal(receipt.get("cash_portion_total"), quantum)
	non_cash = to_decimal(receipt.get("non_cash_portion_total"), quantum)
	custody = to_decimal(receipt.get("custodial_portion_total"), quantum)
	mode = receipt.get("mode_of_payment")
	tender = to_decimal(receipt.get("net_cash_retained"), quantum)
	if receipt.get("surplus_retained_amount") and mode in (None, "", "Cash"):
		# Older receipts included retained surplus in the recorded net cash.
		cash = tender or cash
	if any((cash, non_cash, custody)):
		return cash, non_cash, custody

	if not receipt.get("settlement_snapshot") and not any((
		tender, to_decimal(receipt.get("advance_applied_total"), quantum),
		to_decimal(receipt.get("available_credit_applied"), quantum),
	)):
		tender = to_decimal(receipt.get("total_to_pay"), quantum)
	if mode in (*NON_CASH_PAYMENT_METHODS, "Credit Card"):
		non_cash = tender
	elif not mode or mode == "Cash":
		cash = tender
	return cash, non_cash, custody


def _pending_custodial_allocations(source, quantum: Decimal, *, lock: bool = False) -> Decimal:
	"""Read the commitment from the source row, already locked on financial paths."""
	held = to_decimal(source.custodial_pending_amount, quantum)
	if held >= 0:
		return held

	# Compatibility for custody sources created before the source carried its commitment.
	total = frappe.db.sql(
		f"""
		SELECT COALESCE(SUM(prp.amount), 0)
		FROM `tabPayment Receipt Payment` prp
		INNER JOIN `tabPayment Receipt` pr ON pr.name = prp.parent
		WHERE prp.parenttype = 'Payment Receipt'
		  AND prp.parentfield = 'payment_methods'
		  AND prp.payment_method = 'Custodial Reapplication'
		  AND prp.custodial_source_receipt = %s
		  AND pr.docstatus = 1
		  AND pr.status = 'Pending Verification'
		{"LOCK IN SHARE MODE" if lock else ""}
		""",
		(source.name,),
	)[0][0]
	return to_decimal(total, quantum)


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


def on_doctype_update() -> None:
	frappe.db.add_index(
		"Payment Receipt",
		["service_contract", "docstatus", "status"],
		"pr_contract_status_idx",
	)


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

	def autoname(self) -> None:
		self.name = next_collections_document_name(self)

	def load_doc_before_save(self, *, raise_exception: bool = False):
		# Contract closure locks this receipt after the contract. Take the
		# contract lock before Frappe loads and locks an existing receipt.
		if self.service_contract:
			frappe.db.get_value("Service Contract", self.service_contract, "name", for_update=True)
		if cint(self.docstatus) in (1, 2):
			self.flags.treasury_active = is_treasury_enabled(for_financial_operation=True)
		return super().load_doc_before_save(raise_exception=raise_exception)

	def validate(self) -> None:
		# Drafts and receipts being submitted have no custodial refunds.
		self.custodial_refund_entries = None
		submitting = cint(self.docstatus) == 1
		self._validate_contract(for_update=True)
		if not submitting:
			self.flags.treasury_active = is_treasury_enabled(for_financial_operation=True)
			if self.flags.treasury_active:
				get_and_lock_active_cash_session(require_current_day=True, current=True)
			# These fields identify the session that actually receives the payment.
			self.cash_session = None
			self.collection_point = None
		if submitting and getdate(self.payment_date) > local_today():
			frappe.throw(_("Payment Date cannot be in the future."))
		assert_no_pending_contract_payment_verification(
			self.service_contract,
			exclude_receipt=None if self.is_new() else self.name,
			operation_label=_("Payment Receipt"),
			for_update=True,
		)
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

		cash_portion, non_cash_portion, custodial_portion = self._validate_and_normalize_payment_methods(
			total_required_cash,
			quantum,
			preview=preview,
			submitting=submitting,
		)
		cash_confirmation_required = bool(
			cint(cfg.get("enable_change_calculation")) and cash_portion > zero
		)
		self._validate_cash_confirmation(cash_portion, quantum, cash_confirmation_required)
		self.net_cash_retained = float(cash_portion)
		if submitting:
			self.net_cash_retained = float(
				to_decimal(self.cash_received_amount, quantum) - to_decimal(self.change_returned_amount, quantum)
			)

		if submitting and self.flags.treasury_active:
			points, accounts = self.get_custodial_containers(lock=True)
			session_doc = get_and_lock_active_cash_session(
				require_current_day=True, additional_points=points, treasury_accounts=accounts, current=True
			)
			self.cash_session = session_doc.name
			self.collection_point = session_doc.collection_point
			change_dec = to_decimal(self.change_returned_amount, quantum)
			if change_dec > zero:
				cp_balances = get_container_balances(
					"Collection Point", session_doc.collection_point, session_doc.enablement_cycle, for_update=True
				)
				cash_available = cp_balances["available_balance"] + to_decimal(self.cash_received_amount, quantum)
				if cash_available < change_dec:
					frappe.throw(
						_(
							"Insufficient available cash in Collection Point {0} ({1}) to return change of {2}."
						).format(session_doc.collection_point, cash_available, change_dec)
					)
		elif submitting:
			self.cash_session = None
			self.collection_point = None

		self.registered_at = local_now() if submitting else None
		self.verified_at = None
		self.payment_verification = None
		self.custodial_remaining_amount = 0

		self.unallocated_amount = self.new_advance_total = float(adv_deposit)
		self.remaining_advance_balance = float(avail_adv + adv_deposit)
		self._validate_settlement_snapshot(
			pending_by_id,
			late_quotes,
			charge_mode,
			quantum,
			cash_portion=cash_portion,
			non_cash_portion=non_cash_portion,
			custodial_portion=custodial_portion,
		)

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

	def _validate_and_normalize_payment_methods(
		self,
		total_required: Decimal,
		quantum: Decimal,
		*,
		preview: bool = False,
		submitting: bool = False,
	) -> tuple[Decimal, Decimal, Decimal]:
		zero = Decimal("0").quantize(quantum)
		mode = (self.mode_of_payment or "Cash").strip()
		if mode not in ALLOWED_MODES_OF_PAYMENT:
			frappe.throw(
				_("Invalid Mode of Payment '{0}'. Choose one of: {1}.").format(
					mode, ", ".join(ALLOWED_MODES_OF_PAYMENT)
				)
			)
		self.mode_of_payment = mode

		if total_required < quantum:
			self.payment_methods = []
			self.cash_portion_total = 0.0
			self.non_cash_portion_total = 0.0
			self.custodial_portion_total = 0.0
			if mode == "Cash":
				self.reference_no = None
				self.destination_account = None
				self.check_bank = None
				self.check_date = None
				self.supporting_attachment = None
			return zero, zero, zero

		rows = list(self.payment_methods or [])
		if mode in SINGLE_PAYMENT_METHODS:
			if len(rows) > 1:
				frappe.throw(_("Select Mode of Payment 'Combined' when specifying multiple payment methods."))
			if len(rows) == 1 and rows[0].payment_method != mode:
				frappe.throw(
					_("Payment Method line '{0}' does not match Mode of Payment '{1}'.").format(
						rows[0].payment_method, mode
					)
				)
			if not rows:
				row = self.append(
					"payment_methods",
					{
						"payment_method": mode,
						"amount": float(total_required),
						"reference_no": self.reference_no,
						"destination_account": self.destination_account,
						"check_bank": self.check_bank,
						"check_date": self.check_date,
						"supporting_attachment": self.supporting_attachment,
					},
				)
				rows = [row]
			else:
				row = rows[0]
				row.amount = float(total_required)
				row.reference_no = row.reference_no or self.reference_no
				row.destination_account = row.destination_account or self.destination_account
				row.check_bank = row.check_bank or self.check_bank
				row.check_date = row.check_date or self.check_date
				row.supporting_attachment = row.supporting_attachment or self.supporting_attachment
			if mode == "Cash":
				self.reference_no = None
				self.destination_account = None
				self.check_bank = None
				self.check_date = None
				self.supporting_attachment = None
			else:
				self.reference_no = (row.reference_no or "").strip() or None
				self.destination_account = row.destination_account or None
				self.check_bank = (row.check_bank or "").strip() or None if mode == "Check" else None
				self.check_date = row.check_date if mode == "Check" else None
				self.supporting_attachment = row.supporting_attachment or None
		else:
			if not rows:
				frappe.throw(_("Add at least one payment line in Payment Methods for a Combined payment."))
			if len(rows) == 1 and rows[0].payment_method != "Custodial Reapplication":
				frappe.throw(
					_(
						"Combined payments require at least two payment lines (or a Custodial Reapplication line)."
					)
				)

		cash_total = zero
		non_cash_total = zero
		custodial_total = zero
		cash_rows = 0
		custodial_by_source: dict[str, Decimal] = {}

		for idx, row in enumerate(self.payment_methods or [], 1):
			row.idx = idx
			row.verified_reference_key = None
			pm = (row.payment_method or "").strip()
			if pm not in ALLOWED_LINE_PAYMENT_METHODS:
				frappe.throw(_("Invalid Payment Method '{0}' on row {1}.").format(pm, idx))
			row.payment_method = pm
			row_amt = to_decimal(row.amount, quantum)
			if row_amt < quantum:
				frappe.throw(_("Payment Method amount on row {0} must be greater than zero.").format(idx))
			row.amount = float(row_amt)

			if pm == "Cash":
				cash_rows += 1
				if cash_rows > 1:
					frappe.throw(_("Include at most one Cash line in Payment Methods."))
				row.reference_no = None
				row.destination_account = None
				row.check_bank = None
				row.check_date = None
				row.custodial_source_receipt = None
				row.supporting_attachment = None
				cash_total = (cash_total + row_amt).quantize(quantum)
			elif pm in NON_CASH_PAYMENT_METHODS:
				row.custodial_source_receipt = None
				clean_ref = (row.reference_no or "").strip()
				if not preview and not clean_ref:
					frappe.throw(_("Reference / Check No. is required for {0} on row {1}.").format(_(pm), idx))
				row.reference_no = clean_ref or None
				if pm == "Check":
					clean_bank = (row.check_bank or "").strip()
					if not preview and (not clean_bank or not row.check_date):
						frappe.throw(_("Issuing Bank and Check Date are required for Check payments on row {0}.").format(idx))
					row.check_bank = clean_bank or None
				else:
					row.check_bank = None
					row.check_date = None
				if row.supporting_attachment:
					row.supporting_attachment = validate_private_supporting_attachment(
						row.supporting_attachment,
						field_label=_("Supporting Attachment"),
					)
				if row.destination_account:
					acc = get_authorized_treasury_account(
						row.destination_account,
						ptype="read",
						require_enabled=not preview,
						for_update=False,
					)
					allowed_types = ("Bank", "Main Cash") if pm == "Check" else ("Bank",)
					if acc.get("account_type") not in allowed_types:
						frappe.throw(
							_("Destination Account {0} must be of type {1} for {2}.").format(
								row.destination_account,
								" / ".join(allowed_types),
								_(pm),
							)
						)
				non_cash_total = (non_cash_total + row_amt).quantize(quantum)
			elif pm == "Custodial Reapplication":
				treasury_active = is_treasury_enabled() if preview else self.flags.treasury_active
				if not treasury_active:
					frappe.throw(_("Custodial Reapplication requires Treasury to be enabled."))
				row.destination_account = None
				row.check_bank = None
				row.check_date = None
				row.supporting_attachment = None
				src_name = (row.custodial_source_receipt or "").strip()
				if not preview and not src_name:
					frappe.throw(_("Custodial Source Receipt is required on row {0}.").format(idx))
				row.custodial_source_receipt = src_name or None
				if src_name:
					custodial_by_source[src_name] = (
						custodial_by_source.get(src_name, zero) + row_amt
					).quantize(quantum)
				custodial_total = (custodial_total + row_amt).quantize(quantum)

		lines_sum = (cash_total + non_cash_total + custodial_total).quantize(quantum)
		if lines_sum != total_required:
			frappe.throw(
				_("Total of Payment Methods ({0}) must equal the net payment amount due ({1}).").format(
					lines_sum, total_required
				)
			)

		if not preview and custodial_by_source:
			self._validate_custodial_sources(custodial_by_source, quantum, lock=submitting)

		self.cash_portion_total = float(cash_total)
		self.non_cash_portion_total = float(non_cash_total)
		self.custodial_portion_total = float(custodial_total)
		return cash_total, non_cash_total, custodial_total

	def _validate_custodial_sources(
		self,
		custodial_by_source: dict[str, Decimal],
		quantum: Decimal,
		*,
		lock: bool = False,
	) -> None:
		exclude_name = None if self.is_new() else self.name
		for src_name in sorted(custodial_by_source):
			req_amt = custodial_by_source[src_name]
			if exclude_name and src_name == exclude_name:
				frappe.throw(_("A Payment Receipt cannot reference itself as a custodial source."))
			src = self._get_custodial_source(src_name, lock=lock)
			if (
				not src
				or cint(src.docstatus) != 2
				or src.status != "Cancelled"
				or src.cancellation_fund_treatment != "Retain in Custody"
			):
				frappe.throw(
					_("Payment Receipt {0} does not hold active custodial funds for reapplication.").format(src_name)
				)
			rem_dec = to_decimal(src.custodial_remaining_amount, quantum)
			held_dec = _pending_custodial_allocations(src, quantum, lock=lock)
			if lock and to_decimal(src.custodial_pending_amount, quantum) < 0:
				src.db_set("custodial_pending_amount", held_dec, update_modified=False)
			usable_dec = (rem_dec - held_dec).quantize(quantum)
			if req_amt > usable_dec:
				frappe.throw(
					_(
						"Requested custodial reapplication ({0}) exceeds available custodial balance ({1}) on {2}."
					).format(req_amt, usable_dec, src_name)
				)

	def _build_settlement_snapshot_payload(
		self,
		pending_by_id: dict,
		late_quotes: list,
		charge_mode: str,
		quantum: Decimal,
		*,
		cash_portion: Decimal,
		non_cash_portion: Decimal,
		custodial_portion: Decimal,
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
		methods_payload = [
			{
				"payment_method": row.payment_method,
				"amount": str(to_decimal(row.amount, quantum)),
				"reference_no": row.reference_no or "",
				"custodial_source_receipt": row.custodial_source_receipt or "",
			}
			for row in (self.payment_methods or [])
		]
		payload_obj = {
			"service_contract": self.service_contract,
			"effective_payment_date": str(get_datetime(self.payment_date)),
			"charge_mode": charge_mode,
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
			# Preserve the existing draft snapshot format. This key stores total tender by all methods.
			"net_cash_retained": str(cash_portion + non_cash_portion + custodial_portion),
			"cash_portion_total": str(cash_portion),
			"non_cash_portion_total": str(non_cash_portion),
			"custodial_portion_total": str(custodial_portion),
			"mode_of_payment": self.mode_of_payment,
			"payment_methods": methods_payload,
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
		non_cash_portion: Decimal,
		custodial_portion: Decimal,
	) -> None:
		snapshot_json = self._build_settlement_snapshot_payload(
			pending_by_id,
			late_quotes,
			charge_mode,
			quantum,
			cash_portion=cash_portion,
			non_cash_portion=non_cash_portion,
			custodial_portion=custodial_portion,
		)
		previous = self.get_doc_before_save()
		if cint(self.docstatus) == 1 and previous and previous.settlement_snapshot and previous.settlement_snapshot != snapshot_json:
			frappe.throw(_("The receipt changed. Save and review the draft before submitting it again."))
		self.settlement_snapshot = snapshot_json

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

	def requires_payment_verification(self) -> bool:
		quantum, _prec = get_currency_quantum()
		return bool(
			to_decimal(self.non_cash_portion_total, quantum) >= quantum
			and is_payment_verification_required(treasury_enabled=self.flags.treasury_active)
		)

	def status_update(self) -> None:
		if self.docstatus == 0:
			self.status = "Draft"
		elif self.docstatus == 1:
			self.status = "Pending Verification" if self.requires_payment_verification() else "Paid"
		elif self.docstatus == 2:
			self.status = "Cancelled"

	def on_submit(self) -> None:
		quantum, _prec = get_currency_quantum()
		cash_portion = to_decimal(self.cash_portion_total, quantum)
		custodial_portion = to_decimal(self.custodial_portion_total, quantum)
		treasury_active = self.flags.treasury_active

		if self.status == "Pending Verification":
			self.update_custodial_commitments(quantum, reserve=True)
			dle_names = [item.debt_ledger_entry for item in (self.payment_items or []) if item.debt_ledger_entry]
			if dle_names:
				reserve_dles_for_verification(dle_names, "Payment Receipt", self.name)
			if treasury_active and cash_portion >= quantum:
				record_treasury_movement(
					container_type="Collection Point",
					container_name=self.collection_point,
					movement_category="Collection",
					movement_type="Combined Payment Cash Reserve",
					amount=cash_portion,
					physical_delta=cash_portion,
					verification_reserve_delta=cash_portion,
					reference_doctype="Payment Receipt",
					reference_name=self.name,
					idempotency_key=f"PREC-CASH-RES:{self.name}",
					cash_session=self.cash_session,
					cash_received=to_decimal(self.cash_received_amount, quantum),
					change_returned=to_decimal(self.change_returned_amount, quantum),
					remarks=_("Cash portion reserved pending non-cash verification on {0}").format(self.name),
				)
			self.db_set("status", "Pending Verification")
			return

		self._execute_financial_settlement(verified_at=None)

		if treasury_active:
			if cash_portion >= quantum:
				record_treasury_movement(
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
			if custodial_portion >= quantum:
				self._consume_custodial_reapplications(quantum)

		self.db_set("status", "Paid")
		self._queue_payment_confirmed_event()

	def execute_verified_settlement(self, *, treasury_active: bool, verified_at) -> None:
		"""Finalize debt, credit, surcharge, refinancing, and custodial settlement upon Payment Verification approval."""
		quantum, _prec = get_currency_quantum()
		if cint(self.docstatus) != 1 or self.status != "Pending Verification":
			frappe.throw(_("Payment Receipt {0} is not awaiting verification.").format(self.name))

		# Release verification reservations on selected Debt Ledger Entries immediately before settling them.
		release_dles_verification_reservation("Payment Receipt", self.name)
		if self.payment_verification:
			release_dles_verification_reservation("Payment Verification", self.payment_verification)

		# Revalidate snapshot invariants against locked obligations and available credit.
		self._revalidate_snapshot_before_verified_settlement(quantum)
		self._execute_financial_settlement(verified_at=verified_at)

		if treasury_active and to_decimal(self.custodial_portion_total, quantum) >= quantum:
			self.update_custodial_commitments(quantum, reserve=False)
			self._consume_custodial_reapplications(quantum)

		self.db_set("status", "Paid")
		self.db_set("verified_at", get_datetime(verified_at))
		self._queue_payment_confirmed_event()

	def _revalidate_snapshot_before_verified_settlement(self, quantum: Decimal) -> None:
		if not self.settlement_snapshot:
			return
		try:
			snap = json.loads(self.settlement_snapshot)
		except (TypeError, ValueError):
			snap = None
		if not isinstance(snap, dict):
			return

		balances = get_contract_balance_breakdown(self.service_contract, lock=True)
		req_credit = to_decimal(self.available_credit_applied, quantum)
		if req_credit >= quantum and balances[AVAILABLE_CREDIT] < req_credit:
			frappe.throw(
				_(
					"Available Credit on Service Contract {0} changed ({1} < {2}) while awaiting verification."
				).format(self.service_contract, balances[AVAILABLE_CREDIT], req_credit)
			)

		expected_touched = {
			row[0]: (Decimal(row[1]).quantize(quantum), Decimal(row[2]).quantize(quantum))
			for row in (snap.get("touched_debts") or [])
		}
		for item in self.payment_items or []:
			if not item.debt_ledger_entry:
				continue
			dle = frappe.db.get_value(
				"Debt Ledger Entry",
				item.debt_ledger_entry,
				[
					"name",
					"docstatus",
					"outstanding_amount",
					"adjustment_credit_amount",
					"waived_amount",
					"is_reserved",
				],
				as_dict=True,
				for_update=True,
			)
			if not dle or cint(dle.docstatus) == 2 or cint(dle.is_reserved):
				frappe.throw(
					_("Obligation {0} changed state while Payment Receipt {1} was awaiting verification.").format(
						item.debt_ledger_entry, self.name
					)
				)
			if to_decimal(dle.outstanding_amount, quantum) < to_decimal(item.amount, quantum):
				frappe.throw(
					_("Outstanding balance on obligation {0} changed while awaiting verification.").format(
						item.debt_ledger_entry
					)
				)
			if dle.name in expected_touched:
				exp_adj, exp_waiv = expected_touched[dle.name]
				if (
					to_decimal(dle.adjustment_credit_amount, quantum) != exp_adj
					or to_decimal(dle.waived_amount, quantum) != exp_waiv
				):
					frappe.throw(
						_("Obligation {0} received adjustments or waivers while awaiting verification.").format(
							dle.name
						)
					)

	def _get_custodial_source(self, name: str, *, lock: bool = False):
		source = frappe.get_doc("Payment Receipt", name, for_update=lock)
		source.check_permission("read")
		ctype, cname = source.custodial_container_type, source.custodial_container_name
		if ctype not in ("Collection Point", "Treasury Account") or not cname:
			frappe.throw(_("Invalid custodial container on Payment Receipt {0}.").format(name))
		frappe.has_permission(ctype, "read", doc=cname, throw=True)
		return source

	def get_custodial_containers(self, *, lock: bool = False) -> tuple[set[str], set[str]]:
		"""Authorize and identify the containers behind all custody sources."""
		points, accounts = set(), set()
		quantum, _prec = get_currency_quantum()
		for name in sorted(self._custodial_amounts_by_source(quantum)):
			source = self._get_custodial_source(name, lock=lock)
			containers = points if source.custodial_container_type == "Collection Point" else accounts
			containers.add(source.custodial_container_name)
		return points, accounts

	def _custodial_amounts_by_source(self, quantum: Decimal) -> dict[str, Decimal]:
		amounts = {}
		for row in self.payment_methods or []:
			if row.payment_method == "Custodial Reapplication" and row.custodial_source_receipt:
				name = row.custodial_source_receipt
				amounts[name] = amounts.get(name, Decimal(0)) + to_decimal(row.amount, quantum)
		return amounts

	def update_custodial_commitments(self, quantum: Decimal, *, reserve: bool) -> None:
		"""Adjust pending claims under the same source lock used for disbursements."""
		amounts = self._custodial_amounts_by_source(quantum)
		for name in sorted(amounts):
			source = self._get_custodial_source(name, lock=True)
			held = _pending_custodial_allocations(source, quantum, lock=True)
			held += amounts[name] if reserve else -amounts[name]
			if not 0 <= held <= to_decimal(source.custodial_remaining_amount, quantum):
				frappe.throw(_("Invalid pending custodial balance on Payment Receipt {0}.").format(name))
			source.db_set("custodial_pending_amount", held, update_modified=False)

	def _consume_custodial_reapplications(self, quantum: Decimal) -> None:
		by_source = self._custodial_amounts_by_source(quantum)
		zero = Decimal("0").quantize(quantum)
		sources = {}
		for src_name in sorted(by_source):
			src = self._get_custodial_source(src_name, lock=True)
			usable = to_decimal(src.custodial_remaining_amount, quantum) - _pending_custodial_allocations(
				src, quantum, lock=True
			)
			if usable < by_source[src_name]:
				frappe.throw(
					_("Insufficient custodial balance remaining on Payment Receipt {0}.").format(src_name)
				)
			sources[src_name] = src

		for src_name in sorted(by_source):
			amt = by_source[src_name]
			src = sources[src_name]
			record_treasury_movement(
				container_type=src.custodial_container_type,
				container_name=src.custodial_container_name,
				movement_category="Custody",
				movement_type="Custodial Reapplication Release",
				amount=amt,
				physical_delta=zero,
				custodial_reserve_delta=-amt,
				reference_doctype="Payment Receipt",
				reference_name=self.name,
				line_key=f"REAPP:{src_name}",
				idempotency_key=f"PREC-REAPP:{self.name}:{src_name}",
				remarks=_("Custodial funds from {0} reapplied on {1}").format(src_name, self.name),
			)
			new_rem = (to_decimal(src.custodial_remaining_amount, quantum) - amt).quantize(quantum)
			src.db_set("custodial_remaining_amount", new_rem, update_modified=False)

	def _execute_financial_settlement(self, *, verified_at) -> None:
		quantum, _prec = get_currency_quantum()
		zero = Decimal("0").quantize(quantum)
		pay_dt = getdate(self.payment_date or local_today())

		late_debts = list(self.flags.late_charge_debts or [])
		if not late_debts:
			seen_late: set[str] = set()
			for item in self.payment_items or []:
				if item.monthly_bill_group:
					dle_type = frappe.db.get_value("Debt Ledger Entry", item.debt_ledger_entry, "entry_type")
					ld = item.debt_ledger_entry if dle_type == "Monthly Fee" else _late_charge_debt(item.monthly_bill_group)
					if ld and ld not in seen_late:
						seen_late.add(ld)
						late_debts.append(ld)
			late_debts.sort()

		charges = [
			charge
			for debt in late_debts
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
				charge["debt_ledger_entry"],
				paid_delta=amount,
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

	def _queue_payment_confirmed_event(self) -> None:
		ref_op = self.refinancing_operation_type or "None"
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
		self.custodial_refund_entries = self.get_doc_before_save().custodial_refund_entries
		quantum, _prec = get_currency_quantum()

		if not (self.cancellation_reason or "").strip():
			frappe.throw(_("Cancellation Reason is required to cancel a Payment Receipt."))

		if self.status == "Pending Verification":
			if not self.flags.get("_verification_rejection_cancel"):
				frappe.throw(
					_(
						"Payment Receipt {0} is pending verification and must be resolved via Payment Verification {1}."
					).format(self.name, self.payment_verification or "")
				)
			return

		sc_status = frappe.db.get_value("Service Contract", self.service_contract, "status", for_update=True)
		if sc_status == "Closed":
			frappe.throw(
				_("Cannot cancel Payment Receipt {0} because Service Contract {1} is Closed.").format(
					self.name, self.service_contract
				)
			)

		assert_no_pending_contract_payment_verification(
			self.service_contract,
			exclude_receipt=self.name,
			operation_label=_("Payment Receipt Cancellation"),
			for_update=True,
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

		if self.flags.treasury_active:
			self._validate_treasury_cancellation_treatment(quantum)

	def _net_external_payment_amount(self, quantum: Decimal) -> Decimal:
		parts = (
			to_decimal(self.cash_portion_total, quantum)
			+ to_decimal(self.non_cash_portion_total, quantum)
			+ to_decimal(self.custodial_portion_total, quantum)
		).quantize(quantum)
		if parts >= quantum:
			return parts
		return to_decimal(self.net_cash_retained, quantum)

	def _validate_treasury_cancellation_treatment(self, quantum: Decimal) -> None:
		net_money = self._net_external_payment_amount(quantum)
		if net_money < quantum:
			self.cancellation_fund_treatment = None
			self.refund_source_type = None
			self.refund_source_name = None
			self.refund_treasury_account = None
			self.refund_collection_point = None
			self.refund_cash_session = None
			self.custodial_container_type = None
			self.custodial_container_name = None
			return

		treatment = (self.cancellation_fund_treatment or "").strip()
		if treatment not in ("Effective Refund", "Retain in Custody"):
			frappe.throw(
				_(
					"Select Cancellation Fund Treatment ('Effective Refund' or 'Retain in Custody') to cancel Payment Receipt {0} while Treasury is enabled."
				).format(self.name)
			)
		self.cancellation_fund_treatment = treatment

		if treatment == "Effective Refund":
			src_type = (self.refund_source_type or "").strip()
			src_name = (self.refund_source_name or "").strip()
			if src_type not in ("Collection Point", "Treasury Account") or not src_name:
				frappe.throw(
					_("Specify Refund Source Type and Refund Source to execute an Effective Refund on {0}.").format(
						self.name
					)
				)
			if src_type == "Treasury Account":
				get_authorized_treasury_account(src_name, ptype="read", require_enabled=True, for_update=True)
				cycle = assert_treasury_enabled()
				balances = get_container_balances("Treasury Account", src_name, cycle["name"], for_update=True)
				if balances["available_balance"] < net_money:
					frappe.throw(
						_("Insufficient available balance in Treasury Account {0} ({1} < {2}) for refund.").format(
							src_name, balances["available_balance"], net_money
						)
					)
				self.refund_treasury_account = src_name
				self.refund_collection_point = None
				self.refund_cash_session = None
			else:
				frappe.has_permission("Collection Point", "read", doc=src_name, throw=True)
				session_doc = get_and_lock_active_cash_session(require_current_day=True, current=True)
				if session_doc.collection_point != src_name:
					frappe.throw(
						_(
							"Your active Cash Session belongs to Collection Point {0}, not {1}."
						).format(session_doc.collection_point, src_name)
					)
				balances = get_container_balances(
					"Collection Point", src_name, session_doc.enablement_cycle, for_update=True
				)
				if balances["available_balance"] < net_money:
					frappe.throw(
						_("Insufficient available cash in Collection Point {0} ({1} < {2}) for refund.").format(
							src_name, balances["available_balance"], net_money
						)
					)
				self.refund_collection_point = src_name
				self.refund_cash_session = session_doc.name
				self.refund_treasury_account = None
			self.custodial_container_type = None
			self.custodial_container_name = None
		else:
			ctype = (self.custodial_container_type or "").strip()
			cname = (self.custodial_container_name or "").strip()
			if ctype not in ("Collection Point", "Treasury Account") or not cname:
				frappe.throw(
					_(
						"Specify Custodial Container Type and Custodial Container to retain funds in custody on {0}."
					).format(self.name)
				)
			if ctype == "Treasury Account":
				get_authorized_treasury_account(cname, ptype="read", require_enabled=True, for_update=True)
			else:
				frappe.has_permission("Collection Point", "read", doc=cname, throw=True)
				lock_collection_points([cname])
			cycle = assert_treasury_enabled()
			balances = get_container_balances(ctype, cname, cycle["name"], for_update=True)
			if balances["available_balance"] < net_money:
				frappe.throw(
					_(
						"Insufficient available balance in {0} {1} ({2} < {3}) to place funds in custody."
					).format(_(ctype), cname, balances["available_balance"], net_money)
				)
			self.refund_source_type = None
			self.refund_source_name = None
			self.refund_treasury_account = None
			self.refund_collection_point = None
			self.refund_cash_session = None

	def on_cancel(self) -> None:
		quantum, _prec = get_currency_quantum()
		zero = Decimal("0").quantize(quantum)
		frappe.db.sql(
			"SELECT name FROM `tabService Contract` WHERE name = %s FOR UPDATE",
			(self.service_contract,),
		)

		if self.flags.get("_verification_rejection_cancel"):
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
			return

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

		# 5. Record compensatory Treasury movement in current effective date when Treasury is enabled
		if self.flags.treasury_active:
			net_money = self._net_external_payment_amount(quantum)
			if net_money >= quantum:
				if self.cancellation_fund_treatment == "Effective Refund":
					record_treasury_movement(
						container_type=self.refund_source_type,
						container_name=self.refund_source_name,
						movement_category="Refund",
						movement_type="Receipt Cancellation Refund",
						amount=net_money,
						physical_delta=-net_money,
						reference_doctype="Payment Receipt",
						reference_name=self.name,
						idempotency_key=f"PREC-CANCEL-REF:{self.name}",
						cash_session=self.refund_cash_session if self.refund_source_type == "Collection Point" else None,
						is_reversal=1,
						remarks=self.cancellation_reason,
					)
					self.db_set("cancellation_fund_treatment", "Effective Refund")
					self.db_set("refund_source_type", self.refund_source_type)
					self.db_set("refund_source_name", self.refund_source_name)
					self.db_set("refund_treasury_account", self.refund_treasury_account)
					self.db_set("refund_collection_point", self.refund_collection_point)
					self.db_set("refund_cash_session", self.refund_cash_session)
				elif self.cancellation_fund_treatment == "Retain in Custody":
					record_treasury_movement(
						container_type=self.custodial_container_type,
						container_name=self.custodial_container_name,
						movement_category="Custody",
						movement_type="Receipt Cancellation Custodial Hold",
						amount=net_money,
						physical_delta=zero,
						custodial_reserve_delta=net_money,
						reference_doctype="Payment Receipt",
						reference_name=self.name,
						idempotency_key=f"PREC-CANCEL-HOLD:{self.name}",
						remarks=self.cancellation_reason,
					)
					self.db_set("cancellation_fund_treatment", "Retain in Custody")
					self.db_set("custodial_container_type", self.custodial_container_type)
					self.db_set("custodial_container_name", self.custodial_container_name)
					self.db_set({
						"custodial_remaining_amount": net_money,
						"custodial_pending_amount": 0,
						"custodial_refund_entries": "{}",
					})

		now_ts = local_now()
		for row in self.payment_methods or []:
			if row.verified_reference_key:
				# Release the paid-reference claim inside the authorized cancellation.
				row.db_set("verified_reference_key", None, update_modified=False)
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
		values.get("mode_of_payment") not in ("Cash", "Combined")
		or not cint(get_collections_settings().get("enable_change_calculation"))
	):
		return {}
	doc = frappe.new_doc("Payment Receipt")
	draft_fields = (
		"service_contract",
		"payment_date",
		"mode_of_payment",
		"reference_no",
		"destination_account",
		"check_bank",
		"check_date",
		"supporting_attachment",
		"payment_methods",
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
		return {
			"required": format(to_decimal(doc.cash_portion_total, quantum), "f"),
			"precision": precision,
		} if requires_confirmation else {}
	keys = (
		"total_to_pay", "current_debt", "total_pending", "net_cash_retained", "advance_applied_total",
		"projected_late_surcharges_total",
		"new_advance_total", "remaining_advance_balance", "refinancing_operation_amount",
		"selected_obligations_total", "available_credit_balance", "available_credit_applied",
		"remaining_available_credit", "total_settled", "requested_available_credit", "unclassified_balance",
		"cash_portion_total", "non_cash_portion_total", "custodial_portion_total",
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
def cancel_payment_receipt_with_reason(
	receipt_name: str,
	cancellation_reason: str,
	cancellation_fund_treatment: str | None = None,
	container_type: str | None = None,
	container_name: str | None = None,
) -> dict:
	"""Controlled Desk cancellation helper recording mandatory cancellation_reason and Treasury fund treatment before cancel."""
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
	if cancellation_fund_treatment:
		doc.cancellation_fund_treatment = cancellation_fund_treatment
		if cancellation_fund_treatment == "Effective Refund":
			doc.refund_source_type = container_type
			doc.refund_source_name = container_name
		elif cancellation_fund_treatment == "Retain in Custody":
			doc.custodial_container_type = container_type
			doc.custodial_container_name = container_name
	doc.cancel()
	return {
		"name": doc.name,
		"status": doc.status,
		"cancellation_fund_treatment": doc.cancellation_fund_treatment,
		"custodial_remaining_amount": flt(doc.custodial_remaining_amount),
	}


@frappe.whitelist(methods=["POST"])
def refund_custodial_receipt_balance(
	receipt_name: str,
	amount: float | str,
	refund_reason: str,
	operation_id: str,
) -> dict:
	"""Disburse remaining custodial funds held on a cancelled Payment Receipt."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	try:
		operation = UUID(operation_id)
		if operation.version != 4:
			raise ValueError
	except (TypeError, ValueError, AttributeError):
		frappe.throw(_("A valid custodial refund operation ID is required."))
	key = f"PREC-CUST-REF:{operation.hex}"

	clean_reason = (refund_reason or "").strip()
	if not clean_reason:
		frappe.throw(_("Refund reason is required."))

	quantum, _prec = get_currency_quantum()
	preview = frappe.get_doc("Payment Receipt", receipt_name)
	preview.check_permission("cancel")

	frappe.db.get_value("Service Contract", preview.service_contract, "name", for_update=True)
	doc = frappe.get_doc("Payment Receipt", receipt_name, for_update=True)
	doc.check_permission("cancel")

	if cint(doc.docstatus) != 2 or doc.status != "Cancelled" or doc.cancellation_fund_treatment != "Retain in Custody":
		frappe.throw(_("Payment Receipt {0} does not hold active custodial funds.").format(doc.name))

	ctype = doc.custodial_container_type
	cname = doc.custodial_container_name
	if ctype not in ("Treasury Account", "Collection Point") or not cname:
		frappe.throw(_("Invalid custodial container on Payment Receipt {0}.").format(doc.name))
	frappe.has_permission(ctype, "read", doc=cname, throw=True)

	treasury_active = is_treasury_enabled(for_financial_operation=True)
	# Resolve committed replays by an existing ledger primary key. Looking up an
	# absent unique index key FOR UPDATE locks its gap across unrelated refunds.
	refund_entries = json.loads(doc.custodial_refund_entries or "{}")
	entry_name = refund_entries.get(operation.hex)
	raw_amount = format(Decimal(str(amount)), "f") if isinstance(amount, float) else str(amount)
	if entry_name:
		existing = frappe.get_doc("Treasury Ledger Entry", entry_name, for_update=True)
		original_quantum = Decimal(1).scaleb(-cint(existing.currency_precision))
		if (
			existing.idempotency_key != key
			or existing.reference_doctype != doc.doctype
			or existing.reference_name != doc.name
			or existing.movement_type != "Custodial Refund"
			or existing.amount != _parse_cash_amount(raw_amount, original_quantum)
			or existing.remarks != clean_reason
		):
			frappe.throw(_("Custodial refund operation ID was already used with different parameters."))
		return {
			"payment_receipt": doc.name,
			"treasury_ledger_entry": existing.name,
			"refunded_amount": float(existing.amount),
			"custodial_remaining_amount": float(existing.line_key.removeprefix("CUST_REF:")),
		}

	if not treasury_active:
		frappe.throw(_("Treasury must be enabled to disburse custodial receipt funds."))

	rem_dec = to_decimal(doc.custodial_remaining_amount, quantum)
	held_dec = _pending_custodial_allocations(doc, quantum, lock=True)
	if to_decimal(doc.custodial_pending_amount, quantum) < 0:
		doc.db_set("custodial_pending_amount", held_dec, update_modified=False)
	usable_dec = (rem_dec - held_dec).quantize(quantum)
	if usable_dec < quantum:
		frappe.throw(_("No unallocated custodial balance remains on Payment Receipt {0}.").format(doc.name))

	disburse_dec = _parse_cash_amount(raw_amount, quantum)
	if disburse_dec < quantum or disburse_dec > usable_dec:
		frappe.throw(
			_("Custodial refund amount must be between {0} and {1}.").format(quantum, usable_dec)
		)

	session_name = None
	if ctype == "Treasury Account":
		get_authorized_treasury_account(cname, ptype="read", require_enabled=True, for_update=True)
	elif ctype == "Collection Point":
		session_doc = get_and_lock_active_cash_session(require_current_day=True, current=True)
		if session_doc.collection_point != cname:
			frappe.throw(
				_("Your active Cash Session belongs to Collection Point {0}, not {1}.").format(
					session_doc.collection_point, cname
				)
			)
		session_name = session_doc.name

	active_cycle = assert_treasury_enabled()
	balances = get_container_balances(ctype, cname, active_cycle["name"], for_update=True)
	if balances["physical_balance"] < disburse_dec or balances["custodial_reserved"] < disburse_dec:
		frappe.throw(
			_("Insufficient physical or custodial balance on {0} {1} to complete refund.").format(_(ctype), cname)
		)

	new_rem = (rem_dec - disburse_dec).quantize(quantum)
	try:
		tle = record_treasury_movement(
			container_type=ctype,
			container_name=cname,
			movement_category="Refund",
			movement_type="Custodial Refund",
			amount=disburse_dec,
			physical_delta=-disburse_dec,
			custodial_reserve_delta=-disburse_dec,
			reference_doctype="Payment Receipt",
			reference_name=doc.name,
			line_key=f"CUST_REF:{new_rem}",
			idempotency_key=key,
			cash_session=session_name,
			remarks=clean_reason,
		)
	except frappe.UniqueValidationError:
		frappe.throw(_("Custodial refund operation ID was already used with different parameters."))
	refund_entries[operation.hex] = tle.name
	doc.db_set({
		"custodial_remaining_amount": new_rem,
		"custodial_refund_entries": json.dumps(refund_entries, sort_keys=True),
	}, update_modified=False)
	return {
		"payment_receipt": doc.name,
		"treasury_ledger_entry": tle.name,
		"refunded_amount": float(disburse_dec),
		"custodial_remaining_amount": float(new_rem),
	}

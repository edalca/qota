# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Authoritative single-source contractual obligation ledger in Collections."""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, get_datetime, getdate

from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import consume_advance_fifo
from qota.common.dates import format_period_mm_yyyy, local_now, local_today
from qota.common.events import queue_domain_event
from qota.common.money import get_currency_quantum, to_decimal


_SETTLEMENT_FIELDS = (
	"paid_amount",
	"advance_applied_amount",
	"refinanced_amount",
	"waived_amount",
	"adjustment_credit_amount",
)

_IMMUTABLE_IDENTITY_FIELDS = (
	"service_contract",
	"entry_type",
	"amount",
	"reference_doctype",
	"reference_name",
	"billing_period",
	"billing_cycle",
	"refinancing_installment_id",
	"installment_number",
	"scheduled_date",
	"scheduled_period",
	"monthly_bill",
	"is_independent_charge",
	"regularization_charge_key",
	"regularization_voided",
)

_PAYMENT_STATUS_DOCTYPES = (
	"Monthly Bill",
	"Connection Bill",
	"Service Charge",
	"Service Fine",
	"Service Reconnection",
	"Service Status Cycle",
)

_PERIOD_PATTERN = re.compile(r"^(0[1-9]|1[0-2])-\d{4}$")


def on_doctype_update():
	frappe.db.add_index(
		"Debt Ledger Entry", ["service_contract", "entry_type", "due_date", "creation", "name"],
		"debt_contract_chronology",
	)
	frappe.db.add_unique(
		"Debt Ledger Entry", ["reference_name", "regularization_charge_key"], "regularization_charge_identity"
	)


class DebtLedgerEntry(Document):
	"""Single source of truth for contractual accounts receivable and settlement breakdown."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		adjustment_credit_amount: DF.Currency
		advance_applied_amount: DF.Currency
		amended_from: DF.Link | None
		amount: DF.Currency
		billing_cycle: DF.Link | None
		billing_period: DF.Data | None
		description: DF.SmallText | None
		due_date: DF.Date | None
		entry_type: DF.Literal[
			"Monthly Fee",
			"Connection Fee",
			"Late Fee",
			"Reconnection Fee",
			"Other Fee",
			"Service Fine",
			"Surcharge",
			"Refinancing Down Payment",
			"Refinancing Installment",
			"Refinancing Capital Payment",
			"Refinancing Early Settlement",
			"Payment Difference",
			"Regularization Adjustment",
		]
		installment_number: DF.Int
		interest_component: DF.Currency
		is_reserved: DF.Check
		outstanding_amount: DF.Currency
		paid_amount: DF.Currency
		principal_component: DF.Currency
		reference_doctype: DF.Link
		reference_name: DF.DynamicLink
		refinanced_amount: DF.Currency
		refinancing_installment_id: DF.Data | None
		reserved_by_refinancing: DF.Link | None
		reserved_until: DF.Datetime | None
		scheduled_date: DF.Date | None
		scheduled_period: DF.Data | None
		service_contract: DF.Link
		status: DF.Literal["Unpaid", "Partially Paid", "Paid"]
		waived_amount: DF.Currency
	# end: auto-generated types

	def before_validate(self) -> None:
		quantum, _prec = get_currency_quantum()
		if self.is_new():
			self.flags._prev_settled_dec = Decimal("0").quantize(quantum)
			if not self.billing_period:
				self.billing_period = format_period_mm_yyyy(self.due_date or local_today())
			if self.scheduled_date and not self.scheduled_period:
				self.scheduled_period = format_period_mm_yyyy(self.scheduled_date)
		else:
			db_row = frappe.db.get_value(
				"Debt Ledger Entry",
				self.name,
				list(_SETTLEMENT_FIELDS),
				as_dict=True,
			)
			self.flags._prev_settled_dec = sum(
				(to_decimal((db_row or {}).get(f), quantum) for f in _SETTLEMENT_FIELDS),
				Decimal("0").quantize(quantum),
			)

	def validate(self) -> None:
		if not self.flags.get("_authorized_ledger_write"):
			frappe.throw(_("Debt Ledger Entries can only be changed through their source transactions."))

		self._validate_origin_and_immutability()
		self._validate_reservation_state()
		self._reconcile_balances()

	def _validate_reservation_state(self) -> None:
		if cint(self.is_reserved):
			rtype = (self.reservation_type or "").strip()
			if not rtype and self.reserved_by_refinancing:
				rtype = "Debt Refinancing"
			self.reservation_type = rtype
			if rtype == "Debt Refinancing":
				if not self.reserved_by_refinancing or not self.reserved_until:
					frappe.throw(
						_("Reserved Debt Ledger Entries require both Reserved By Refinancing and Reserved Until.")
					)
				self.reserved_by_doctype = "Debt Refinancing"
				self.reserved_by_name = self.reserved_by_refinancing
			elif rtype == "Payment Verification":
				if self.reserved_by_doctype not in ("Payment Receipt", "Payment Verification") or not self.reserved_by_name:
					frappe.throw(
						_("Payment verification reservations require an authorized Payment Receipt or Payment Verification reference.")
					)
				self.reserved_by_refinancing = None
				self.reserved_until = None
			else:
				frappe.throw(_("Reserved Debt Ledger Entries require a valid reservation type."))
		else:
			self.reservation_type = None
			self.reserved_by_refinancing = None
			self.reserved_by_doctype = None
			self.reserved_by_name = None
			self.reserved_until = None

	def _validate_origin_and_immutability(self) -> None:
		if not self.service_contract:
			frappe.throw(_("Service Contract is required for Debt Ledger Entry."))
		if not self.reference_doctype or not self.reference_name:
			frappe.throw(_("Reference Doctype and Reference Name are required for Debt Ledger Entry."))

		if self.is_new():
			if not self.billing_period or not _PERIOD_PATTERN.match((self.billing_period or "").strip()):
				frappe.throw(_("Debt Ledger Entry Period must follow MM-YYYY format."))
			self._validate_new_source()
			return

		previous = frappe.get_doc("Debt Ledger Entry", self.name)
		quantum, _prec = get_currency_quantum()
		for field in _IMMUTABLE_IDENTITY_FIELDS:
			prev_val = previous.get(field)
			curr_val = self.get(field)
			if field == "amount":
				if to_decimal(prev_val, quantum) != to_decimal(curr_val, quantum):
					frappe.throw(_("Debt Ledger Entry original amount is immutable."))
			elif field in ("installment_number", "is_independent_charge", "regularization_voided"):
				if cint(prev_val) != cint(curr_val):
					frappe.throw(_("Debt Ledger Entry field '{0}' is immutable.").format(field))
			elif field == "scheduled_date":
				prev_d = getdate(prev_val) if prev_val else None
				curr_d = getdate(curr_val) if curr_val else None
				if prev_d != curr_d:
					frappe.throw(_("Debt Ledger Entry field '{0}' is immutable.").format(field))
			elif (prev_val or "") != (curr_val or ""):
				frappe.throw(_("Debt Ledger Entry field '{0}' is immutable.").format(field))

	def _validate_new_source(self) -> None:
		if self.entry_type == "Regularization Adjustment":
			self._validate_regularization_source()
			return
		if self.monthly_bill or self.regularization_charge_key or self.regularization_voided or cint(self.is_independent_charge):
			frappe.throw(_("Regularization fields require a Billing Regularization source."))
		origins = {
			"Monthly Fee": [("Monthly Bill", "grand_total")],
			"Connection Fee": [("Connection Bill", "amount")],
			"Service Fine": [("Service Charge", "amount")],
			"Surcharge": [("Service Charge", "amount")],
			"Reconnection Fee": [("Service Status Cycle", "reconnection_final_amount")],
			"Refinancing Down Payment": [("Debt Refinancing", "down_payment")],
			"Refinancing Installment": [("Debt Refinancing", None)],
			"Refinancing Capital Payment": [("Debt Refinancing", None)],
			"Refinancing Early Settlement": [("Debt Refinancing", None)],
			"Payment Difference": [("Payment Receipt Adjustment", "difference_amount")],
		}
		if frappe.flags.get("in_patch"):
			origins["Service Fine"].append(("Service Fine", "amount"))
			origins["Reconnection Fee"].append(("Service Reconnection", "reconnection_fee"))

		allowed_sources = origins.get(self.entry_type, [])
		matched = next(((dt, amt) for dt, amt in allowed_sources if dt == self.reference_doctype), None)
		if not matched:
			frappe.throw(_("Invalid source for obligation type {0}.").format(self.entry_type))
		doctype, amount_field = matched

		fields = ["docstatus", "service_contract"]
		if amount_field:
			fields.append(amount_field)
		if doctype == "Monthly Bill":
			fields.append("billing_cycle")
		if doctype == "Service Charge":
			fields.append("charge_category")
		if doctype == "Service Status Cycle":
			fields.append("reconnection_order_date")
		if doctype == "Payment Receipt Adjustment":
			adj_meta = frappe.get_meta("Payment Receipt Adjustment")
			if adj_meta.has_field("adjustment_type"):
				fields.append("adjustment_type")

		source = frappe.db.get_value(doctype, self.reference_name, fields, as_dict=True, for_update=True)
		if not source or source.docstatus != 1 or source.service_contract != self.service_contract:
			frappe.throw(_("The obligation requires a submitted source for the same contract."))

		if doctype == "Service Charge":
			expected_category = "Fine" if self.entry_type == "Service Fine" else "Surcharge"
			if source.charge_category != expected_category:
				frappe.throw(
					_("Service Charge category '{0}' does not match obligation type '{1}'.").format(
						source.charge_category, self.entry_type
					)
				)
		if doctype == "Service Status Cycle" and not source.reconnection_order_date:
			frappe.throw(
				_("A Reconnection Fee Debt Ledger Entry requires an issued reconnection order on Service Status Cycle.")
			)
		if doctype == "Payment Receipt Adjustment" and "adjustment_type" in source:
			if source.adjustment_type != "Underpayment":
				frappe.throw(
					_("Payment Difference Debt Ledger Entry requires an Underpayment Payment Receipt Adjustment.")
				)

		quantum, _precision = get_currency_quantum()
		identity = {
			"reference_doctype": doctype,
			"reference_name": self.reference_name,
			"entry_type": self.entry_type,
			"docstatus": ["!=", 2],
		}

		if amount_field:
			expected_amount = abs(to_decimal(source[amount_field], quantum)) if doctype == "Payment Receipt Adjustment" else to_decimal(source[amount_field], quantum)
			if to_decimal(self.amount, quantum) != expected_amount:
				frappe.throw(_("The obligation amount must equal its source amount."))
		elif self.entry_type == "Refinancing Installment":
			sched_meta = frappe.get_meta("Amortization Schedule Item")
			amt_col = "total_amount" if sched_meta.has_field("total_amount") else "amount"
			if self.refinancing_installment_id:
				row = frappe.db.get_value(
					"Amortization Schedule Item",
					{
						"name": self.refinancing_installment_id,
						"parenttype": doctype,
						"parent": self.reference_name,
					},
					["name", amt_col],
					as_dict=True,
				)
				if not row:
					frappe.throw(
						_("The obligation must reference an existing Amortization Schedule Item on {0}.").format(
							self.reference_name
						)
					)
				expected_amount = to_decimal(row.get(amt_col), quantum)
				identity["refinancing_installment_id"] = self.refinancing_installment_id
			else:
				installments = frappe.get_all(
					"Amortization Schedule Item",
					filters={"parenttype": doctype, "parent": self.reference_name, "due_date": self.due_date},
					pluck=amt_col,
				)
				if len(installments) != 1:
					frappe.throw(_("The obligation must identify one scheduled installment by due date."))
				expected_amount = to_decimal(installments[0], quantum)
				identity["due_date"] = self.due_date

			if to_decimal(self.amount, quantum) != expected_amount:
				frappe.throw(_("The obligation amount must equal its source amount."))
		elif self.entry_type == "Refinancing Capital Payment":
			if not self.refinancing_installment_id:
				frappe.throw(
					_("Refinancing Capital Payment requires a unique operation identifier in refinancing_installment_id.")
				)
			identity["refinancing_installment_id"] = self.refinancing_installment_id
		elif self.entry_type == "Refinancing Early Settlement":
			if self.refinancing_installment_id:
				identity["refinancing_installment_id"] = self.refinancing_installment_id

		if doctype == "Monthly Bill" and (source.billing_cycle or None) != (self.billing_cycle or None):
			frappe.throw(_("The obligation and its source must belong to the same billing cycle."))
		if frappe.db.get_value(self.doctype, identity, "name", for_update=True):
			frappe.throw(_("An obligation already exists for this source and charge."))

	def _validate_regularization_source(self) -> None:
		if self.reference_doctype != "Billing Regularization" or not self.regularization_charge_key or self.regularization_voided:
			frappe.throw(_("A regularization obligation requires its authorized charge identity."))
		source = frappe.db.get_value(
			"Billing Regularization", self.reference_name, ["docstatus", "mode"], as_dict=True, for_update=True
		)
		if not source or source.docstatus != 1 or source.mode != "Billing Adjustment":
			frappe.throw(_("A regularization obligation requires a submitted Billing Adjustment."))
		rows = frappe.db.sql(
			"""
			SELECT monthly_bill, delta, due_date, adjustment_kind
			FROM `tabBilling Regularization Item`
			WHERE parent = %s AND parenttype = 'Billing Regularization'
			  AND service_contract = %s AND charge_key = %s AND delta > 0
			  AND result IN ('Ready', 'Technical Error')
			ORDER BY idx FOR UPDATE
			""",
			(self.reference_name, self.service_contract, self.regularization_charge_key),
			as_dict=True,
		)
		quantum, _precision = get_currency_quantum()
		if len(rows) != 1 or to_decimal(rows[0].delta, quantum) != to_decimal(self.amount, quantum):
			frappe.throw(_("The obligation must equal the amount authorized for this regularization item."))
		row = rows[0]
		expected_independent = cint(row.adjustment_kind == "Independent Charge")
		if (
			not row.due_date
			or getdate(row.due_date) != getdate(self.due_date)
			or (row.monthly_bill or None) != (self.monthly_bill or None)
			or expected_independent != cint(self.is_independent_charge)
		):
			frappe.throw(_("The obligation must preserve the authorized due date and monthly bill relationship."))

	def _reconcile_balances(self) -> None:
		quantum, _prec = get_currency_quantum()
		zero = Decimal("0").quantize(quantum)

		amount = to_decimal(self.amount, quantum)
		if amount < quantum:
			frappe.throw(_("Amount must be greater than zero to create a Debt Ledger Entry."))

		settled = zero
		for field in _SETTLEMENT_FIELDS:
			raw = Decimal(str(self.get(field) or 0))
			if raw < 0:
				frappe.throw(_("Ledger settlement field '{0}' cannot be negative.").format(field))
			val = to_decimal(raw, quantum)
			setattr(self, field, float(val))
			settled += val

		if settled > amount:
			frappe.throw(
				_("Total settled amount ({0}) cannot exceed original Debt Ledger Entry amount ({1}).").format(
					settled, amount
				)
			)

		outstanding = (amount - settled).quantize(quantum)
		self.amount = float(amount)
		self.outstanding_amount = float(outstanding)

		if outstanding == zero:
			self.status = "Paid"
		elif settled > zero:
			self.status = "Partially Paid"
		else:
			self.status = "Unpaid"

	def _record_settlement_delta(self) -> Decimal:
		quantum, _prec = get_currency_quantum()
		current_settled = sum(
			(to_decimal(self.get(f), quantum) for f in _SETTLEMENT_FIELDS),
			Decimal("0").quantize(quantum),
		)
		prev_settled = self.flags.get("_prev_settled_dec")
		if prev_settled is None:
			prev_settled = Decimal("0").quantize(quantum)
		delta = (current_settled - prev_settled).quantize(quantum)
		self.flags._last_settled_delta = delta if delta >= quantum else None
		self.flags._prev_settled_dec = current_settled
		return delta

	def after_insert(self) -> None:
		self.apply_advance_payments()
		if self.monthly_bill:
			self.sync_reference_document_status()
		self._record_settlement_delta()

	def on_update(self) -> None:
		self.sync_reference_document_status()
		self._record_settlement_delta()

	def apply_advance_payments(self) -> None:
		"""Apply existing FIFO funds to an eligible Monthly Bill obligation."""
		if self.entry_type != "Monthly Fee" or self.reference_doctype != "Monthly Bill":
			return
		if not frappe.db.exists("DocType", "Advance Ledger Entry"):
			return

		quantum, _prec = get_currency_quantum()

		# Canonical lock order: Service Contract -> Debt Ledger Entry -> Advance Ledger Entry
		status = frappe.db.get_value("Service Contract", self.service_contract, "status", for_update=True)
		if not status or status in ("Closed", "Cancelled"):
			return
		locked_row = frappe.db.sql(
			"""
			SELECT docstatus, is_reserved, outstanding_amount, advance_applied_amount
			FROM `tabDebt Ledger Entry`
			WHERE name = %s
			FOR UPDATE
			""",
			(self.name,),
			as_dict=True,
		)
		if not locked_row or cint(locked_row[0].is_reserved) or cint(locked_row[0].docstatus) == 2:
			return

		needed = to_decimal(locked_row[0].outstanding_amount, quantum)
		if needed < quantum:
			return

		# Leave the lot available if an older debt takes priority over this bill.
		if _chronological_settlement_blocker(
			self.service_contract, self.entry_type, {self.name: needed}, quantum, for_update=True
		):
			return

		consumptions = consume_advance_fifo(
			self.service_contract,
			needed,
			movement_type="Automatic Application",
			reference_doctype="Debt Ledger Entry",
			reference_name=self.name,
			concept=self.entry_type,
			debt_ledger_entry=self.name,
			reason=_("Automatic FIFO advance application to {0} ({1})").format(self.name, self.entry_type),
			allow_partial=True,
		)
		if not consumptions:
			return

		applied_total = sum((c["amount"] for c in consumptions), Decimal("0").quantize(quantum)).quantize(quantum)
		if applied_total < quantum:
			return

		self.run_method("before_automatic_advance_settlement")
		new_adv = (to_decimal(locked_row[0].advance_applied_amount, quantum) + applied_total).quantize(quantum)
		self.advance_applied_amount = float(new_adv)
		self._reconcile_balances()
		self.db_update()
		self.sync_reference_document_status()
		self.flags._settlement_trigger = {
			"doctype": "Advance Ledger Entry",
			"name": consumptions[0]["debit_entry"],
		}

		queue_domain_event(
			"advance_applied",
			{
				"service_contract": self.service_contract,
				"debt_ledger_entry": self.name,
				"entry_type": self.entry_type,
				"applied_amount": float(applied_total),
				"advance_entries": [c["debit_entry"] for c in consumptions],
				"mode": "Automatic",
			},
			source_doctype="Debt Ledger Entry",
			source_name=self.name,
		)

	def sync_reference_document_status(self) -> None:
		"""Derive the source payment status from its obligation and preserve technical execution."""
		bills = get_operative_monthly_bills(self)
		if bills:
			for bill in bills:
				sync_monthly_bill_payment_status(bill)
			return
		if not self.reference_doctype or not self.reference_name:
			return
		if self.reference_doctype not in _PAYMENT_STATUS_DOCTYPES:
			return

		if not frappe.db.exists("DocType", self.reference_doctype):
			return

		meta = frappe.get_meta(self.reference_doctype)
		if not meta.has_field("status"):
			return

		if meta.is_submittable:
			if self.reference_doctype == "Service Status Cycle":
				current = frappe.db.get_value(
					"Service Status Cycle",
					self.reference_name,
					["docstatus", "reconnection_payment_status"],
					as_dict=True,
					for_update=True,
				)
				quantum, _precision = get_currency_quantum()
				paid = to_decimal(self.paid_amount, quantum) + to_decimal(self.advance_applied_amount, quantum)
				payment_status = "Unpaid"
				if paid == to_decimal(self.amount, quantum):
					payment_status = "Paid"
				elif paid > 0:
					payment_status = "Partially Paid"
				if current and cint(current.docstatus) == 1 and current.reconnection_payment_status != payment_status:
					frappe.db.set_value(
						"Service Status Cycle",
						self.reference_name,
						"reconnection_payment_status",
						payment_status,
						update_modified=False,
					)
				return

			if self.reference_doctype == "Service Reconnection":
				current = frappe.db.get_value(
					self.reference_doctype,
					self.reference_name,
					["docstatus", "status", "execution_date"],
					as_dict=True,
					for_update=True,
				)
				if current and cint(current.docstatus) == 1 and not current.execution_date and current.status != "Executed":
					frappe.db.set_value(
						self.reference_doctype,
						self.reference_name,
						"status",
						"Paid" if self.status == "Paid" else "Unpaid",
						update_modified=False,
					)
				return

			current = frappe.db.get_value(
				self.reference_doctype,
				self.reference_name,
				["docstatus", "status"],
				as_dict=True,
				for_update=True,
			)
			if not current or cint(current.docstatus) != 1:
				return

			status_field = meta.get_field("status")
			options = (status_field.options or "").splitlines() if status_field else []
			if "Partially Paid" in options:
				target_status = self.status
			else:
				target_status = "Paid" if self.status == "Paid" else "Unpaid"

			if current.status != target_status:
				frappe.db.set_value(
					self.reference_doctype,
					self.reference_name,
					"status",
					target_status,
					update_modified=False,
				)
		else:
			frappe.db.set_value(
				self.reference_doctype,
				self.reference_name,
				"status",
				self.status,
				update_modified=False,
			)

	def on_trash(self) -> None:
		if not (self.flags.get("_authorized_ledger_delete") or frappe.flags.get("_authorized_ledger_delete")):
			frappe.throw(
				_("Debt Ledger Entries cannot be deleted manually. Cancel the source document if permitted.")
			)

	def before_rename(self, olddn, newdn, merge=False) -> None:
		frappe.throw(_("Debt Ledger Entries are immutable financial records and cannot be renamed."))

	def on_cancel(self) -> None:
		frappe.throw(
			_("Debt Ledger Entries cannot be cancelled manually. This creates accounting inconsistencies.")
		)


def get_operative_monthly_bill(entry) -> str | None:
	"""Return the invoice grouped with this obligation in ordinary settlement."""
	if entry.get("entry_type") == "Monthly Fee" and entry.get("reference_doctype") == "Monthly Bill":
		return entry.get("reference_name")
	if entry.get("entry_type") == "Regularization Adjustment" and not cint(entry.get("is_independent_charge")):
		return entry.get("monthly_bill")
	return None


def get_operative_monthly_bills(entry) -> list[str]:
	"""Locate the open invoice related to an obligation, if any."""
	bill = get_operative_monthly_bill(entry)
	return [bill] if bill else []


def get_monthly_bill_obligations(monthly_bill, *, operative_only=False, for_update=False) -> list[dict]:
	"""Read original and adjusting obligations associated with a Monthly Bill."""
	if not monthly_bill:
		return []
	independent_filter = "AND COALESCE(is_independent_charge, 0) = 0" if operative_only else ""
	return frappe.db.sql(
		f"""
		SELECT * FROM `tabDebt Ledger Entry`
		WHERE docstatus != 2 AND (
			(entry_type = 'Monthly Fee' AND reference_doctype = 'Monthly Bill' AND reference_name = %(bill)s)
			OR (entry_type = 'Regularization Adjustment' AND monthly_bill = %(bill)s {independent_filter})
		)
		ORDER BY (entry_type != 'Monthly Fee'), due_date, creation, name
		{"FOR UPDATE" if for_update else ""}
		""",
		{"bill": monthly_bill},
		as_dict=True,
	)


def sync_monthly_bill_payment_status(monthly_bill: str) -> None:
	"""Derive the visible settlement status from the invoice's operative obligation group."""
	bill = frappe.db.get_value("Monthly Bill", monthly_bill, ["docstatus", "status"], as_dict=True, for_update=True)
	if not bill or bill.docstatus != 1:
		return
	quantum, _precision = get_currency_quantum()
	debts = get_monthly_bill_obligations(monthly_bill, operative_only=True, for_update=True)
	total = sum((to_decimal(row.amount, quantum) for row in debts), Decimal("0"))
	balance = sum((to_decimal(row.outstanding_amount, quantum) for row in debts), Decimal("0"))
	status = "Paid" if balance == 0 else ("Unpaid" if balance == total else "Partially Paid")
	if bill.status != status:
		frappe.db.set_value("Monthly Bill", monthly_bill, "status", status, update_modified=False)


def void_unsettled_debt_for_regularization(debt_name: str) -> None:
	"""Retain the original obligation while removing a reversibly annulled charge from active balances."""
	debt = frappe.get_doc("Debt Ledger Entry", debt_name, for_update=True)
	quantum, _precision = get_currency_quantum()
	if debt.docstatus == 2:
		return
	if debt.is_reserved or any(to_decimal(debt.get(field), quantum) for field in _SETTLEMENT_FIELDS):
		frappe.throw(_("Obligation {0} has settlements or reservations that prevent reversal.").format(debt.name))
	bills = get_operative_monthly_bills(debt)
	debt.db_set({
		"docstatus": 2, "status": "Cancelled", "outstanding_amount": 0, "regularization_voided": 1,
	})
	for monthly_bill in bills:
		sync_monthly_bill_payment_status(monthly_bill)


def clear_and_delete_debt(reference_doctype: str, reference_name: str) -> None:
	"""Validate zero settlements and reservations under lock and delete linked Debt Ledger Entry rows."""
	if not reference_doctype or not reference_name:
		return

	quantum, _prec = get_currency_quantum()
	debts = frappe.db.sql(
		"""
		SELECT
			name, amount, paid_amount, advance_applied_amount,
			refinanced_amount, waived_amount, adjustment_credit_amount,
			is_reserved, reserved_by_refinancing
		FROM `tabDebt Ledger Entry`
		WHERE reference_doctype = %s
		  AND reference_name = %s
		  AND docstatus != 2
		ORDER BY name ASC
		FOR UPDATE
		""",
		(reference_doctype, reference_name),
		as_dict=True,
	)

	if not debts:
		return

	for debt in debts:
		if cint(debt.is_reserved):
			frappe.throw(
				_("Cannot cancel because obligation {0} is currently reserved by Debt Refinancing {1}.").format(
					debt.name, debt.reserved_by_refinancing
				)
			)
		settled = sum(
			(to_decimal(debt.get(f), quantum) for f in _SETTLEMENT_FIELDS),
			Decimal("0").quantize(quantum),
		)
		if settled >= quantum:
			formatted_settled = frappe.format_value(float(settled), {"fieldtype": "Currency"})
			frappe.throw(
				_(
					"Cannot cancel because the associated debt has recorded "
					"settlements ({0}). Please reverse or cancel the related settlements first."
				).format(formatted_settled)
			)

	frappe.flags._authorized_ledger_delete = True
	try:
		for debt in debts:
			frappe.db.sql(
				"""
				UPDATE `tabPayment Receipt Item`
				SET debt_ledger_entry = NULL
				WHERE debt_ledger_entry = %s
				""",
				(debt.name,),
			)
			frappe.delete_doc("Debt Ledger Entry", debt.name, force=1, ignore_permissions=True)
	finally:
		frappe.flags._authorized_ledger_delete = False


def make_debt_ledger_entry(
	contract_name: str,
	entry_type: str,
	amount: float | Decimal,
	ref_dt: str | None = None,
	ref_dn: str | None = None,
	description: str | None = None,
	fiscal_month: int | None = None,
	fiscal_year: int | None = None,
	reference_date: str | date | None = None,
	skip_duplicate_check: bool = False,
	billing_cycle: str | None = None,
	*,
	due_date: str | date | None = None,
	scheduled_date: str | date | None = None,
	scheduled_period: str | None = None,
	refinancing_installment_id: str | None = None,
	installment_number: int | None = None,
	principal_component: float | Decimal = 0,
	interest_component: float | Decimal = 0,
	monthly_bill: str | None = None,
	is_independent_charge: int = 0,
	regularization_charge_key: str | None = None,
) -> DebtLedgerEntry:
	"""Create an authoritative Debt Ledger Entry under Service Contract lock with origin enforcement."""
	if not ref_dt or not ref_dn:
		frappe.throw(_("Reference Doctype and Reference Name are required to create a Debt Ledger Entry."))

	quantum, _prec = get_currency_quantum()
	amount_dec = to_decimal(amount, quantum)
	if amount_dec < quantum:
		frappe.throw(_("Amount must be greater than zero to create a Debt Ledger Entry."))

	contract_status = frappe.db.get_value("Service Contract", contract_name, "status", for_update=True)
	if not contract_status or contract_status in ("Closed", "Cancelled"):
		frappe.throw(_("Service Contract {0} must be open to create an obligation.").format(contract_name))

	anchor_date = getdate(reference_date) if reference_date else local_today()
	if fiscal_month and fiscal_year:
		billing_period = f"{int(fiscal_month):02d}-{int(fiscal_year):04d}"
	else:
		billing_period = format_period_mm_yyyy(anchor_date)

	if entry_type == "Monthly Fee":
		if billing_cycle:
			dup_cycle = frappe.db.sql(
				"""
				SELECT name FROM `tabDebt Ledger Entry`
				WHERE service_contract = %s
				  AND billing_cycle = %s
				  AND entry_type = 'Monthly Fee'
				  AND docstatus != 2
				LIMIT 1
				FOR UPDATE
				""",
				(contract_name, billing_cycle),
			)
			if dup_cycle:
				frappe.throw(
					_("A Monthly Fee Debt Ledger Entry already exists for cycle {0} on contract {1} ({2}).").format(
						billing_cycle, contract_name, dup_cycle[0][0]
					)
				)
		elif not skip_duplicate_check:
			dup_period = frappe.db.sql(
				"""
				SELECT name FROM `tabDebt Ledger Entry`
				WHERE service_contract = %s
				  AND billing_period = %s
				  AND entry_type = 'Monthly Fee'
				  AND docstatus != 2
				LIMIT 1
				FOR UPDATE
				""",
				(contract_name, billing_period),
			)
			if dup_period:
				frappe.throw(
					_("A Debt Ledger Entry of type {0} already exists for period {1} on contract {2} ({3}).").format(
						entry_type, billing_period, contract_name, dup_period[0][0]
					)
				)

	if due_date is not None:
		calculated_due_date = getdate(due_date)
	else:
		settings = frappe.get_single("Billing Settings")
		if entry_type == "Connection Fee":
			days_to_add = int(settings.connection_debt_deadline_days or 30)
		elif entry_type == "Monthly Fee":
			days_to_add = int(settings.days_until_due or 15)
		else:
			days_to_add = 0
		calculated_due_date = add_days(anchor_date, days_to_add)

	sched_date_val = getdate(scheduled_date) if scheduled_date else None
	sched_period_val = scheduled_period or (format_period_mm_yyyy(sched_date_val) if sched_date_val else None)

	debt = frappe.get_doc(
		{
			"doctype": "Debt Ledger Entry",
			"service_contract": contract_name,
			"entry_type": entry_type,
			"amount": float(amount_dec),
			"due_date": calculated_due_date,
			"paid_amount": 0.0,
			"advance_applied_amount": 0.0,
			"refinanced_amount": 0.0,
			"waived_amount": 0.0,
			"adjustment_credit_amount": 0.0,
			"outstanding_amount": float(amount_dec),
			"reference_doctype": ref_dt,
			"reference_name": ref_dn,
			"description": description,
			"status": "Unpaid",
			"billing_period": billing_period,
			"billing_cycle": billing_cycle,
			"scheduled_date": sched_date_val,
			"scheduled_period": sched_period_val,
			"refinancing_installment_id": refinancing_installment_id,
			"installment_number": cint(installment_number) if installment_number else 0,
			"principal_component": float(to_decimal(principal_component, quantum)),
			"interest_component": float(to_decimal(interest_component, quantum)),
			"is_reserved": 0,
			"monthly_bill": monthly_bill,
			"is_independent_charge": cint(is_independent_charge),
			"regularization_charge_key": regularization_charge_key,
		}
	)
	debt.flags._authorized_ledger_write = True
	debt.insert(ignore_permissions=True)
	return debt


def period_sort_key(period: str | None) -> tuple[int, int]:
	"""Return a sortable (year, month) key for MM-YYYY billing periods."""
	parts = (period or "").strip().split("-")
	if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
		return (int(parts[1]), int(parts[0]))
	return (9999, 99)


def has_live_reservation(entry: dict, now: datetime) -> bool:
	"""Assess a ledger reservation at the institutional time without changing it."""
	return bool(
		cint(entry.get("is_reserved"))
		and (not entry.get("reserved_until") or get_datetime(entry["reserved_until"]) >= now)
	)


def get_captured_debt_obligations(captures, quantum, *, lock=False, include_related=True):
	"""Read captured obligations and, for reconnection, any subsequent operative adjustments to their invoices."""
	debt_names = sorted({item.debt_ledger_entry for item in captures if item.get("debt_ledger_entry")})
	if not debt_names:
		return {}
	debts = frappe.db.sql(
		"""
		SELECT * FROM `tabDebt Ledger Entry` WHERE name IN %s AND docstatus != 2 ORDER BY name
		""" + (" FOR UPDATE" if lock else ""),
		(tuple(debt_names),), as_dict=True,
	)
	obligations = {row.name: row for row in debts}
	if len(obligations) != len(debt_names):
		frappe.throw(_("A captured obligation is missing or cancelled."))
	if include_related:
		for bill in sorted({bill for row in list(obligations.values()) if (bill := get_operative_monthly_bill(row))}):
			for row in get_monthly_bill_obligations(bill, operative_only=True, for_update=lock):
				obligations[row.name] = row
	return obligations


def get_uncovered_reconnection_obligations(debt_id, allocations, quantum):
	ref = frappe.db.get_value(
		"Debt Ledger Entry", debt_id, ["reference_doctype", "reference_name"], as_dict=True,
	)
	if not ref or ref.reference_doctype != "Service Status Cycle":
		return None, []
	captures = frappe.get_all(
		"Service Status Cycle Obligation", filters={"parent": ref.reference_name},
		fields=["debt_ledger_entry"],
	)
	pending = get_captured_debt_obligations(captures, quantum)
	return ref.reference_name, [
		row for key, row in pending.items() if to_decimal(row.outstanding_amount, quantum) > allocations.get(key, 0)
	]


def validate_chronological_settlement(
	service_contract: str,
	entry_type: str,
	selected_dles: dict[str, Decimal],
	quantum: Decimal,
	*,
	for_update: bool = False,
) -> None:
	"""Enforce strict chronological order per concept, with the exception for active services."""
	blocker = _chronological_settlement_blocker(
		service_contract, entry_type, selected_dles, quantum, for_update=for_update
	)
	if blocker:
		frappe.throw(
			_("Settle older {0} obligation {1} ({2}) before paying a later one.").format(
				_(entry_type), blocker.name, blocker.billing_period or blocker.name
			)
		)


def _chronological_settlement_blocker(
	service_contract: str,
	entry_type: str,
	selected_dles: dict[str, Decimal],
	quantum: Decimal,
	*,
	for_update: bool,
) -> dict | None:
	if not selected_dles:
		return

	related = ("Monthly Fee", "Regularization Adjustment")
	concepts = related if entry_type in related else (entry_type,)
	index_hint = "FORCE INDEX (debt_contract_chronology)" if for_update else ""
	lock_clause = "FOR UPDATE" if for_update else ""
	pending = frappe.db.sql(
		f"""
		SELECT name, billing_period, due_date, creation, outstanding_amount, is_reserved, reserved_until,
		       entry_type, monthly_bill, is_independent_charge, reference_doctype, reference_name
		FROM `tabDebt Ledger Entry` {index_hint}
		WHERE service_contract = %s AND entry_type IN %s AND outstanding_amount > 0 AND docstatus != 2
		ORDER BY due_date, creation, name
		{lock_clause}
		""",
		(service_contract, concepts), as_dict=True,
	)
	if entry_type == "Monthly Fee":
		pending = [row for row in pending if get_operative_monthly_bill(row)]
	elif entry_type == "Regularization Adjustment":
		pending = sorted(
			(row for row in pending if not get_operative_monthly_bill(row)),
			key=lambda row: (
				period_sort_key(row.billing_period),
				getdate(row.due_date) if row.due_date else date.max,
				str(row.creation or ""),
				row.name,
			),
		)
	exempt_dle_ids = set()
	if entry_type == "Monthly Fee":
		exempt_dle_ids = _active_service_chronology_exemptions(service_contract, selected_dles, pending, quantum)

	first_unsettled = None
	now = local_now()
	for row in pending:
		outstanding = to_decimal(row.outstanding_amount, quantum)
		if outstanding < quantum or row.name in exempt_dle_ids:
			continue
		if has_live_reservation(row, now):
			continue
		selected = selected_dles.get(row.name)
		if selected is not None and first_unsettled:
			return first_unsettled
		if (selected is None or selected < outstanding) and first_unsettled is None:
			first_unsettled = row
	return None


def _active_service_chronology_exemptions(service_contract, selected, pending, quantum):
	active_services = set(frappe.get_all(
		"Contract Service", filters={"service_contract": service_contract, "status": "Active"}, pluck="name",
	))
	if not active_services:
		return set()
	captures = frappe.db.sql(
		"""
		SELECT ob.debt_ledger_entry
		FROM `tabService Status Cycle Obligation` ob
		JOIN `tabService Status Cycle` cycle ON cycle.name = ob.parent
		WHERE cycle.service_contract = %s AND cycle.docstatus = 1
		  AND cycle.status IN ('Suspension Executed', 'Pending Reconnection Payment', 'Reconnection Scheduled')
		""",
		(service_contract,), as_dict=True,
	)
	captured = set(get_captured_debt_obligations(captures, quantum))
	if not captured:
		return captured
	for row in pending:
		if row.name not in selected or row.name in captured:
			continue
		items = frappe.get_all(
			"Monthly Bill Item", filters={"parent": get_operative_monthly_bill(row)}, fields=["contract_service", "amount"],
		)
		if not items or any(
			item.contract_service in active_services and to_decimal(item.amount, quantum) > 0 for item in items
		):
			return captured
	return set()


def apply_dle_settlement(
	dle_name: str,
	*,
	paid_delta: Decimal | float | int = 0,
	advance_delta: Decimal | float | int = 0,
	refinanced_delta: Decimal | float | int = 0,
	waived_delta: Decimal | float | int = 0,
	adjustment_delta: Decimal | float | int = 0,
	trigger: dict | None = None,
	allow_reserved_regularization: bool = False,
) -> DebtLedgerEntry:
	"""Apply or reverse bounded settlement deltas on a Debt Ledger Entry under row lock."""
	if not dle_name:
		frappe.throw(_("Debt Ledger Entry name is required."))

	quantum, _prec = get_currency_quantum()
	doc = frappe.get_doc("Debt Ledger Entry", dle_name, for_update=True)
	if allow_reserved_regularization and (
		not trigger or trigger.get("doctype") != "Billing Regularization"
		or any((paid_delta, advance_delta, refinanced_delta))
	):
		frappe.throw(_("A reservation exception is only permitted for an authorized regularization."))
	if cint(doc.docstatus) == 2 or (cint(doc.is_reserved) and not allow_reserved_regularization):
		frappe.throw(_("Cancelled or reserved obligation {0} cannot be settled.").format(dle_name))
	deltas = dict(zip(
		_SETTLEMENT_FIELDS, (paid_delta, advance_delta, refinanced_delta, waived_delta, adjustment_delta),
	))
	for field, delta in deltas.items():
		doc.set(field, float(to_decimal(doc.get(field), quantum) + to_decimal(delta, quantum)))
	doc.flags._authorized_ledger_write = True
	if trigger:
		doc.flags._settlement_trigger = trigger
	doc.save(ignore_permissions=True)
	return doc


def reserve_dles_for_refinancing(
	dle_names: list[str] | tuple[str, ...] | set[str],
	refinancing_name: str,
	reserved_until,
) -> list[str]:
	"""Atomically reserve pending Debt Ledger Entries for a Pending Down Payment Debt Refinancing."""
	if not refinancing_name:
		frappe.throw(_("Debt Refinancing name is required to reserve obligations."))
	if not reserved_until:
		frappe.throw(_("Reservation expiration datetime is required."))

	ordered_names = sorted({n for n in (dle_names or []) if n})
	if not ordered_names:
		return []

	quantum, _prec = get_currency_quantum()
	until_dt = get_datetime(reserved_until)

	rows = frappe.db.sql(
		"""
		SELECT name, docstatus, outstanding_amount, is_reserved, reserved_by_refinancing
		FROM `tabDebt Ledger Entry`
		WHERE name IN %s
		ORDER BY name ASC
		FOR UPDATE
		""",
		(tuple(ordered_names),),
		as_dict=True,
	)
	found_by_name = {r.name: r for r in rows}
	if len(found_by_name) != len(ordered_names):
		missing = [n for n in ordered_names if n not in found_by_name]
		frappe.throw(_("Debt Ledger Entry not found: {0}.").format(", ".join(missing)))

	for name in ordered_names:
		row = found_by_name[name]
		if cint(row.docstatus) == 2:
			frappe.throw(_("Cancelled Debt Ledger Entry {0} cannot be reserved.").format(name))
		if to_decimal(row.outstanding_amount, quantum) < quantum:
			frappe.throw(_("Settled Debt Ledger Entry {0} cannot be reserved.").format(name))
		if cint(row.is_reserved) and row.reserved_by_refinancing != refinancing_name:
			frappe.throw(
				_("Debt Ledger Entry {0} is already reserved by {1}.").format(
					name, row.reserved_by_refinancing or _("another pending operation")
				)
			)

	for name in ordered_names:
		doc = frappe.get_doc("Debt Ledger Entry", name)
		doc.is_reserved = 1
		doc.reservation_type = "Debt Refinancing"
		doc.reserved_by_refinancing = refinancing_name
		doc.reserved_by_doctype = "Debt Refinancing"
		doc.reserved_by_name = refinancing_name
		doc.reserved_until = until_dt
		doc.flags._authorized_ledger_write = True
		doc.save(ignore_permissions=True)

	return ordered_names


def release_dles_reservation(refinancing_name: str) -> list[str]:
	"""Release all Debt Ledger Entry reservations held by refinancing_name under row locks."""
	if not refinancing_name:
		return []

	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabDebt Ledger Entry`
		WHERE reserved_by_refinancing = %s
		  AND is_reserved = 1
		ORDER BY name ASC
		FOR UPDATE
		""",
		(refinancing_name,),
		as_dict=True,
	)
	released: list[str] = []
	for row in rows:
		doc = frappe.get_doc("Debt Ledger Entry", row.name)
		doc.is_reserved = 0
		doc.reservation_type = None
		doc.reserved_by_refinancing = None
		doc.reserved_by_doctype = None
		doc.reserved_by_name = None
		doc.reserved_until = None
		doc.flags._authorized_ledger_write = True
		doc.save(ignore_permissions=True)
		released.append(row.name)
	return released


def reserve_dles_for_verification(
	dle_names: list[str] | tuple[str, ...] | set[str],
	reserved_by_doctype: str,
	reserved_by_name: str,
) -> list[str]:
	"""Atomically reserve pending Debt Ledger Entries while a non-cash Payment Receipt awaits verification."""
	if reserved_by_doctype not in ("Payment Receipt", "Payment Verification") or not reserved_by_name:
		frappe.throw(_("A valid Payment Receipt or Payment Verification is required to reserve obligations."))

	ordered_names = sorted({n for n in (dle_names or []) if n})
	if not ordered_names:
		return []

	quantum, _prec = get_currency_quantum()
	rows = frappe.db.sql(
		"""
		SELECT name, docstatus, outstanding_amount, is_reserved, reservation_type,
		       reserved_by_doctype, reserved_by_name, reserved_by_refinancing
		FROM `tabDebt Ledger Entry`
		WHERE name IN %s
		ORDER BY name ASC
		FOR UPDATE
		""",
		(tuple(ordered_names),),
		as_dict=True,
	)
	found_by_name = {r.name: r for r in rows}
	if len(found_by_name) != len(ordered_names):
		missing = [n for n in ordered_names if n not in found_by_name]
		frappe.throw(_("Debt Ledger Entry not found: {0}.").format(", ".join(missing)))

	for name in ordered_names:
		row = found_by_name[name]
		if cint(row.docstatus) == 2:
			frappe.throw(_("Cancelled Debt Ledger Entry {0} cannot be reserved.").format(name))
		if to_decimal(row.outstanding_amount, quantum) < quantum:
			frappe.throw(_("Settled Debt Ledger Entry {0} cannot be reserved.").format(name))
		if cint(row.is_reserved) and (
			row.reserved_by_doctype != reserved_by_doctype or row.reserved_by_name != reserved_by_name
		):
			holder = row.reserved_by_name or row.reserved_by_refinancing or _("another pending operation")
			frappe.throw(_("Debt Ledger Entry {0} is already reserved by {1}.").format(name, holder))

	for name in ordered_names:
		doc = frappe.get_doc("Debt Ledger Entry", name)
		doc.is_reserved = 1
		doc.reservation_type = "Payment Verification"
		doc.reserved_by_refinancing = None
		doc.reserved_by_doctype = reserved_by_doctype
		doc.reserved_by_name = reserved_by_name
		doc.reserved_until = None
		doc.flags._authorized_ledger_write = True
		doc.save(ignore_permissions=True)

	return ordered_names


def release_dles_verification_reservation(reserved_by_doctype: str, reserved_by_name: str) -> list[str]:
	"""Release all Debt Ledger Entry verification reservations held by the given receipt or verification."""
	if not reserved_by_doctype or not reserved_by_name:
		return []

	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabDebt Ledger Entry`
		WHERE reservation_type = 'Payment Verification'
		  AND reserved_by_doctype = %s
		  AND reserved_by_name = %s
		  AND is_reserved = 1
		ORDER BY name ASC
		FOR UPDATE
		""",
		(reserved_by_doctype, reserved_by_name),
		as_dict=True,
	)
	released: list[str] = []
	for row in rows:
		doc = frappe.get_doc("Debt Ledger Entry", row.name)
		doc.is_reserved = 0
		doc.reservation_type = None
		doc.reserved_by_refinancing = None
		doc.reserved_by_doctype = None
		doc.reserved_by_name = None
		doc.reserved_until = None
		doc.flags._authorized_ledger_write = True
		doc.save(ignore_permissions=True)
		released.append(row.name)
	return released


def get_pending_contract_verification_receipts(
	service_contract: str,
	*,
	exclude_receipt: str | None = None,
	for_update: bool = False,
) -> list[dict]:
	"""Return submitted Payment Receipts awaiting verification on the given Service Contract."""
	if not service_contract or not frappe.db.exists("DocType", "Payment Receipt"):
		return []
	if for_update:
		# Always acquire L2 Service Contract before locking L7 Payment Receipt rows.
		frappe.db.get_value("Service Contract", service_contract, "name", for_update=True)
	params: list[object] = [service_contract]
	exclude_sql = ""
	if exclude_receipt:
		exclude_sql = " AND name != %s"
		params.append(exclude_receipt)
	lock_sql = " FOR UPDATE" if for_update else ""
	return frappe.db.sql(
		f"""
		SELECT name, payment_date, total_to_pay, available_credit_applied, debt_refinancing
		FROM `tabPayment Receipt`
		WHERE service_contract = %s
		  AND docstatus = 1
		  AND status = 'Pending Verification'{exclude_sql}
		ORDER BY name ASC{lock_sql}
		""",
		tuple(params),
		as_dict=True,
	)


def has_pending_contract_payment_verification(
	service_contract: str,
	*,
	exclude_receipt: str | None = None,
	for_update: bool = False,
) -> bool:
	"""Return True when the contract has any submitted Payment Receipt pending verification."""
	return bool(
		get_pending_contract_verification_receipts(
			service_contract,
			exclude_receipt=exclude_receipt,
			for_update=for_update,
		)
	)


def assert_no_pending_contract_payment_verification(
	service_contract: str,
	*,
	exclude_receipt: str | None = None,
	operation_label: str | None = None,
	for_update: bool = False,
) -> None:
	"""Block operations on a Service Contract while a Payment Receipt is awaiting verification."""
	pending = get_pending_contract_verification_receipts(
		service_contract,
		exclude_receipt=exclude_receipt,
		for_update=for_update,
	)
	if not pending:
		return
	receipt_names = ", ".join(r.name for r in pending)
	if operation_label:
		frappe.throw(
			_(
				"Cannot execute {0} on Service Contract {1} while Payment Receipt {2} is pending verification."
			).format(operation_label, service_contract, receipt_names)
		)
	frappe.throw(
		_(
			"Service Contract {0} has Payment Receipt {1} pending verification. Resolve the pending verification first."
		).format(service_contract, receipt_names)
	)

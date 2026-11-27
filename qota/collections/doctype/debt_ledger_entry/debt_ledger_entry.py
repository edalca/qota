# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Authoritative single-source contractual obligation ledger in Collections."""

from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, flt, getdate, today

from qota.governance.contract_closure import get_currency_quantum, to_decimal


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
)

_PAYMENT_STATUS_DOCTYPES = (
	"Monthly Bill",
	"Connection Bill",
	"Service Charge",
	"Service Fine",
	"Service Reconnection",
	"Service Status Cycle",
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
			"Payment Difference",
			"Regularization Adjustment",
		]
		outstanding_amount: DF.Currency
		paid_amount: DF.Currency
		reference_doctype: DF.Link
		reference_name: DF.DynamicLink
		refinanced_amount: DF.Currency
		service_contract: DF.Link
		status: DF.Literal["Unpaid", "Partially Paid", "Paid"]
		waived_amount: DF.Currency
	# end: auto-generated types

	def before_validate(self) -> None:
		quantum, _prec = get_currency_quantum()
		if self.is_new():
			self.flags._prev_settled_dec = Decimal("0").quantize(quantum)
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
		self._reconcile_balances()

	def _validate_origin_and_immutability(self) -> None:
		if not self.service_contract:
			frappe.throw(_("Service Contract is required for Debt Ledger Entry."))
		if not self.reference_doctype or not self.reference_name:
			frappe.throw(_("Reference Doctype and Reference Name are required for Debt Ledger Entry."))

		if self.is_new():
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
			elif (prev_val or "") != (curr_val or ""):
				frappe.throw(_("Debt Ledger Entry field '{0}' is immutable.").format(field))

	def _validate_new_source(self):
		origins = {
			"Monthly Fee": [("Monthly Bill", "grand_total")],
			"Connection Fee": [("Connection Bill", "amount")],
			"Service Fine": [("Service Charge", "amount")],
			"Surcharge": [("Service Charge", "amount")],
			"Reconnection Fee": [("Service Status Cycle", "reconnection_final_amount")],
			"Refinancing Down Payment": [("Debt Refinancing", "down_payment")],
			"Refinancing Installment": [("Debt Refinancing", None)],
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

		identity = {
			"reference_doctype": doctype, "reference_name": self.reference_name,
			"entry_type": self.entry_type, "docstatus": ["!=", 2],
		}
		if amount_field:
			amount = source[amount_field]
		else:
			installments = frappe.get_all(
				"Amortization Schedule Item",
				filters={"parenttype": doctype, "parent": self.reference_name, "due_date": self.due_date},
				pluck="amount",
			)
			if len(installments) != 1:
				frappe.throw(_("The obligation must identify one scheduled installment by due date."))
			amount = installments[0]
			identity["due_date"] = self.due_date
		quantum, _precision = get_currency_quantum()
		if to_decimal(self.amount, quantum) != to_decimal(amount, quantum):
			frappe.throw(_("The obligation amount must equal its source amount."))
		if doctype == "Monthly Bill" and (source.billing_cycle or None) != (self.billing_cycle or None):
			frappe.throw(_("The obligation and its source must belong to the same billing cycle."))
		if frappe.db.get_value(self.doctype, identity, "name", for_update=True):
			frappe.throw(_("An obligation already exists for this source and charge."))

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

	def after_insert(self) -> None:
		self.apply_advance_payments()
		self._notify_status_cycles_if_settled()

	def on_update(self) -> None:
		self.sync_reference_document_status()
		self._notify_status_cycles_if_settled()

	def _notify_status_cycles_if_settled(self) -> None:
		quantum, _prec = get_currency_quantum()
		current_settled = sum(
			(to_decimal(self.get(f), quantum) for f in _SETTLEMENT_FIELDS),
			Decimal("0").quantize(quantum),
		)
		prev_settled = self.flags.get("_prev_settled_dec")
		if prev_settled is None:
			prev_settled = Decimal("0").quantize(quantum)
		delta = (current_settled - prev_settled).quantize(quantum)
		if delta >= quantum:
			from qota.governance.doctype.service_status_cycle.service_status_cycle import (
				handle_dle_settlement_for_status_cycles,
			)

			handle_dle_settlement_for_status_cycles(
				self.name,
				settled_delta=delta,
				trigger_info=self.flags.get("_settlement_trigger"),
			)
			self.flags._prev_settled_dec = current_settled

	def apply_advance_payments(self) -> None:
		"""Apply legacy period-matched Payment Receipt balances to this obligation."""
		if not self.billing_period or not self.service_contract or not self.entry_type:
			return

		quantum, _prec = get_currency_quantum()
		zero = Decimal("0").quantize(quantum)

		frappe.db.sql(
			"SELECT name FROM `tabDebt Ledger Entry` WHERE name = %s FOR UPDATE",
			(self.name,),
		)

		advances = frappe.db.sql(
			"""
			SELECT item.name, item.balance, item.amount, item.parent
			FROM `tabPayment Receipt Item` item
			INNER JOIN `tabPayment Receipt` parent ON parent.name = item.parent
			WHERE parent.service_contract = %s
			  AND item.billing_period = %s
			  AND item.payment_concept = %s
			  AND parent.docstatus = 1
			  AND item.balance > 0
			ORDER BY parent.payment_date ASC, item.idx ASC
			FOR UPDATE
			""",
			(self.service_contract, self.billing_period, self.entry_type),
			as_dict=True,
		)

		if not advances:
			return

		applied = False
		touched_receipts = set()
		for adv_item in advances:
			needed = to_decimal(self.outstanding_amount, quantum)
			if needed < quantum:
				break

			available = to_decimal(adv_item.balance, quantum)
			if available < quantum:
				continue

			to_apply = min(available, needed)
			if to_apply < quantum:
				continue

			new_adv = to_decimal(self.advance_applied_amount, quantum) + to_apply
			self.advance_applied_amount = float(new_adv)
			self._reconcile_balances()
			applied = True

			frappe.db.set_value(
				"Payment Receipt Item",
				adv_item.name,
				{
					"balance": float((available - to_apply).quantize(quantum)),
					"debt_ledger_entry": self.name,
				},
			)
			touched_receipts.add(adv_item.parent)

		if not applied:
			return

		self.db_update()
		self.sync_reference_document_status()
		from qota.billing.doctype.payment_receipt.payment_receipt import refresh_receipt_unallocated

		for receipt_name in touched_receipts:
			refresh_receipt_unallocated(receipt_name)

	def sync_reference_document_status(self) -> None:
		"""Derive the source payment status from its obligation and preserve technical execution."""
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


def clear_and_delete_debt(reference_doctype: str, reference_name: str) -> None:
	"""Validate zero settlements under lock and delete linked Debt Ledger Entry rows."""
	if not reference_doctype or not reference_name:
		return

	quantum, _prec = get_currency_quantum()
	debts = frappe.db.sql(
		"""
		SELECT
			name, amount, paid_amount, advance_applied_amount,
			refinanced_amount, waived_amount, adjustment_credit_amount
		FROM `tabDebt Ledger Entry`
		WHERE reference_doctype = %s
		  AND reference_name = %s
		ORDER BY name ASC
		FOR UPDATE
		""",
		(reference_doctype, reference_name),
		as_dict=True,
	)

	if not debts:
		return

	for debt in debts:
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
	reference_date: str | None = None,
	skip_duplicate_check: bool = False,
	billing_cycle: str | None = None,
) -> DebtLedgerEntry:
	"""Create an authoritative Debt Ledger Entry under Service Contract lock with origin enforcement."""
	if not ref_dt or not ref_dn:
		frappe.throw(_("Reference Doctype and Reference Name are required to create a Debt Ledger Entry."))

	quantum, _prec = get_currency_quantum()
	amount_dec = to_decimal(amount, quantum)
	if amount_dec < quantum:
		frappe.throw(_("Amount must be greater than zero to create a Debt Ledger Entry."))

	locked_contract = frappe.db.sql(
		"SELECT name FROM `tabService Contract` WHERE name = %s FOR UPDATE",
		(contract_name,),
	)
	if not locked_contract:
		frappe.throw(_("Service Contract {0} does not exist.").format(contract_name))

	if fiscal_month and fiscal_year:
		m = int(fiscal_month)
		y = int(fiscal_year)
	else:
		current_date = getdate(today())
		m = current_date.month
		y = current_date.year

	billing_period = f"{m:02d}-{y}"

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
	settings = frappe.get_single("Billing Settings")
	if entry_type == "Connection Fee":
		days_to_add = int(settings.connection_debt_deadline_days or 30)
	elif entry_type == "Monthly Fee":
		days_to_add = int(settings.days_until_due or 15)
	elif entry_type in (
		"Late Fee",
		"Reconnection Fee",
		"Service Fine",
		"Surcharge",
		"Refinancing Down Payment",
		"Refinancing Installment",
	):
		days_to_add = 0
	else:
		days_to_add = int(settings.grace_period or 0)

	anchor = reference_date or today()
	calculated_due_date = add_days(anchor, days_to_add)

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
		}
	)
	debt.flags._authorized_ledger_write = True
	debt.insert(ignore_permissions=True)
	return debt

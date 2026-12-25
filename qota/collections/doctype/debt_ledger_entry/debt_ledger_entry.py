# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Authoritative single-source contractual obligation ledger in Collections."""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from decimal import Decimal

import frappe
from frappe import _
from frappe.query_builder import Case
from frappe.query_builder.functions import Coalesce, Count, Sum
from frappe.model.document import Document
from frappe.utils import add_days, cint, get_datetime, getdate

from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import consume_advance_fifo
from qota.common.home import can_read_fields
from qota.common.dates import format_period_mm_yyyy, local_now, local_today
from qota.common.events import queue_domain_event
from qota.common.money import to_decimal
from qota.common.transactions import block_document_rename
from qota.service_management.doctype.contract_service.contract_service import (
	get_active_contract_service_names,
)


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
	"historical_source",
	"monthly_bill",
	"is_independent_charge",
	"regularization_charge_key",
	"regularization_voided",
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

	def load_from_db(self):
		if self.flags.for_update and self.name:
			_lock_debt_sources(self.name)
		return super().load_from_db()

	def check_if_latest(self):
		if not self.is_new():
			_lock_debt_sources(self)
		return super().check_if_latest()

	def before_validate(self) -> None:
		quantum, _prec = get_currency_quantum()
		if self.is_new():
			self.flags._prev_settled_dec = Decimal("0").quantize(quantum)
			if not self.billing_period and self.entry_type != "Historical Debt":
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

		if self.entry_type == "Historical Debt":
			if self.due_date or self.billing_cycle or self.billing_period or self.scheduled_date or self.covered_services_json:
				frappe.throw(_("Historical debt cannot have a billing period or due date."))
			self.historical_source = self.reference_name
		elif self.historical_source:
			frappe.throw(_("Invalid historical debt source."))
		if self.is_new():
			if self.entry_type != "Historical Debt" and (not self.billing_period or not _PERIOD_PATTERN.match((self.billing_period or "").strip())):
				frappe.throw(_("Debt Ledger Entry Period must follow MM-YYYY format."))
			self._validate_new_source()
			return

		previous = frappe.get_doc("Debt Ledger Entry", self.name)
		if cint(previous.docstatus) == 2:
			frappe.throw(
				_("Cancelled Debt Ledger Entry {0} is immutable and cannot be modified or reopened.").format(self.name)
			)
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
			"Historical Debt": [("Historical Debt Balance", "total_amount")],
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
		if cint(self.docstatus) == 2:
			self.outstanding_amount = 0.0
			self.status = "Cancelled"
			return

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
		self.apply_advance_payments(notify=False)

	def on_update(self) -> None:
		before = self.get_doc_before_save()
		fields = ("docstatus", "status", "amount", "outstanding_amount", *_SETTLEMENT_FIELDS)
		if before and all(self.get(field) == before.get(field) for field in fields):
			return
		self.notify_debt_effect()

	def notify_debt_effect(self) -> None:
		self._record_settlement_delta()
		self.run_method("on_debt_effect")

	def apply_advance_payments(self, *, notify: bool = True) -> None:
		"""Apply existing FIFO funds to an eligible Monthly Bill obligation."""
		if self.entry_type != "Monthly Fee" or self.reference_doctype != "Monthly Bill":
			return
		if not frappe.db.exists("DocType", "Advance Ledger Entry"):
			return

		quantum, _prec = get_currency_quantum()

		# Canonical lock order: Service Contract (L2) -> L4a Sources -> Debt Ledger Entry (L4b) -> Advance Ledger Entry (L5)
		status = frappe.db.get_value("Service Contract", self.service_contract, "status", for_update=True)
		if not status or status in ("Closed", "Cancelled"):
			return
		_lock_debt_sources(self)
		locked_row = frappe.db.sql(
			"""
			SELECT docstatus, is_reserved, outstanding_amount, advance_applied_amount, restricted_settled_amount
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

		zero = Decimal("0").quantize(quantum)
		applied_total = sum((c["amount"] for c in consumptions), zero).quantize(quantum)
		if applied_total < quantum:
			return
		restricted_applied = sum(
			(c["amount"] for c in consumptions if cint(c.get("cash_refund_prohibited"))),
			zero,
		).quantize(quantum)

		self.run_method("before_automatic_advance_settlement")
		new_adv = (to_decimal(locked_row[0].advance_applied_amount, quantum) + applied_total).quantize(quantum)
		self.advance_applied_amount = float(new_adv)
		if restricted_applied >= quantum:
			new_rest = (
				to_decimal(locked_row[0].get("restricted_settled_amount"), quantum) + restricted_applied
			).quantize(quantum)
			self.restricted_settled_amount = float(new_rest)
		_append_settlement_fact(
			self,
			event_date=local_today(),
			amount=applied_total,
			kind="advance",
			trigger_doctype="Advance Ledger Entry",
			trigger_name=consumptions[0]["debit_entry"],
			quantum=quantum,
		)
		self._reconcile_balances()
		self.db_update()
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

		if notify:
			self.notify_debt_effect()

	def on_trash(self) -> None:
		frappe.throw(
			_("Debt Ledger Entries cannot be deleted. Cancel the source document if permitted."),
			frappe.PermissionError,
		)

	def before_rename(self, old=None, new=None, merge=False) -> None:
		block_document_rename(self, old, new, merge=merge)

	def before_cancel(self) -> None:
		frappe.throw(
			_("Debt Ledger Entries cannot be cancelled manually. This creates accounting inconsistencies."),
			frappe.PermissionError,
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


_L4A_SOURCE_ORDER: tuple[str, ...] = (
	"Billing Regularization",
	"Monthly Bill",
	"Connection Bill",
	"Service Charge",
	"Service Fine",
	"Service Reconnection",
	"Service Status Cycle",
	"Historical Debt Balance",
)


def _lock_debt_sources(debt_or_name) -> None:
	"""Pre-lock canonical L4a source headers before locking Debt Ledger Entry (`L4b`)."""
	if isinstance(debt_or_name, str):
		reference = frappe.db.get_value(
			"Debt Ledger Entry",
			debt_or_name,
			["entry_type", "reference_doctype", "reference_name", "monthly_bill", "is_independent_charge"],
			as_dict=True,
		)
	else:
		reference = debt_or_name
	if not reference:
		return
	targets_by_dt: dict[str, set[str]] = {}
	for bill in get_operative_monthly_bills(reference):
		if bill:
			targets_by_dt.setdefault("Monthly Bill", set()).add(bill)
	ref_dt = reference.get("reference_doctype")
	ref_nm = reference.get("reference_name")
	if ref_dt in _L4A_SOURCE_ORDER and ref_nm:
		targets_by_dt.setdefault(ref_dt, set()).add(ref_nm)
	for dt in _L4A_SOURCE_ORDER:
		names = sorted(targets_by_dt.get(dt) or ())
		for nm in names:
			if frappe.db.exists("DocType", dt):
				frappe.db.get_value(dt, nm, "name", for_update=True)


def _lock_monthly_source(debt_name):
	_lock_debt_sources(debt_name)


def lock_contract_obligations_and_sources(service_contract: str | None) -> None:
	"""Pre-lock canonical L2 (Service Contract) -> L4a (Sources) -> L4b (Debt Ledger Entries) for a contract."""
	clean_sc = (service_contract or "").strip()
	if not clean_sc:
		return
	frappe.db.get_value("Service Contract", clean_sc, "name", for_update=True)
	rows = frappe.db.get_all(
		"Debt Ledger Entry",
		filters={"service_contract": clean_sc, "docstatus": ["!=", 2]},
		fields=["name", "entry_type", "reference_doctype", "reference_name", "monthly_bill", "is_independent_charge"],
		order_by="name asc",
	)
	targets_by_dt: dict[str, set[str]] = {}
	for row in rows:
		for bill in get_operative_monthly_bills(row):
			if bill:
				targets_by_dt.setdefault("Monthly Bill", set()).add(bill)
		ref_dt = row.get("reference_doctype")
		ref_nm = row.get("reference_name")
		if ref_dt in _L4A_SOURCE_ORDER and ref_nm:
			targets_by_dt.setdefault(ref_dt, set()).add(ref_nm)
	for dt in _L4A_SOURCE_ORDER:
		for nm in sorted(targets_by_dt.get(dt) or ()):
			if frappe.db.exists("DocType", dt):
				frappe.db.get_value(dt, nm, "name", for_update=True)
	# Compare the discovery snapshot with a current locked read, including phantoms.
	current = frappe.db.sql(
		"""SELECT name, entry_type, reference_doctype, reference_name, monthly_bill, is_independent_charge
		   FROM `tabDebt Ledger Entry` FORCE INDEX (debt_contract_chronology)
		   WHERE service_contract = %s AND docstatus != 2 ORDER BY name FOR UPDATE""",
		(clean_sc,), as_dict=True,
	)
	if list(current) != list(rows):
		frappe.throw(_("Execution capability source state has changed."))


def get_monthly_bill_obligations(monthly_bill, *, operative_only=False, for_update=False) -> list[dict]:
	"""Read original and adjusting obligations associated with a Monthly Bill."""
	if not monthly_bill:
		return []
	if for_update:
		frappe.db.get_value("Monthly Bill", monthly_bill, "name", for_update=True)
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


def get_monthly_bill_obligations_batch(monthly_bills: list[str], *, operative_only: bool = False) -> dict[str, list[dict]]:
	"""Batch-read original and adjusting obligations grouped by operative Monthly Bill."""
	bills = sorted({b for b in (monthly_bills or []) if b})
	if not bills:
		return {}
	independent_filter = "AND COALESCE(is_independent_charge, 0) = 0" if operative_only else ""
	rows = frappe.db.sql(
		f"""
		SELECT * FROM `tabDebt Ledger Entry`
		WHERE docstatus != 2 AND (
			(entry_type = 'Monthly Fee' AND reference_doctype = 'Monthly Bill' AND reference_name IN %(bills)s)
			OR (entry_type = 'Regularization Adjustment' AND monthly_bill IN %(bills)s {independent_filter})
		)
		ORDER BY (entry_type != 'Monthly Fee'), due_date, creation, name
		""",
		{"bills": tuple(bills)},
		as_dict=True,
	)
	grouped: dict[str, list[dict]] = {b: [] for b in bills}
	for row in rows:
		bill_key = (
			row.reference_name
			if row.entry_type == "Monthly Fee" and row.reference_doctype == "Monthly Bill"
			else row.monthly_bill
		)
		if bill_key in grouped:
			grouped[bill_key].append(row)
	return grouped


def _parse_json_list(raw: str | None) -> list:
	try:
		data = json.loads(raw or "[]")
	except (TypeError, ValueError):
		return []
	return data if isinstance(data, list) else []


def _append_settlement_fact(
	doc,
	*,
	event_date,
	amount: Decimal,
	kind: str,
	trigger_doctype: str | None,
	trigger_name: str | None,
	quantum: Decimal,
) -> None:
	if amount < quantum:
		return
	facts = _parse_json_list(getattr(doc, "settlement_facts_json", None))
	facts.append(
		{
			"date": str(getdate(event_date or local_today())),
			"amount": str(amount),
			"kind": kind,
			"trigger_doctype": trigger_doctype or "",
			"trigger_name": trigger_name or "",
		}
	)
	doc.settlement_facts_json = json.dumps(facts)


def _reverse_settlement_fact(
	doc,
	*,
	amount: Decimal,
	kind: str,
	trigger_doctype: str | None,
	trigger_name: str | None,
	quantum: Decimal,
) -> None:
	if amount < quantum:
		return
	facts = _parse_json_list(getattr(doc, "settlement_facts_json", None))
	if not facts:
		return
	remaining = amount
	kept: list[dict] = []
	# Match in reverse chronological order for the same kind (and trigger if provided)
	for fact in reversed(facts):
		if remaining >= quantum and fact.get("kind") == kind:
			same_trigger = (
				not trigger_name
				or fact.get("trigger_name") == trigger_name
				or not fact.get("trigger_name")
			)
			if same_trigger:
				f_amt = to_decimal(fact.get("amount"), quantum)
				if f_amt <= remaining:
					remaining = (remaining - f_amt).quantize(quantum)
					continue
				new_amt = (f_amt - remaining).quantize(quantum)
				remaining = Decimal("0").quantize(quantum)
				updated = dict(fact)
				updated["amount"] = str(new_amt)
				kept.append(updated)
				continue
		kept.append(fact)
	kept.reverse()
	doc.settlement_facts_json = json.dumps(kept)


def get_chronological_settlements(dle_name: str, quantum: Decimal) -> list[tuple[date, Decimal]]:
	"""Return chronological (effective_date, settled_amount) facts for one obligation."""
	if not dle_name:
		return []
	row = frappe.db.get_value(
		"Debt Ledger Entry", dle_name, ["name", "settlement_facts_json"], as_dict=True,
	)
	return get_chronological_settlements_batch([row], quantum).get(dle_name, []) if row else []


def get_chronological_settlements_batch(debts, quantum: Decimal) -> dict[str, list[tuple[date, Decimal]]]:
	"""Read legacy settlement evidence in two bounded queries for obligations without facts."""
	events = {row.name: [] for row in debts}
	legacy_names = []
	for row in debts:
		facts = _parse_json_list(row.settlement_facts_json)
		if not facts:
			legacy_names.append(row.name)
			continue
		for fact in facts:
			amount = to_decimal(fact.get("amount"), quantum)
			if fact.get("date") and amount >= quantum:
				events[row.name].append((getdate(fact["date"]), amount))
	if legacy_names:
		receipt_rows = frappe.db.sql(
			"""
			SELECT pri.debt_ledger_entry, DATE(pr.payment_date) AS event_date, pri.amount, pri.balance,
			       pri.cash_portion, pri.advance_portion, pri.available_credit_portion
			FROM `tabPayment Receipt Item` pri
			INNER JOIN `tabPayment Receipt` pr ON pr.name = pri.parent
			WHERE pr.docstatus = 1 AND pr.status = 'Paid' AND pri.debt_ledger_entry IN %s AND pri.amount > 0
			""",
			(tuple(legacy_names),), as_dict=True,
		)
		for row in receipt_rows:
			amount = to_decimal(row.cash_portion, quantum)
			if amount == 0 and not row.available_credit_portion and to_decimal(row.advance_portion, quantum) == 0:
				amount = to_decimal(row.amount, quantum) - to_decimal(row.balance, quantum)
			if amount >= quantum:
				events[row.debt_ledger_entry].append((getdate(row.event_date), amount))
		if frappe.db.exists("DocType", "Advance Ledger Entry"):
			advance_rows = frappe.db.sql(
				"""
				SELECT debt_ledger_entry, posting_date AS event_date, amount
				FROM `tabAdvance Ledger Entry`
				WHERE debt_ledger_entry IN %s AND entry_kind = 'Debit'
				  AND movement_type IN ('Automatic Application', 'Manual Application', 'Credit Application')
				  AND is_reversed = 0 AND amount > 0
				""",
				(tuple(legacy_names),), as_dict=True,
			)
			for row in advance_rows:
				amount = to_decimal(row.amount, quantum)
				if amount >= quantum:
					events[row.debt_ledger_entry].append((getdate(row.event_date), amount))
	for debt_events in events.values():
		debt_events.sort(key=lambda item: item[0])
	return events


def record_cycle_capture(dle_names: list[str] | tuple[str, ...] | set[str], cycle_name: str) -> None:
	"""Record an active executed Service Status Cycle capture on each captured Debt Ledger Entry."""
	ordered = sorted({n for n in (dle_names or []) if n})
	if not ordered or not cycle_name:
		return
	rows = frappe.db.sql(
		"""
		SELECT name, captured_by_cycles_json
		FROM `tabDebt Ledger Entry`
		WHERE name IN %s
		ORDER BY name ASC
		FOR UPDATE
		""",
		(tuple(ordered),),
		as_dict=True,
	)
	for row in rows:
		cycles = _parse_json_list(row.captured_by_cycles_json)
		if cycle_name not in cycles:
			cycles.append(cycle_name)
			cycles.sort()
			frappe.db.set_value(
				"Debt Ledger Entry",
				row.name,
				"captured_by_cycles_json",
				json.dumps(cycles),
				update_modified=False,
			)


def release_cycle_capture(dle_names: list[str] | tuple[str, ...] | set[str], cycle_name: str) -> None:
	"""Remove a completed or closed Service Status Cycle capture from Debt Ledger Entries."""
	ordered = sorted({n for n in (dle_names or []) if n})
	if not ordered or not cycle_name:
		return
	rows = frappe.db.sql(
		"""
		SELECT name, captured_by_cycles_json
		FROM `tabDebt Ledger Entry`
		WHERE name IN %s
		ORDER BY name ASC
		FOR UPDATE
		""",
		(tuple(ordered),),
		as_dict=True,
	)
	for row in rows:
		cycles = [c for c in _parse_json_list(row.captured_by_cycles_json) if c != cycle_name]
		frappe.db.set_value(
			"Debt Ledger Entry",
			row.name,
			"captured_by_cycles_json",
			json.dumps(cycles) if cycles else None,
			update_modified=False,
		)


def _void_dle_row_causally(
	debt_name: str,
	*,
	voided_by_doctype: str,
	voided_by_name: str,
	void_reason: str,
	is_regularization: bool = False,
) -> str:
	"""Causally void one unsettled, unreserved Debt Ledger Entry via bounded single-row conditional SQL.

	Preserves historical identity, original amount, references, and Payment Receipt Item links
	without physically deleting the obligation.
	"""
	if not debt_name:
		frappe.throw(_("Debt Ledger Entry name is required for causal void."))

	_lock_monthly_source(debt_name)
	quantum, _prec = get_currency_quantum()
	rows = frappe.db.sql(
		"""
		SELECT name, docstatus, status, amount, paid_amount, advance_applied_amount,
		       refinanced_amount, waived_amount, adjustment_credit_amount, outstanding_amount,
		       is_reserved, reserved_by_refinancing, reserved_by_name,
		       entry_type, reference_doctype, reference_name, monthly_bill, is_independent_charge,
		       regularization_voided, voided_by_doctype, voided_by_name
		FROM `tabDebt Ledger Entry`
		WHERE name = %s
		FOR UPDATE
		""",
		(debt_name,),
		as_dict=True,
	)
	if not rows:
		frappe.throw(_("Debt Ledger Entry {0} does not exist.").format(debt_name))
	debt = rows[0]

	if cint(debt.docstatus) == 2:
		existing_dt = (debt.voided_by_doctype or "").strip()
		existing_dn = (debt.voided_by_name or "").strip()
		if (
			(existing_dt == voided_by_doctype and existing_dn == voided_by_name)
			or (not existing_dt and not existing_dn and is_regularization and cint(debt.regularization_voided) == 1)
		):
			return debt.name
		frappe.throw(
			_("Debt Ledger Entry {0} was already voided by {1} {2}.").format(
				debt.name, existing_dt or _("another operation"), existing_dn
			)
		)

	if cint(debt.is_reserved):
		holder = debt.reserved_by_refinancing or debt.reserved_by_name or _("another pending operation")
		frappe.throw(
			_("Cannot cancel because obligation {0} is currently reserved by {1}.").format(debt.name, holder)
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

	from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import validate_debt_void

	validate_debt_void(debt)
	frappe.get_doc("Debt Ledger Entry", debt.name, for_update=True).run_method("validate_debt_void")

	now_ts = local_now()
	clean_reason = " ".join((void_reason or "").split()) or _("Voided by {0} {1}").format(
		voided_by_doctype, voided_by_name
	)
	reg_flag = 1 if is_regularization else cint(debt.regularization_voided)

	frappe.db.sql(
		"""
		UPDATE `tabDebt Ledger Entry`
		SET docstatus = 2,
		    status = 'Cancelled',
		    outstanding_amount = 0,
		    regularization_voided = %s,
		    void_reason = %s,
		    voided_by_doctype = %s,
		    voided_by_name = %s,
		    voided_at = %s,
		    modified = %s,
		    modified_by = %s
		WHERE name = %s
		  AND docstatus != 2
		  AND COALESCE(is_reserved, 0) = 0
		  AND COALESCE(paid_amount, 0) = 0
		  AND COALESCE(advance_applied_amount, 0) = 0
		  AND COALESCE(refinanced_amount, 0) = 0
		  AND COALESCE(waived_amount, 0) = 0
		  AND COALESCE(adjustment_credit_amount, 0) = 0
		""",
		(
			reg_flag,
			clean_reason,
			voided_by_doctype,
			voided_by_name,
			now_ts,
			now_ts,
			frappe.session.user,
			debt.name,
		),
	)
	affected = cint(frappe.db.sql("SELECT ROW_COUNT()")[0][0])
	if affected != 1:
		frappe.throw(
			_("Obligation {0} could not be causally voided due to concurrent settlement or reservation.").format(
				debt.name
			)
		)

	frappe.get_doc("Debt Ledger Entry", debt.name, for_update=True).notify_debt_effect()
	return debt.name


def _authorize_void(owner, doctype, name, debt, receipt=None):
	from qota.common.transactions import assert_execution_capability, canonical_payload_digest

	if not owner or owner.doctype != doctype or owner.name != name:
		raise frappe.PermissionError
	cap = assert_execution_capability(owner, action="void", operation="void_obligation", start=True, consume=True)
	if cap.payload_digest != canonical_payload_digest((debt, receipt)):
		raise frappe.PermissionError


def void_unsettled_debt_for_regularization(
	debt_name: str,
	*,
	regularization_name: str | None = None,
	owner=None,
	void_reason: str | None = None,
) -> str:
	"""Causally void an unsettled obligation during Billing Regularization while preserving history."""
	_authorize_void(owner, "Billing Regularization", regularization_name, debt_name)
	return _void_dle_row_causally(
		debt_name,
		voided_by_doctype="Billing Regularization",
		voided_by_name=regularization_name or debt_name,
		void_reason=void_reason or _("Reversed by Billing Regularization"),
		is_regularization=True,
	)


def void_unsettled_debt_for_source(
	reference_doctype: str,
	reference_name: str,
	*,
	void_reason: str | None = None,
) -> list[str]:
	"""Validate zero settlements/reservations under lock and causally void linked Debt Ledger Entries."""
	if reference_doctype not in {
		"Monthly Bill", "Connection Bill", "Service Charge", "Service Fine",
		"Service Reconnection", "Payment Receipt Adjustment", "Historical Debt Balance",
	} or not reference_name or frappe.db.get_value(
		reference_doctype, reference_name, "docstatus", for_update=True
	) != 2:
		frappe.throw(_("Execution capability source state has changed."))

	debts = frappe.db.sql(
		"""
		SELECT name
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
		return []

	reason = void_reason or _("Source document {0} {1} cancelled").format(reference_doctype, reference_name)
	voided: list[str] = []
	for debt in debts:
		voided.append(
			_void_dle_row_causally(
				debt.name,
				voided_by_doctype=reference_doctype,
				voided_by_name=reference_name,
				void_reason=reason,
				is_regularization=False,
			)
		)
	return voided


def void_unsettled_debt_for_refinancing_reversal(
	dle_name: str,
	*,
	refinancing_name: str,
	payment_receipt_name: str,
	owner=None,
	void_reason: str | None = None,
) -> str:
	"""Causally void a refinancing obligation generated by a reversed Payment Receipt operation."""
	reason = void_reason or _("Reversed refinancing operation from Payment Receipt {0}").format(
		payment_receipt_name
	)
	_authorize_void(owner, "Debt Refinancing", refinancing_name, dle_name, payment_receipt_name)
	if frappe.db.get_value("Payment Receipt", payment_receipt_name, "docstatus", for_update=True) != 2:
		raise frappe.PermissionError
	return _void_dle_row_causally(
		dle_name,
		voided_by_doctype="Debt Refinancing",
		voided_by_name=refinancing_name,
		void_reason=reason,
		is_regularization=False,
	)


def reapply_historical_released_advances(
	dle_name: str,
	lot_limits: dict[str, Decimal],
) -> Decimal:
	"""Patch-only bounded FIFO advance reapplication respecting historical per-lot caps."""
	if not frappe.flags.get("in_patch"):
		frappe.throw(
			_("Bounded historical advance reapplication is only permitted during migration patches."),
			frappe.PermissionError,
		)
	if not dle_name or not lot_limits:
		return Decimal("0")

	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)
	debt = frappe.get_doc("Debt Ledger Entry", dle_name, for_update=True)
	if (
		cint(debt.docstatus) == 2
		or cint(debt.is_reserved)
		or debt.entry_type != "Monthly Fee"
		or debt.reference_doctype != "Monthly Bill"
	):
		return zero

	needed = to_decimal(debt.outstanding_amount, quantum)
	if needed < quantum or _chronological_settlement_blocker(
		debt.service_contract, debt.entry_type, {debt.name: needed}, quantum, for_update=True
	):
		return zero

	consumptions = consume_advance_fifo(
		debt.service_contract,
		needed,
		movement_type="Automatic Application",
		reference_doctype="Debt Ledger Entry",
		reference_name=debt.name,
		concept=debt.entry_type,
		debt_ledger_entry=debt.name,
		reason=_("Historical bounded FIFO advance reapplication to {0}").format(debt.name),
		allow_partial=True,
		fifo_lot_limits=lot_limits,
	)
	if not consumptions:
		return zero

	applied_total = sum((c["amount"] for c in consumptions), zero).quantize(quantum)
	if applied_total < quantum:
		return zero

	debt.advance_applied_amount = float(
		(to_decimal(debt.advance_applied_amount, quantum) + applied_total).quantize(quantum)
	)
	restricted = sum(
		(c["amount"] for c in consumptions if cint(c.get("cash_refund_prohibited"))), zero
	)
	if restricted:
		debt.restricted_settled_amount = float(to_decimal(debt.restricted_settled_amount, quantum) + restricted)
	_append_settlement_fact(
		debt,
		event_date=local_today(),
		amount=applied_total,
		kind="advance",
		trigger_doctype="Advance Ledger Entry",
		trigger_name=consumptions[0]["debit_entry"],
		quantum=quantum,
	)
	debt._reconcile_balances()
	debt.db_update()
	debt.notify_debt_effect()
	return applied_total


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
	covered_services: list[str] | tuple[str, ...] | set[str] | None = None,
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

	if entry_type == "Historical Debt":
		if due_date or fiscal_year or fiscal_month:
			frappe.throw(_("Historical debt cannot have a billing period or due date."))
		billing_period = calculated_due_date = None
	elif due_date is not None:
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

	norm_covered = sorted({str(cs) for cs in (covered_services or []) if cs})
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
			"covered_services_json": json.dumps(norm_covered) if norm_covered else None,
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


def get_visible_obligation_balances(captures: dict[str, list[str]]) -> dict[str, dict[str, Decimal]]:
	"""Expand visible captures to their operative invoice group, keeping each debt identity once."""
	names = {name for group in captures.values() for name in group}
	fields = [
		"name", "entry_type", "reference_doctype", "reference_name", "monthly_bill",
		"is_independent_charge", "outstanding_amount",
	]
	if not names or not can_read_fields("Debt Ledger Entry", fields):
		return {}

	def visible_debts(keys):
		return frappe.get_list(
			"Debt Ledger Entry", fields=fields,
			filters={"name": ["in", sorted(keys)], "docstatus": ["!=", 2]}, order_by=None,
		)

	debts = {row.name: row for row in visible_debts(names)}
	bills = {name: get_operative_monthly_bill(row) for name, row in debts.items()}
	related = get_monthly_bill_obligations_batch(list(set(bills.values()) - {None}), operative_only=True)
	extra = {row.name for group in related.values() for row in group} - names
	if extra:
		debts.update({row.name: row for row in visible_debts(extra)})
	quantum, _precision = get_currency_quantum()
	result = {}
	for key, group in captures.items():
		expanded = set(group)
		for name in group:
			expanded.update(row.name for row in related.get(bills.get(name), ()))
		result[key] = {
			name: to_decimal(debts[name].outstanding_amount, quantum)
			for name in expanded if name in debts
		}
	return result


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
		       entry_type, monthly_bill, is_independent_charge, reference_doctype, reference_name,
		       covered_services_json, captured_by_cycles_json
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
	active_services = get_active_contract_service_names(service_contract)
	if not active_services:
		return set()

	captured: set[str] = set()
	for row in pending:
		if _parse_json_list(row.get("captured_by_cycles_json")):
			captured.add(row.name)
	# Expand captured set with operative related obligations on the same Monthly Bill
	if captured:
		captured_bills = {
			bill for row in pending if row.name in captured and (bill := get_operative_monthly_bill(row))
		}
		for row in pending:
			if (bill := get_operative_monthly_bill(row)) and bill in captured_bills:
				captured.add(row.name)
	if not captured:
		return captured
	for row in pending:
		if row.name not in selected or row.name in captured:
			continue
		covered = _parse_json_list(row.get("covered_services_json"))
		if covered:
			if any(cs in active_services for cs in covered):
				return captured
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
	restricted_delta: Decimal | float | int = 0,
	trigger: dict | None = None,
	allow_reserved_regularization: bool = False,
	effective_date: date | str | None = None,
) -> DebtLedgerEntry:
	"""Apply or reverse bounded settlement deltas on a Debt Ledger Entry under row lock."""
	if not dle_name:
		frappe.throw(_("Debt Ledger Entry name is required."))

	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)
	_lock_debt_sources(dle_name)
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
	if restricted_delta:
		cur_rest = to_decimal(doc.get("restricted_settled_amount"), quantum)
		new_rest = max(zero, (cur_rest + to_decimal(restricted_delta, quantum)).quantize(quantum))
		max_cash_adv = (
			to_decimal(doc.get("paid_amount"), quantum) + to_decimal(doc.get("advance_applied_amount"), quantum)
		).quantize(quantum)
		doc.restricted_settled_amount = float(min(new_rest, max_cash_adv))

	trig_dt = trigger.get("doctype") if isinstance(trigger, dict) else None
	trig_dn = trigger.get("name") if isinstance(trigger, dict) else None
	ev_dt = effective_date or (trigger.get("effective_date") if isinstance(trigger, dict) else None) or local_today()
	paid_dec = to_decimal(paid_delta, quantum)
	adv_dec = to_decimal(advance_delta, quantum)
	if paid_dec > zero:
		_append_settlement_fact(
			doc, event_date=ev_dt, amount=paid_dec, kind="paid",
			trigger_doctype=trig_dt, trigger_name=trig_dn, quantum=quantum,
		)
	elif paid_dec < zero:
		_reverse_settlement_fact(
			doc, amount=-paid_dec, kind="paid",
			trigger_doctype=trig_dt, trigger_name=trig_dn, quantum=quantum,
		)
	if adv_dec > zero:
		_append_settlement_fact(
			doc, event_date=ev_dt, amount=adv_dec, kind="advance",
			trigger_doctype=trig_dt, trigger_name=trig_dn, quantum=quantum,
		)
	elif adv_dec < zero:
		_reverse_settlement_fact(
			doc, amount=-adv_dec, kind="advance",
			trigger_doctype=trig_dt, trigger_name=trig_dn, quantum=quantum,
		)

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


def _load_contract_dles_for_gate(service_contract: str, lock: bool) -> list[dict]:
	meta = frappe.get_meta("Debt Ledger Entry")
	extra_cols = [
		col
		for col in (
			"advance_applied_amount",
			"refinanced_amount",
			"waived_amount",
			"adjustment_credit_amount",
		)
		if meta.has_field(col)
	]
	select_cols = [
		"name",
		"docstatus",
		"status",
		"entry_type",
		"billing_period",
		"amount",
		"paid_amount",
		"outstanding_amount",
		"reference_doctype",
		"reference_name",
		"covered_services_json",
		*extra_cols,
	]
	for_update = " FOR UPDATE" if lock else ""
	return frappe.db.sql(
		f"""
		SELECT {", ".join(select_cols)}
		FROM `tabDebt Ledger Entry`
		WHERE service_contract = %s
		ORDER BY name ASC
		{for_update}
		""",
		(service_contract,),
		as_dict=True,
	)


def _evaluate_dles_settlement(service_contract: str, dles: list[dict], quantum: Decimal) -> tuple[str, list[str]]:
	reasons: list[str] = []
	indeterminate = False

	for doctype in (
		"Monthly Bill",
		"Connection Bill",
		"Service Charge",
		"Service Fine",
		"Payment Receipt Adjustment",
	):
		if not frappe.db.exists("DocType", doctype):
			continue
		drafts = frappe.get_all(
			doctype,
			filters={"service_contract": service_contract, "docstatus": 0},
			pluck="name",
		)
		if drafts:
			reasons.append(_("Draft {0} document(s) exist: {1}.").format(_(doctype), ", ".join(drafts[:5])))

	for dle in dles:
		if cint(dle.docstatus) == 2:
			continue
		amount = to_decimal(dle.amount, quantum)
		paid = to_decimal(dle.paid_amount, quantum)
		outstanding = to_decimal(dle.outstanding_amount, quantum)
		extra_settled = sum(
			(
				to_decimal(dle.get(col), quantum)
				for col in (
					"advance_applied_amount",
					"refinanced_amount",
					"waived_amount",
					"adjustment_credit_amount",
				)
				if col in dle
			),
			Decimal("0").quantize(quantum),
		)

		if (
			amount < Decimal("0")
			or paid < Decimal("0")
			or outstanding < Decimal("0")
			or (paid + extra_settled + outstanding) != amount
		):
			indeterminate = True
			reasons.append(
				_("Debt Ledger Entry {0} has inconsistent amounts ({1} != {2} + {3}).").format(
					dle.name, amount, paid + extra_settled, outstanding
				)
			)
			continue

		if outstanding >= quantum:
			reasons.append(
				_("Debt Ledger Entry {0} ({1}) has pending balance {2}.").format(
					dle.name, _(dle.entry_type), outstanding
				)
			)
		elif dle.status != "Paid":
			indeterminate = True
			reasons.append(
				_("Debt Ledger Entry {0} has zero balance but inconsistent status '{1}'.").format(
					dle.name, _(dle.status)
				)
			)

	if not reasons:
		return "passed", []
	return ("indeterminate" if indeterminate else "impediment"), reasons


def evaluate_closure_gate_obligations(
	contract_doc,
	method=None,
	*,
	seal,
	contract,
	closing_dt,
	quantum,
	lock: bool = False,
) -> None:
	"""Closure Gate (obligations): verify every contract obligation is reconciled and zero-balance."""
	dles = _load_contract_dles_for_gate(contract.name, lock=lock)
	status, reasons = _evaluate_dles_settlement(contract.name, dles, quantum)
	seal.record(
		"obligations",
		ok=(status == "passed"),
		reason="; ".join(reasons),
		summary={"status": status, "reasons": reasons, "details": {}},
	)


def _dle_covered_services_direct(dle: dict) -> set[str]:
	"""Determine Contract Services covered by a DLE from its owned covered_services_json (or legacy fallback)."""
	stored = _parse_json_list(dle.get("covered_services_json"))
	if stored:
		return {str(cs) for cs in stored if cs}
	ref_dt = dle.get("reference_doctype")
	ref_nm = dle.get("reference_name")
	if not ref_dt or not ref_nm:
		return set()
	if ref_dt == "Monthly Bill":
		rows = frappe.get_all(
			"Monthly Bill Item",
			filters={"parent": ref_nm, "parenttype": "Monthly Bill"},
			pluck="contract_service",
		)
		return {r for r in rows if r}
	if ref_dt in ("Connection Bill", "Service Charge"):
		cs = frappe.db.get_value(ref_dt, ref_nm, "contract_service")
		return {cs} if cs else set()
	if ref_dt == "Service Status Cycle":
		cs = frappe.db.get_value("Service Status Cycle", ref_nm, "contract_service")
		return {cs} if cs else set()
	if ref_dt == "Billing Regularization":
		rows = frappe.get_all(
			"Billing Regularization Item",
			filters={"parent": ref_nm, "parenttype": "Billing Regularization"},
			pluck="monthly_bill",
		)
		covered: set[str] = set()
		for mb in (r for r in rows if r):
			for cs in frappe.get_all(
				"Monthly Bill Item",
				filters={"parent": mb, "parenttype": "Monthly Bill"},
				pluck="contract_service",
			):
				if cs:
					covered.add(cs)
		return covered
	return set()


def on_contract_service_termination_validation(
	cs_doc,
	method=None,
	*,
	seal,
	contract,
	was_suspended: bool,
	was_active_metered: bool,
	eff_date,
	clean_reason: str,
	final_reading=None,
) -> None:
	"""Fail-closed reaction on Contract Service termination: verify suspended-service obligations are settled."""
	if not was_suspended:
		seal.record("Debt Ledger Entry", ok=True)
		return

	quantum, _prec = get_currency_quantum()
	dles = _load_contract_dles_for_gate(contract.name, lock=True)
	filtered = []
	for d in dles:
		covered = _dle_covered_services_direct(d)
		if not covered or cs_doc.name in covered:
			filtered.append(d)

	status, _reasons = _evaluate_dles_settlement(contract.name, filtered, quantum)
	if status != "passed":
		seal.record(
			"Debt Ledger Entry",
			ok=False,
			reason=_("Settlement must be verified before a suspended service can be terminated."),
		)
		return
	seal.record("Debt Ledger Entry", ok=True)

def get_delinquency_statement(contract: str) -> dict:
	"""Present visible open obligations, including reserved debt, without treating adjustments as payments."""
	if not isinstance(contract, str) or not contract:
		raise frappe.PermissionError
	frappe.get_doc("Service Contract", contract).check_permission("read")
	fields = ["billing_period", "amount", "outstanding_amount", "due_date", "entry_type"]
	filters = {"service_contract": contract, "outstanding_amount": [">", 0], "docstatus": ["!=", 2]}
	if not can_read_fields("Debt Ledger Entry", [*fields, *filters]):
		raise frappe.PermissionError
	rows = frappe.get_list(
		"Debt Ledger Entry", fields=fields, filters=filters, order_by="due_date asc, name asc", limit_page_length=0,
	)
	quantum, precision = get_currency_quantum()
	total = overdue = Decimal(0)
	as_of = local_today()
	for row in rows:
		balance = to_decimal(row.outstanding_amount, quantum)
		row.settled_amount = to_decimal(row.amount, quantum) - balance
		total += balance
		if row.due_date and getdate(row.due_date) < as_of:
			overdue += balance
	return {"rows": rows, "total": total, "overdue": overdue, "precision": precision}


def bill_installments(contract, start, end):
	"""Issued installments in this period remain independently collectible at their own due dates."""
	return frappe.db.sql(
		"""SELECT name, reference_name, installment_number, outstanding_amount
		FROM `tabDebt Ledger Entry`
		WHERE service_contract=%s AND entry_type='Refinancing Installment' AND docstatus!=2
		AND outstanding_amount>0 AND scheduled_date BETWEEN %s AND %s
		ORDER BY scheduled_date, name LOCK IN SHARE MODE""",
		(contract, start, end), as_dict=True,
	)


def get_receivable_totals(today) -> dict:
	debt = "Debt Ledger Entry"
	if can_read_fields(debt, ("docstatus", "due_date", "outstanding_amount", "entry_type")):
		has_installments = can_read_fields(debt, ("entry_type",))
		fields = ["outstanding_amount", "due_date"] + (["entry_type"] if has_installments else [])
		scope = frappe.get_list(debt, fields=fields, filters={"docstatus": ["!=", 2], "outstanding_amount": [">", 0]},
			run=False, order_by=None).as_("issued")
		historical = scope.entry_type == "Historical Debt"
		overdue = (scope.due_date < today) & (scope.entry_type != "Historical Debt")
		query = frappe.qb.from_(scope).select(
			Coalesce(Sum(scope.outstanding_amount), 0).as_("receivable"),
			Coalesce(Sum(Case().when(historical, scope.outstanding_amount)), 0).as_("historical_debt"),
			Coalesce(Sum(Case().when(overdue | historical, 0).else_(scope.outstanding_amount)), 0).as_("current_debt"),
			Coalesce(Sum(Case().when(overdue, scope.outstanding_amount)), 0).as_("overdue_debt"),
		)
		if has_installments:
			installment = overdue & (scope.entry_type == "Refinancing Installment")
			query = query.select(
				Count(Case().when(installment, 1)).as_("overdue_installments"),
				Coalesce(Sum(Case().when(installment, scope.outstanding_amount)), 0).as_("overdue_installment_amount"),
			)
		return query.run(as_dict=True)[0]
	return {}


REGULARIZATION_LEDGER_FIELDS: tuple[str, ...] = (
	"amount",
	"outstanding_amount",
	"paid_amount",
	"advance_applied_amount",
	"refinanced_amount",
	"waived_amount",
	"adjustment_credit_amount",
	"is_reserved",
	"reserved_by_refinancing",
	"reserved_until",
	"due_date",
	"entry_type",
)
UNWAIVABLE_DEBT_ENTRY_TYPES: frozenset[str] = frozenset({"Reconnection Fee"})


def get_verified_obligation_ledger_state(debt, quantum: Decimal) -> tuple[bool, dict]:
	"""Owner verification and snapshot of obligation settlement balance invariants."""
	state = {key: debt.get(key) for key in REGULARIZATION_LEDGER_FIELDS}
	components = tuple(to_decimal(debt.get(field), quantum) for field in REGULARIZATION_LEDGER_FIELDS[2:7])
	ok = (
		min(components) >= Decimal("0")
		and sum(components) + to_decimal(debt.outstanding_amount, quantum) == to_decimal(debt.amount, quantum)
	)
	return ok, state


def is_obligation_waiver_eligible(
	debt,
	*,
	service_contract: str | None = None,
	require_positive_balance: bool = False,
) -> bool:
	"""Owner waiver-eligibility predicate for Debt Ledger Entry."""
	if not debt or cint(debt.docstatus) == 2 or debt.entry_type in UNWAIVABLE_DEBT_ENTRY_TYPES:
		return False
	if service_contract and debt.service_contract != service_contract:
		return False
	if require_positive_balance and Decimal(str(debt.outstanding_amount or 0)) <= Decimal("0"):
		return False
	return True


def has_non_advance_settlement_or_reservation(debts, quantum: Decimal) -> bool:
	"""Return True when any obligation has an active reservation or non-advance settlement."""
	return any(
		cint(debt.is_reserved)
		or any(
			to_decimal(debt.get(field), quantum)
			for field in ("paid_amount", "refinanced_amount", "waived_amount", "adjustment_credit_amount")
		)
		for debt in (debts or ())
	)


def get_obligations_restricted_settled_budget(debt_names, quantum: Decimal) -> Decimal:
	"""Return total restricted settled funds across the specified Debt Ledger Entries."""
	zero = Decimal("0").quantize(quantum)
	names = sorted({str(name).strip() for name in (debt_names or ()) if name and str(name).strip()})
	if not names:
		return zero
	rows = frappe.get_all(
		"Debt Ledger Entry",
		filters={"name": ["in", names]},
		fields=["restricted_settled_amount"],
	)
	return sum((to_decimal(row.get("restricted_settled_amount"), quantum) for row in rows), zero)


def get_collectible_obligations(contract, *, lock=False):
	"""Return outstanding obligations whose reservation is absent or expired."""
	now_ts = local_now()
	index_hint = "FORCE INDEX (debt_contract_chronology)" if lock else ""
	lock_clause = "FOR UPDATE" if lock else ""
	debts = frappe.db.sql(
		f"""
		SELECT name, amount, entry_type, outstanding_amount,
			due_date, creation, description, billing_period, reference_doctype, reference_name, monthly_bill,
			is_independent_charge, adjustment_credit_amount, waived_amount
		FROM `tabDebt Ledger Entry` {index_hint}
		WHERE service_contract = %s AND outstanding_amount > 0 AND docstatus != 2
		  AND (COALESCE(is_reserved, 0) = 0 OR reserved_until < %s)
		ORDER BY due_date ASC, creation ASC, name ASC
		{lock_clause}
		""",
		(contract, now_ts),
		as_dict=True,
	)
	return debts


def get_monthly_fee_sources(bills):
	if not bills:
		return {}
	return dict(frappe.db.get_values("Debt Ledger Entry", {
		"reference_doctype": "Monthly Bill", "reference_name": ["in", sorted(bills)],
		"entry_type": "Monthly Fee", "docstatus": ["!=", 2],
	}, ["reference_name", "name"]))


def monthly_adjustment_position(debts, bill, quantum):
	"""Expose the original due date, continuing monthly balance and settled consideration."""
	original = next((debt for debt in debts if debt.entry_type == "Monthly Fee"), None)
	open_month = bool(original and not to_decimal(original.refinanced_amount, quantum) and any(
		get_operative_monthly_bill(debt) == bill and to_decimal(debt.outstanding_amount, quantum)
		for debt in debts
	))
	paid = sum((
		to_decimal(debt.get(field), quantum)
		for debt in debts for field in ("paid_amount", "advance_applied_amount", "refinanced_amount")
	), Decimal(0))
	return open_month, original.due_date if original else None, paid


def has_refinancing_exposure(debt, quantum):
	return bool(cint(debt.is_reserved) or to_decimal(debt.refinanced_amount, quantum) >= quantum)


def allocate_restricted_credit(obligations, credit, attributed, quantum):
	"""Attribute previously settled card funds once per obligation in settlement order."""
	remaining = to_decimal(credit, quantum)
	allocations = {}
	for debt in obligations:
		available = to_decimal(debt.restricted_settled_amount, quantum) - attributed.get(debt.name, 0)
		if available > 0 and remaining > 0:
			allocations[debt.name] = min(remaining, available)
			remaining -= allocations[debt.name]
	return allocations


def get_obligation_for_refinancing(dle_name, contract, refinancing, quantum):
	"""Check live debt, including an existing reservation of this same proposal."""
	dle = frappe.db.get_value(
		"Debt Ledger Entry",
		dle_name,
		[
			"name",
			"docstatus",
			"service_contract",
			"entry_type",
			"billing_period",
			"due_date",
			"amount",
			"outstanding_amount",
			"principal_component",
			"interest_component",
			"reference_doctype",
			"reference_name",
			"is_reserved",
			"reserved_by_refinancing",
			"reserved_until",
		],
		as_dict=True,
	)
	if not dle or cint(dle.docstatus) == 2:
		frappe.throw(_("Debt Ledger Entry {0} is missing or cancelled.").format(dle_name))
	if dle.service_contract != contract:
		frappe.throw(
			_("Obligation {0} does not belong to Service Contract {1}.").format(
				dle_name, contract
			)
		)
	if has_live_reservation(dle, local_now()) and dle.reserved_by_refinancing != refinancing:
		frappe.throw(
			_("Obligation {0} is currently reserved by Debt Refinancing {1}.").format(
				dle_name, dle.reserved_by_refinancing
			)
		)

	out_dec = to_decimal(dle.outstanding_amount, quantum)
	if out_dec < quantum:
		frappe.throw(_("Obligation {0} has no remaining outstanding balance.").format(dle_name))

	return dle


def reject_unavailable_obligation(contract, name):
	"""Explain why a selected obligation is absent from the collectible population."""
	debt = frappe.db.get_value(
		"Debt Ledger Entry", name,
		["name", "docstatus", "service_contract", "is_reserved", "reserved_by_refinancing", "reserved_until"],
		as_dict=True,
	)
	if not debt or cint(debt.docstatus) == 2 or debt.service_contract != contract:
		frappe.throw(_("Invalid Debt Ledger Entry {0} for this contract.").format(name))
	if has_live_reservation(debt, local_now()):
		frappe.throw(
			_("Obligation {0} is reserved by Debt Refinancing {1} and cannot be paid directly on an ordinary receipt.").format(
				name, debt.reserved_by_refinancing
			)
		)
	frappe.throw(_("Obligation {0} is already fully settled.").format(name))


def historical_reference_in_use(contract, reference):
	"""Check current obligations under the contract lock, including settled sources."""
	return bool(frappe.db.sql(
		"""SELECT name FROM `tabDebt Ledger Entry` WHERE service_contract=%s
		AND reference_name=%s AND docstatus!=2 LIMIT 1 LOCK IN SHARE MODE""",
		(contract, reference.strip()),
	))


def has_period_obligation(contract, cycle, period, *, lock):
	"""A posted monthly charge contradicts an assertion that nothing was billed."""
	return bool(frappe.db.sql(
		"""SELECT name FROM `tabDebt Ledger Entry` WHERE service_contract=%s
		AND docstatus!=2 AND entry_type IN ('Monthly Fee','Regularization Adjustment')
		AND (billing_cycle=%s OR billing_period=%s) LIMIT 1""" + (" LOCK IN SHARE MODE" if lock else ""),
		(contract, cycle, period),
	))

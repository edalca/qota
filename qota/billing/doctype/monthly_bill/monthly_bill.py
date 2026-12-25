# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import calendar
from collections import defaultdict
import json
from datetime import date
from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, add_months, cint, flt, formatdate, getdate, today

from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum, get_institutional_currency
from qota.billing.doctype.monthly_bill_item.monthly_bill_item import INSTALLMENT_DESCRIPTION
from qota.billing.doctype.billing_year.billing_year import lock_calendar, require_issuable_period
from qota.billing.periods import EXCLUDED, PENDING, ContractPeriodEvidence, billing_period
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	bill_installments,
	get_monthly_bill_obligations,
	get_operative_monthly_bills,
	make_debt_ledger_entry,
	void_unsettled_debt_for_source,
)
from qota.common.money import reconcile_largest_remainder, to_decimal
from qota.common.transactions import DocumentWithProtectedChildren, block_document_rename, validate_child_row_provenance
from qota.common.transactions import block_finalized_document_trash


MONTH_NAME_TO_NUM = {
	"January": 1,
	"February": 2,
	"March": 3,
	"April": 4,
	"May": 5,
	"June": 6,
	"July": 7,
	"August": 8,
	"September": 9,
	"October": 10,
	"November": 11,
	"December": 12,
}


class MonthlyBill(DocumentWithProtectedChildren):
	"""Manages consolidated monthly billing and Debt Ledger Entry emission."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF
		from qota.billing.doctype.monthly_bill_item.monthly_bill_item import MonthlyBillItem

		amended_from: DF.Link | None
		applied_discounts_summary: DF.SmallText | None
		billing_cycle: DF.Link | None
		billing_details_json: DF.SmallText | None
		edit_posting_date: DF.Check
		end_date: DF.Date
		fiscal_month: DF.Literal[
			"January",
			"February",
			"March",
			"April",
			"May",
			"June",
			"July",
			"August",
			"September",
			"October",
			"November",
			"December",
		]
		fiscal_year: DF.Link
		full_name: DF.Data | None
		general_eligible_base: DF.Currency
		general_fixed_discount_amount: DF.Currency
		general_pct_discount_amount: DF.Currency
		grand_total: DF.Currency
		gross_services_total: DF.Currency
		items: DF.Table[MonthlyBillItem]
		net_services_subtotal: DF.Currency
		posting_date: DF.Date
		premises: DF.Link | None
		service_contract: DF.Link
		service_discounts_total: DF.Currency
		start_date: DF.Date
		status: DF.Literal["Draft", "Unpaid", "Partially Paid", "Paid", "Cancelled"]
		subscriber: DF.Link | None
	# end: auto-generated types

	def breakdown_status(self):
		if not self.docstatus:
			return "Complete"
		return service_breakdown_status(self, installments_only=bool(self.items and not service_items(self.items)))

	def onload(self):
		self.set_onload("breakdown_status", self.breakdown_status())
		self.set_onload("billing_currency", get_institutional_currency())
		self.set_onload("installment_descriptions", {
			row.name: row.get_display_description() for row in self.items if row.installment_debt
		})

	def before_print(self, print_settings=None):
		incomplete = self.breakdown_status() != "Complete"
		for row in self.items:
			row.flags.hide_service_breakdown = incomplete

	def is_print_hide(self, fieldname, df=None, for_print=True):
		if fieldname in _BREAKDOWN_FIELDS and self.breakdown_status() != "Complete":
			return True
		return super().is_print_hide(fieldname, df, for_print)

	def before_insert(self):
		lock_calendar()

	def check_if_latest(self):
		lock_calendar()
		return super().check_if_latest()

	def before_cancel(self):
		require_issuable_period(self.fiscal_year, self.start_date)

	def load_from_db(self):
		if not self.flags.for_update:
			return super().load_from_db()
		lock_calendar()
		contract = frappe.db.get_value(self.doctype, self.name, "service_contract")
		if contract:
			frappe.db.get_value("Service Contract", contract, "name", for_update=True)
		result = super().load_from_db()
		if contract != self.service_contract:
			frappe.throw(_("Execution capability source state has changed."))
		return result

	def validate(self) -> None:
		prev_doc = self.get_doc_before_save()
		validate_child_row_provenance(
			self, "items", "Monthly Bill Item", frozen=bool(prev_doc and cint(prev_doc.docstatus) != 0)
		)
		self._sync_contract_and_cycle_links()
		self.validate_dates()
		self.validate_posting_date()
		self.check_duplicate_cycle_or_period()
		self.validate_sequence()
		self.calculate_breakdown()

	def before_rename(self, old, new, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def before_update_after_submit(self):
		validate_child_row_provenance(self, "items", "Monthly Bill Item", frozen=True)

	def before_submit(self) -> None:
		self._sync_contract_and_cycle_links()
		self.validate_dates()
		self.validate_posting_date()
		self.validate_generation_window()
		self.check_duplicate_cycle_or_period()
		self.validate_sequence()
		self.calculate_breakdown()

	def _sync_contract_and_cycle_links(self) -> None:
		contract_meta = frappe.db.get_value(
			"Service Contract",
			self.service_contract,
			["subscriber", "full_name", "premises", "docstatus", "status"],
			as_dict=True,
		)
		if not contract_meta:
			frappe.throw(_("Service Contract {0} does not exist.").format(self.service_contract))
		if cint(contract_meta.docstatus) != 1:
			frappe.throw(_("Service Contract {0} must be submitted.").format(self.service_contract))
		if contract_meta.status in ("Closed", "Cancelled"):
			frappe.throw(_("Cannot generate Monthly Bills for a closed or cancelled contract."))
		self.subscriber = contract_meta.subscriber
		self.full_name = contract_meta.full_name
		self.premises = contract_meta.premises

		if self.billing_cycle:
			cycle = frappe.db.get_value(
				"Billing Cycle",
				self.billing_cycle,
				["start_date", "end_date", "fiscal_year", "fiscal_month", "docstatus"],
				as_dict=True,
			)
			if not cycle or cint(cycle.docstatus) == 2:
				frappe.throw(_("Billing Cycle {0} is invalid or cancelled.").format(self.billing_cycle))
			self.start_date = self.start_date or cycle.start_date
			self.end_date = self.end_date or cycle.end_date
			self.fiscal_year = self.fiscal_year or cycle.fiscal_year
			self.fiscal_month = self.fiscal_month or cycle.fiscal_month
			if str(getdate(self.start_date)) != str(getdate(cycle.start_date)) or str(
				getdate(self.end_date)
			) != str(getdate(cycle.end_date)):
				frappe.throw(
					_("Monthly Bill dates ({0} to {1}) must match Billing Cycle {2} ({3} to {4}).").format(
						formatdate(self.start_date),
						formatdate(self.end_date),
						self.billing_cycle,
						formatdate(cycle.start_date),
						formatdate(cycle.end_date),
					)
				)
			if (self.fiscal_year, self.fiscal_month) != (cycle.fiscal_year, cycle.fiscal_month):
				frappe.throw(_("Monthly Bill fiscal period must match its Billing Cycle."))

	def validate_dates(self) -> None:
		require_issuable_period(self.fiscal_year, self.start_date)
		if not self.start_date or not self.end_date:
			frappe.throw(_("Period Start Date and End Date are required."))
		if getdate(self.end_date) < getdate(self.start_date):
			frappe.throw(_("Period End Date cannot be earlier than Period Start Date."))

	def validate_posting_date(self) -> None:
		curr_today = getdate(today())
		post_dt = getdate(self.posting_date or curr_today)
		if post_dt > curr_today:
			frappe.throw(_("Posting Date cannot be in the future."))
		if self.edit_posting_date:
			limit_days = cint(frappe.db.get_single_value("Billing Settings", "max_backdating_limit_days") or 0)
			earliest_allowed = add_days(curr_today, -limit_days)
			if post_dt < earliest_allowed:
				frappe.throw(
					_("Posting Date cannot precede backdating limit ({0}).").format(
						formatdate(earliest_allowed)
					)
				)

	def validate_generation_window(self) -> None:
		"""Enforce period completion and reading window completion prior to submission."""
		curr_today = getdate(today())
		end_dt = getdate(self.end_date)
		if self.billing_cycle:
			c_meta = frappe.db.get_value(
				"Billing Cycle",
				self.billing_cycle,
				["earliest_billing_date", "end_date", "reading_window_days_applied"],
				as_dict=True,
			)
			earliest = getdate(
				c_meta.earliest_billing_date
				or add_days(c_meta.end_date, cint(c_meta.reading_window_days_applied or 0) + 1)
			)
		else:
			window_days = max(cint(frappe.db.get_single_value("Billing Settings", "reading_window_days") or 0), 0)
			earliest = add_days(end_dt, window_days + 1)

		if curr_today < earliest or end_dt >= curr_today:
			frappe.throw(
				_(
					"Cannot submit Monthly Bill before the period and reading window finish (Earliest allowed: {0})."
				).format(formatdate(earliest))
			)

	def check_duplicate_cycle_or_period(self) -> None:
		"""Prevent duplicate bills for the same Billing Cycle or overlapping dates."""
		contract_rows = frappe.db.sql(
			"SELECT docstatus, status FROM `tabService Contract` WHERE name = %s FOR UPDATE",
			(self.service_contract,),
		)
		if not contract_rows or contract_rows[0][0] != 1 or contract_rows[0][1] in ("Closed", "Cancelled"):
			frappe.throw(_("Cannot generate Monthly Bills for a closed or cancelled contract."))
		if self.billing_cycle:
			dup_rows = frappe.db.sql(
				"""
				SELECT name FROM `tabMonthly Bill`
				WHERE service_contract = %s
				  AND billing_cycle = %s
				  AND name != %s
				  AND docstatus != 2
				LIMIT 1
				FOR UPDATE
				""",
				(self.service_contract, self.billing_cycle, self.name or ""),
			)
			if dup_rows:
				frappe.throw(
					_("A Monthly Bill ({0}) already exists for contract {1} in Billing Cycle {2}.").format(
						dup_rows[0][0], self.service_contract, self.billing_cycle
					)
				)

		overlapping_bill = frappe.db.sql(
			"""
			SELECT name FROM `tabMonthly Bill`
			WHERE service_contract = %s
			  AND name != %s
			  AND docstatus != 2
			  AND start_date <= %s
			  AND end_date >= %s
			LIMIT 1
			FOR UPDATE
			""",
			(self.service_contract, self.name or "", str(self.end_date), str(self.start_date)),
		)
		if overlapping_bill:
			frappe.throw(
				_("The selected date range overlaps with an existing Monthly Bill: {0}").format(
					overlapping_bill[0][0]
				)
			)

	def validate_sequence(self) -> None:
		"""Apply the same period resolution used by the cycle, monitor, and close."""
		evidence = ContractPeriodEvidence(self.service_contract, lock=True)
		current = billing_period(
			self.start_date, self.end_date, cycle=self.billing_cycle, year=self.fiscal_year, month=self.fiscal_month,
		)
		if evidence.classify(current, ignored_bill=self.name, existing_only=True)["state"] == EXCLUDED:
			frappe.throw(_("An approved regularization excludes this period."))

	def calculate_breakdown(self) -> None:
		"""Run consolidated billing engine (re-validating under lock at validation and submit)."""
		if self.flags.get("skip_engine_calculation"):
			return

		payload = self.flags.get("_precomputed_payload")
		if payload is None:
			from qota.billing.engine import build_contract_bill_payload

			payload = build_contract_bill_payload(
				contract_name=self.service_contract,
				start_date=self.start_date,
				end_date=self.end_date,
				billing_cycle=self.billing_cycle,
				fiscal_year=self.fiscal_year,
				fiscal_month=self.fiscal_month,
			)

		self.flags.billing_readings = {
			row["contract_service"]: row["meter_readings"]
			for row in payload.get("items", [])
			if row.get("meter_readings")
		}
		self.items = []
		for row in service_items(payload.get("items", [])):
			self.append("items", row)

		self.gross_services_total = flt(payload.get("gross_services_total"))
		self.service_discounts_total = flt(payload.get("service_discounts_total"))
		self.net_services_subtotal = flt(payload.get("net_services_subtotal"))
		self.general_eligible_base = flt(payload.get("general_eligible_base"))
		self.general_pct_discount_amount = flt(payload.get("general_pct_discount_amount"))
		self.general_fixed_discount_amount = flt(payload.get("general_fixed_discount_amount"))
		self.grand_total = flt(payload.get("grand_total"))

		self.include_installments()

		rules = payload.get("selected_rules") or []
		self.flags.billing_rules = rules
		self.applied_discounts_summary = (
			", ".join(
				f"{r.get('discount_name') or r.get('name')} ({r.get('application_scope')} {r.get('discount_type')})"
				for r in rules
			)
			if rules
			else _("None")
		)

	def include_installments(self):
		self.set("items", service_items(self.items))
		quantum, _precision = get_currency_quantum()
		self.installment_total = Decimal(0)
		for debt in bill_installments(self.service_contract, self.start_date, self.end_date):
			amount = to_decimal(debt.outstanding_amount, quantum)
			self.append("items", {
				"installment_debt": debt.name,
				"description": INSTALLMENT_DESCRIPTION.format(debt.installment_number, debt.reference_name),
				"amount": amount,
			})
			self.installment_total += amount
		self.consolidated_total = to_decimal(self.grand_total, quantum) + self.installment_total

	def on_submit(self) -> None:
		if Decimal(str(self.grand_total or 0)) > Decimal("0"):
			self.db_set("status", "Unpaid")
			self.create_debt_entry()
		else:
			self.db_set("status", "Paid")
		self.prepare_audit_json()

	def on_cancel(self) -> None:
		void_unsettled_debt_for_source(self.doctype, self.name)
		self.db_set("status", "Cancelled")

	def create_debt_entry(self) -> None:
		"""Create Debt Ledger Entry in Collections when grand_total > 0."""
		year_val = frappe.db.get_value("Billing Year", self.fiscal_year, "year_name")
		covered_services = sorted({i.contract_service for i in (self.items or []) if i.contract_service})
		make_debt_ledger_entry(
			contract_name=self.service_contract,
			entry_type="Monthly Fee",
			amount=self.grand_total,
			ref_dt="Monthly Bill",
			ref_dn=self.name,
			description=_("Monthly Fee: {0} {1}").format(_(self.fiscal_month), year_val),
			fiscal_month=MONTH_NAME_TO_NUM.get(self.fiscal_month),
			fiscal_year=int(year_val) if year_val else None,
			reference_date=str(self.end_date),
			billing_cycle=self.billing_cycle,
			covered_services=covered_services,
		)

	def prepare_audit_json(self) -> None:
		"""Store itemized billing and discount audit data."""
		audit_payload = {
			"items": [
				{
					"description": i.description,
					"installment_debt": i.installment_debt,
					"contract_service": i.contract_service,
					"service_type": i.service_type,
					"service_category": i.service_category,
					"billing_basis": i.billing_basis,
					"service_rate": i.service_rate,
					"policy_revision": i.policy_revision,
					"segment_start": str(i.segment_start) if i.segment_start else None,
					"segment_end": str(i.segment_end) if i.segment_end else None,
					"meter_reading": i.meter_reading,
					"active_days": i.active_days,
					"reference_days": i.reference_days,
					"consumption_m3": i.consumption_m3,
					"gross_amount": flt(i.gross_amount),
					"service_discount_amount": flt(i.service_discount_amount),
					"amount": flt(i.amount),
					"charge_mode": i.charge_mode,
				}
				for i in self.items
			],
			"gross_services_total": flt(self.gross_services_total),
			"service_discounts_total": flt(self.service_discounts_total),
			"net_services_subtotal": flt(self.net_services_subtotal),
			"general_eligible_base": flt(self.general_eligible_base),
			"general_pct_discount_amount": flt(self.general_pct_discount_amount),
			"general_fixed_discount_amount": flt(self.general_fixed_discount_amount),
			"grand_total": flt(self.grand_total),
			"applied_discounts": self.applied_discounts_summary,
			"selected_rules": self.flags.billing_rules or [],
			"meter_readings_by_service": self.flags.billing_readings or {},
		}
		self.db_set("billing_details_json", json.dumps(audit_payload))

	def on_trash(self):
		block_finalized_document_trash(self)


def get_pending_billing_periods(contract: str, periods: list[tuple]) -> set[str]:
	"""Find potential future invoices without treating forecast activity as recorded evidence."""
	evidence = ContractPeriodEvidence(contract)
	return {
		label for start, end, month, label, year, cycle in periods
		if evidence.classify(
			billing_period(start, end, year=year, month=month, cycle=cycle), existing_only=True,
		)["state"] == PENDING
	}


def get_billing_audit_snapshot(bill) -> dict | None:
	"""Owner projection returning parsed billing_details_json for a Monthly Bill."""
	if isinstance(bill, str):
		raw = frappe.db.get_value("Monthly Bill", bill, "billing_details_json")
	else:
		raw = bill.billing_details_json
	try:
		data = json.loads(raw or "null")
	except (TypeError, ValueError):
		return None
	return data if isinstance(data, dict) else None


def service_items(items):
	"""Only service charges participate in pricing and discount allocation."""
	return [row for row in items if not row.get("installment_debt")]


def project_service_nets(payload, quantum):
	"""Allocate general discounts to eligible services for economic projections."""
	nets, eligible = defaultdict(Decimal), defaultdict(Decimal)
	for row in service_items(payload.get("items") or ()):
		service = row.get("contract_service")
		if not service:
			continue
		value = to_decimal(row.get("amount"), quantum)
		nets[service] += value
		if cint(row.get("allow_discounts")):
			eligible[service] += value
	for discount, weights in (
		(payload.get("general_pct_discount_amount"), eligible), (payload.get("general_fixed_discount_amount"), nets),
	):
		for service, value in reconcile_largest_remainder(discount, weights, quantum).items():
			nets[service] -= value
	return dict(nets)


def _load_projection_state(raw_json: str | None) -> dict:
	try:
		data = json.loads(raw_json or "null")
	except (TypeError, ValueError):
		data = None
	if isinstance(data, dict) and isinstance(data.get("stack"), list):
		return data
	return {
		"version": 0,
		"has_effective_adjustments": False,
		"effective_target_amount": None,
		"corrected_service_nets": {},
		"stack": [],
	}


def apply_effective_regularization_projection(
	bill_name: str,
	*,
	regularization_name: str,
	item_name: str,
	executed_at,
	target_amount,
	corrected_service_nets: dict[str, str | Decimal | float],
	expected_version: int,
	expected_predecessor: list[str] | None,
) -> dict:
	"""Push a certified regularization projection onto Monthly Bill's versioned stack.

	Preserves original grand_total and Monthly Bill Item rows untouched. Idempotent for
	identical (regularization_name, item_name) at stack head.
	"""
	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)
	bill = frappe.get_doc("Monthly Bill", bill_name, for_update=True)
	if cint(bill.docstatus) != 1:
		frappe.throw(_("Only submitted Monthly Bills can record regularization projections."))

	state = _load_projection_state(bill.effective_regularization_projection_json)
	stack = list(state.get("stack") or [])

	target_dec = to_decimal(target_amount, quantum)
	if corrected_service_nets:
		contract_services = frappe.get_all(
			"Contract Service",
			filters={"name": ["in", sorted(corrected_service_nets)], "service_contract": bill.service_contract},
			pluck="name",
		)
		if set(contract_services) != set(corrected_service_nets):
			frappe.throw(_("Corrected service nets must belong to the Monthly Bill's Service Contract."))
	norm_nets: dict[str, str] = {}
	net_sum = zero
	for cs_name, val in sorted((corrected_service_nets or {}).items()):
		dec_val = to_decimal(val, quantum)
		if dec_val < zero:
			frappe.throw(_("Corrected service net for {0} cannot be negative.").format(cs_name))
		norm_nets[str(cs_name)] = str(dec_val)
		net_sum += dec_val

	if net_sum != target_dec:
		frappe.throw(
			_("Corrected service nets ({0}) do not reconcile to target amount ({1}) on Monthly Bill {2}.").format(
				net_sum, target_dec, bill_name
			)
		)

	predecessor = stack[-1] if stack else None
	identity = (regularization_name, item_name)
	reverted = state.get("reverted") or []
	content = {
		"target_amount": str(target_dec),
		"corrected_service_nets": norm_nets,
		"expected_version": expected_version,
		"expected_predecessor": expected_predecessor,
	}
	for entry in [*stack, *reverted]:
		if (entry.get("regularization"), entry.get("item")) != identity:
			continue
		if entry is predecessor and all(entry.get(key) == value for key, value in content.items()):
			return state
		frappe.throw(_("The regularization projection identity has already been used."))

	predecessor_identity = [predecessor["regularization"], predecessor["item"]] if predecessor else None
	if cint(state.get("version")) != expected_version or predecessor_identity != expected_predecessor:
		frappe.throw(
			_("Monthly Bill {0} regularization projection version drifted ({1} != {2}).").format(
				bill_name, state.get("version"), expected_version
			)
		)
	new_version = expected_version + 1
	entry = {
		**content,
		"version": new_version,
		"regularization": regularization_name,
		"item": item_name,
		"executed_at": str(executed_at or ""),
		"predecessor_version": predecessor.get("version") if predecessor else 0,
	}
	stack.append(entry)
	new_state = {
		"version": new_version,
		"has_effective_adjustments": True,
		"effective_target_amount": str(target_dec),
		"corrected_service_nets": norm_nets,
		"stack": stack,
		"reverted": reverted,
	}
	bill.db_set("effective_regularization_projection_json", json.dumps(new_state), update_modified=False)
	return new_state


def revert_effective_regularization_projection(
	bill_name: str,
	*,
	regularization_name: str,
	item_name: str,
	expected_entry_version: int,
) -> dict:
	"""Pop the latest certified regularization projection on reversal, restoring its predecessor."""
	bill = frappe.get_doc("Monthly Bill", bill_name, for_update=True)
	state = _load_projection_state(bill.effective_regularization_projection_json)
	stack = list(state.get("stack") or [])
	reverted = list(state.get("reverted") or [])
	identity = (regularization_name, item_name)
	if any(
		(entry["regularization"], entry["item"]) == identity and entry["version"] == expected_entry_version
		for entry in reverted
	):
		return state
	head = stack[-1] if stack else None
	if not head or (head.get("regularization"), head.get("item")) != identity:
		# Check if buried under a newer adjustment (out-of-order reversal must fail!)
		if any(e.get("regularization") == regularization_name and e.get("item") == item_name for e in stack):
			frappe.throw(
				_(
					"Cannot revert regularization {0} on Monthly Bill {1} out of order while later "
					"regularization {2} is still active."
				).format(regularization_name, bill_name, head.get("regularization"))
			)
		frappe.throw(_("The regularization projection to reverse was not found."))
	if head["version"] != expected_entry_version:
		frappe.throw(_("The regularization projection to reverse has a different version."))

	stack.pop()
	reverted.append(head)
	new_version = cint(state.get("version")) + 1
	if stack:
		prev = stack[-1]
		new_state = {
			"version": new_version,
			"has_effective_adjustments": True,
			"effective_target_amount": prev["target_amount"],
			"corrected_service_nets": prev["corrected_service_nets"],
			"stack": stack,
		}
	else:
		new_state = {
			"version": new_version,
			"has_effective_adjustments": False,
			"effective_target_amount": None,
			"corrected_service_nets": {},
			"stack": [],
		}
	new_state["reverted"] = reverted
	bill.db_set("effective_regularization_projection_json", json.dumps(new_state), update_modified=False)
	return new_state


def get_effective_surcharge_basis(bill_name: str, *, for_update: bool = False) -> dict:
	"""Owner projection returning effective per-Contract Service net basis for late surcharge calculation.

	Uses Monthly Bill's versioned `effective_regularization_projection_json` when populated,
	preserving original bill items and falling back to original item nets when unregularized.
	"""
	bill = frappe.get_doc("Monthly Bill", bill_name, for_update=for_update)
	return _surcharge_basis(bill, get_currency_quantum()[0])


def get_effective_surcharge_bases(bill_names) -> dict:
	"""Read the effective economics of a set of bills and their items in two queries."""
	if not bill_names:
		return {}
	bills = frappe.get_all(
		"Monthly Bill", filters={"name": ["in", sorted(set(bill_names))]},
		fields=["name", "docstatus", "service_contract", "start_date", "end_date", "grand_total",
				"general_pct_discount_amount", "general_fixed_discount_amount", "effective_regularization_projection_json"],
	)
	bills_by_name = {bill.name: bill for bill in bills}
	for bill in bills:
		bill["items"] = []
	items = frappe.get_all(
		"Monthly Bill Item", filters={"parent": ["in", list(bills_by_name)], "parenttype": "Monthly Bill"},
		fields=["parent", "contract_service", "service_type", "service_category", "billing_basis",
				"amount", "gross_amount", "allow_discounts"], order_by="parent, idx",
	) if bills else []
	for item in items:
		bills_by_name[item.parent]["items"].append(item)
	quantum, _ = get_currency_quantum()
	return {bill.name: _surcharge_basis(bill, quantum) for bill in bills}


def _surcharge_basis(bill, quantum: Decimal) -> dict:
	original_total = to_decimal(bill.grand_total, quantum)
	original_nets = project_service_nets(bill, quantum)
	state = _load_projection_state(bill.effective_regularization_projection_json)

	if state.get("has_effective_adjustments") and state.get("effective_target_amount") is not None:
		eff_total = to_decimal(state["effective_target_amount"], quantum)
		raw_nets = state.get("corrected_service_nets") or {}
		eff_nets = {str(k): to_decimal(v, quantum) for k, v in raw_nets.items()}
		if not eff_nets and original_nets:
			eff_nets = reconcile_largest_remainder(eff_total, original_nets, quantum)
		has_adj = True
	else:
		eff_total = original_total
		eff_nets = dict(original_nets)
		has_adj = False

	items = [
		{
			"contract_service": row.contract_service,
			"service_type": row.service_type,
			"service_category": row.service_category,
			"billing_basis": row.billing_basis,
			"amount": float(to_decimal(row.amount, quantum)),
			"gross_amount": float(to_decimal(row.gross_amount, quantum)),
		}
		for row in (bill.get("items") or [])
	]
	return {
		"bill_name": bill.name,
		"docstatus": cint(bill.docstatus),
		"service_contract": bill.service_contract,
		"start_date": bill.start_date,
		"end_date": bill.end_date,
		"original_grand_total": original_total,
		"effective_target_amount": eff_total,
		"has_effective_adjustments": has_adj,
		"version": cint(state.get("version")),
		"head_identity": [state["stack"][-1]["regularization"], state["stack"][-1]["item"]] if state["stack"] else None,
		"original_service_nets": original_nets,
		"corrected_service_nets": eff_nets,
		"items": items,
	}


def issue_manual_monthly_bill(
	*,
	service_contract: str,
	fiscal_year: str,
	fiscal_month: str,
	start_date,
	end_date,
	billing_cycle: str | None = None,
	posting_date=None,
) -> Document:
	"""Owner operation to create and submit a Monthly Bill."""
	bill = frappe.new_doc("Monthly Bill")
	bill.service_contract = service_contract
	if billing_cycle:
		bill.billing_cycle = billing_cycle
	bill.fiscal_year = fiscal_year
	bill.fiscal_month = fiscal_month
	bill.start_date = start_date
	bill.end_date = end_date
	bill.posting_date = posting_date or today()
	bill.insert()
	bill.submit()
	return bill


def get_monthly_billing_breakdown(
	contract_name,
	billing_month,
	billing_year,
	start_date,
	end_date,
	billing_cycle=None,
) -> dict:
	"""Owner read-only consolidated billing breakdown projection."""
	from qota.billing.engine import build_contract_bill_payload

	frappe.has_permission("Service Contract", "read", doc=contract_name, throw=True)
	payload = build_contract_bill_payload(
		contract_name=contract_name,
		start_date=start_date,
		end_date=end_date,
		billing_cycle=billing_cycle,
		projection_mode=True,
	)
	detailed_items = [
		{**item, "amount": item.get("gross_amount", item.get("amount", 0.0))}
		for item in (payload.get("items") or [])
	]
	return {
		"projection_issue": payload.get("projection_issue"),
		"total_to_bill": payload.get("grand_total", 0.0),
		"discount_amount": payload.get("total_discount_applied", 0.0),
		"gross_services_total": payload.get("gross_services_total", 0.0),
		"service_discounts_total": payload.get("service_discounts_total", 0.0),
		"general_pct_discount_amount": payload.get("general_pct_discount_amount", 0.0),
		"general_fixed_discount_amount": payload.get("general_fixed_discount_amount", 0.0),
		"selected_rules": payload.get("selected_rules", []),
		"detailed_items": detailed_items,
		"billing_month": billing_month,
		"billing_year": billing_year,
	}


def get_annual_payment_print_projection(contract_name: str) -> dict | None:
	"""Resolve the print year from native print settings, the legacy query, or the site date."""
	form = getattr(frappe.local, "form_dict", None) or {}
	settings = frappe.parse_json(form.get("settings")) or {}
	year = settings.get("year") or form.get("year")
	if not year:
		year = frappe.db.get_value("Billing Year", {"year_name": str(getdate().year)}, "name")
	return get_annual_payment_projection(contract_name, year) if year else None


def get_annual_payment_projection(contract_name: str, billing_year: str) -> dict:
	"""Owner annual consolidated projection across the 12 periods of `billing_year`."""
	from qota.billing.engine import build_contract_bill_payload

	frappe.has_permission("Service Contract", "read", doc=contract_name, throw=True)
	if not billing_year:
		frappe.throw(_("Billing Year is required."))

	year_doc = frappe.get_doc("Billing Year", billing_year)
	year_num = int(year_doc.year_name)
	start_day = cint(frappe.db.get_single_value("Billing Settings", "cycle_start_day") or 1)

	services = frappe.get_all(
		"Contract Service",
		filters={"service_contract": contract_name, "status": ["!=", "Terminated"]},
		fields=["name", "service_type", "service_category", "billing_basis", "status"],
		order_by="creation asc",
	)

	established_cycles = frappe.get_all(
		"Billing Cycle",
		filters={"fiscal_year": billing_year, "docstatus": ["!=", 2]},
		fields=["name", "fiscal_month", "start_date", "end_date"],
		order_by="start_date asc",
	)
	cycle_by_month = {c.fiscal_month: c for c in established_cycles}

	periods = []
	annual_total = Decimal(0)
	for m_idx in range(1, 13):
		month_name = calendar.month_name[m_idx]
		cyc = cycle_by_month.get(month_name)
		if cyc:
			p_start = getdate(cyc.start_date)
			p_end = getdate(cyc.end_date)
			cyc_name = cyc.name
		else:
			p_start = date(year_num, m_idx, start_day)
			p_end = add_days(add_months(p_start, 1), -1)
			cyc_name = None

		payload = build_contract_bill_payload(
			contract_name=contract_name,
			start_date=p_start,
			end_date=p_end,
			billing_cycle=cyc_name,
			projection_mode=True,
		)
		month_total = Decimal(str(payload.get("grand_total", 0)))
		annual_total += month_total
		periods.append(
			{
				"month_name": month_name,
				"month_label": _("{0} {1}").format(_(month_name), year_num),
				"start_date": str(p_start),
				"end_date": str(p_end),
				"items": payload.get("items") or [],
				"gross_services_total": payload.get("gross_services_total", 0.0),
				"total_discount_applied": payload.get("total_discount_applied", 0.0),
				"selected_rules": payload.get("selected_rules") or [],
				"grand_total": float(month_total),
			}
		)

	return {
		"contract": contract_name,
		"billing_year": billing_year,
		"year_number": year_num,
		"services": services,
		"periods": periods,
		"annual_total": float(annual_total),
		"currency_precision": get_currency_quantum()[1],
	}


def project_monthly_billing_breakdown(
	contract_name: str,
	billing_month: str,
	billing_year: str,
	start_date,
	end_date,
	billing_cycle: str | None = None,
) -> dict:
	"""Public DocType operation exposing consolidated billing projection across module boundaries."""
	return get_monthly_billing_breakdown(
		contract_name=contract_name,
		billing_month=billing_month,
		billing_year=billing_year,
		start_date=start_date,
		end_date=end_date,
		billing_cycle=billing_cycle,
	)


def on_debt_effect(doc, method=None) -> None:
	for bill in get_operative_monthly_bills(doc):
		sync_monthly_bill_payment_status(bill)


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


def find_overlapping_active_bills(
	service_contract: str,
	billing_cycle: str,
	start_date,
	end_date,
	*,
	for_update: bool = False,
) -> list[str]:
	"""Owner query returning non-cancelled Monthly Bills matching a Billing Cycle or overlapping its dates."""
	rows = frappe.db.sql(
		f"""
		SELECT name FROM `tabMonthly Bill`
		WHERE service_contract = %s AND docstatus != 2
		  AND (billing_cycle = %s OR (start_date <= %s AND end_date >= %s))
		ORDER BY name {"FOR UPDATE" if for_update else ""}
		""",
		(service_contract, billing_cycle, end_date, start_date),
	)
	return [row[0] for row in (rows or ())]


def get_adjustment_fingerprint_rows(bill, *, for_update=False):
	row = frappe.db.get_value(
		"Monthly Bill", bill, ["grand_total", "effective_regularization_projection_json"],
		as_dict=True, for_update=for_update,
	)
	previous = Decimal(str(row.grand_total))
	for entry in _load_projection_state(row.effective_regularization_projection_json)["stack"]:
		target = Decimal(entry["target_amount"])
		yield entry["item"], float(target - previous)
		previous = target


_BREAKDOWN_FIELDS = (
	"gross_services_total", "service_discounts_total", "net_services_subtotal",
	"general_eligible_base", "general_pct_discount_amount", "general_fixed_discount_amount",
)


def service_breakdown_status(bill, *, installments_only=False):
	"""A reconciled issuance snapshot attests zeros. Older net-only rows do not."""
	audit = get_billing_audit_snapshot(bill) or {}
	fields = (*_BREAKDOWN_FIELDS, "grand_total")
	recorded = {key for key in fields if audit.get(key) is not None}
	if len(recorded) == len(fields):
		try:
			values = {k: Decimal(str(bill.get(k))) for k in fields}
			if all(values[k] == Decimal(str(audit[k])) for k in fields) and (
				values["gross_services_total"] - values["service_discounts_total"]
				== values["net_services_subtotal"]
				== values["grand_total"] + values["general_pct_discount_amount"]
				+ values["general_fixed_discount_amount"]
			):
				return "Complete"
		except ArithmeticError:
			pass
	if not bill.grand_total and bill.installment_total and installments_only:
		return "Complete"
	if recorded.intersection(_BREAKDOWN_FIELDS) or any(bill.get(k) for k in _BREAKDOWN_FIELDS):
		return "Partial"
	return "Unavailable"


def annual_bills(year, start, end):
	"""Immutable issuance amounts only. Payment status changes must not invalidate a review."""
	bills = frappe.db.sql(
		"""SELECT name, service_contract, docstatus, billing_cycle, fiscal_year, fiscal_month, start_date,
			end_date, gross_services_total, service_discounts_total, net_services_subtotal, general_eligible_base, general_pct_discount_amount,
			general_fixed_discount_amount, grand_total, installment_total, billing_details_json,
			IF(installment_total > 0 AND grand_total=0, EXISTS (
				SELECT 1 FROM `tabMonthly Bill Item` i WHERE i.parent=`tabMonthly Bill`.name
			) AND NOT EXISTS (
				SELECT 1 FROM `tabMonthly Bill Item` i WHERE i.parent=`tabMonthly Bill`.name
				AND COALESCE(i.installment_debt, '')=''
			), 0) AS installments_only
		FROM `tabMonthly Bill` WHERE fiscal_year=%s OR (start_date<=%s AND end_date>=%s)
		ORDER BY name LOCK IN SHARE MODE""", (year, end, start), as_dict=True)
	for bill in bills:
		bill.breakdown = service_breakdown_status(bill, installments_only=bill.installments_only)
		bill.pop("billing_details_json")
		bill.amounts = dict(net=bill.grand_total or 0, installments=bill.installment_total or 0)
		if bill.breakdown == "Complete":
			bill.amounts["gross"] = bill.gross_services_total or 0
			bill.amounts["discounts"] = sum(
				Decimal(str(bill.get(key) or 0))
				for key in ("service_discounts_total", "general_pct_discount_amount", "general_fixed_discount_amount")
			)
	return bills

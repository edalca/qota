# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import json
from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, flt, formatdate, getdate, today

from qota.billing.periods import EXCLUDED, PENDING, ContractPeriodEvidence, billing_period, billing_periods_between
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	clear_and_delete_debt,
	make_debt_ledger_entry,
)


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


class MonthlyBill(Document):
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

	def validate(self) -> None:
		self._sync_contract_and_cycle_links()
		self.validate_dates()
		self.validate_posting_date()
		self.check_duplicate_cycle_or_period()
		self.validate_sequence()
		self.calculate_breakdown()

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
		if self.fiscal_year and cint(frappe.db.get_value("Billing Year", self.fiscal_year, "is_closed")):
			frappe.throw(_("Cannot submit a Monthly Bill in a closed Billing Year."))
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
		start_dt = getdate(self.start_date)
		contract_start = getdate(frappe.db.get_value("Service Contract", self.service_contract, "start_date"))
		evidence = ContractPeriodEvidence(self.service_contract, lock=True)
		current = billing_period(
			self.start_date, self.end_date, cycle=self.billing_cycle, year=self.fiscal_year, month=self.fiscal_month,
		)
		if evidence.classify(current, ignored_bill=self.name, existing_only=True)["state"] == EXCLUDED:
			frappe.throw(_("An approved regularization excludes this period."))
		if contract_start >= start_dt:
			return
		for period in billing_periods_between(contract_start, add_days(start_dt, -1)):
			if period["end_date"] >= start_dt:
				continue
			resolution = evidence.classify(period)
			if resolution["state"] == PENDING:
				frappe.throw(
					_("Billing Continuity Error: Missing Monthly Bill for prior cycle {0} ({1} to {2}).").format(
						period["billing_cycle"], formatdate(period["start_date"]), formatdate(period["end_date"])
					)
				)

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
		for row in payload.get("items", []):
			self.append("items", row)

		self.gross_services_total = flt(payload.get("gross_services_total"))
		self.service_discounts_total = flt(payload.get("service_discounts_total"))
		self.net_services_subtotal = flt(payload.get("net_services_subtotal"))
		self.general_eligible_base = flt(payload.get("general_eligible_base"))
		self.general_pct_discount_amount = flt(payload.get("general_pct_discount_amount"))
		self.general_fixed_discount_amount = flt(payload.get("general_fixed_discount_amount"))
		self.grand_total = flt(payload.get("grand_total"))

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

	def on_submit(self) -> None:
		if Decimal(str(self.grand_total or 0)) > Decimal("0"):
			self.db_set("status", "Unpaid")
			self.create_debt_entry()
		else:
			self.db_set("status", "Paid")
		self.prepare_audit_json()

	def on_cancel(self) -> None:
		clear_and_delete_debt(self.doctype, self.name)
		self.db_set("status", "Cancelled")

	def create_debt_entry(self) -> None:
		"""Create Debt Ledger Entry in Collections when grand_total > 0."""
		year_val = frappe.db.get_value("Billing Year", self.fiscal_year, "year_name")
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
		)

	def prepare_audit_json(self) -> None:
		"""Store itemized billing and discount audit data."""
		audit_payload = {
			"items": [
				{
					"description": i.description,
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


def get_pending_billing_periods(contract: str, periods: list[tuple]) -> set[str]:
	"""Find potential future invoices without treating forecast activity as recorded evidence."""
	evidence = ContractPeriodEvidence(contract)
	return {
		label for start, end, month, label, year, cycle in periods
		if evidence.classify(
			billing_period(start, end, year=year, month=month, cycle=cycle), existing_only=True,
		)["state"] == PENDING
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
	from qota.billing.utils import get_monthly_billing_breakdown

	return get_monthly_billing_breakdown(
		contract_name=contract_name,
		billing_month=billing_month,
		billing_year=billing_year,
		start_date=start_date,
		end_date=end_date,
		billing_cycle=billing_cycle,
	)

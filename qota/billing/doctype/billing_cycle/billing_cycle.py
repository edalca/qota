# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, flt, formatdate, getdate, today

from qota.billing.periods import (
	BILLED as BILLED,
	EXCLUDED as EXCLUDED,
	PENDING as PENDING,
	ContractPeriodEvidence as ContractPeriodEvidence,
	billing_period as billing_period,
	billing_periods_between as billing_periods_between,
)


class BillingCycle(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF
		from qota.billing.doctype.billing_cycle_issue.billing_cycle_issue import BillingCycleIssue

		amended_from: DF.Link | None
		applied_cycle_start_day: DF.Int
		billing_basis: DF.Literal["Flat Rate", "Metered", "All"]
		cycle_change_at: DF.Datetime | None
		cycle_change_reason: DF.SmallText | None
		cycle_change_user: DF.Link | None
		earliest_billing_date: DF.Date | None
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
		is_transition_cycle: DF.Check
		issues: DF.Table[BillingCycleIssue]
		posting_date: DF.Date
		previous_cycle_start_day: DF.Int
		reading_window_days_applied: DF.Int
		reading_window_end: DF.Date | None
		reading_window_start: DF.Date | None
		start_date: DF.Date
		status: DF.Literal["Draft", "Queue", "Pending", "Completed", "Cancelled"]
		total_contracts: DF.Int
		total_generated: DF.Currency
		transition_effective_date: DF.Date | None
	# end: auto-generated types

	def validate(self):
		self.validate_dates()
		self.validate_immutability()
		self.validate_no_overlap_and_continuity()
		self.populate_cycle_metadata()
		self.validate_posting_date()

	def before_submit(self):
		self.validate_dates()
		self.validate_no_overlap_and_continuity()
		self.populate_cycle_metadata()
		self.validate_posting_date()
		self.validate_billing_window()

	def validate_dates(self):
		"""Ensure Start and End dates are logically ordered."""
		if not self.start_date or not self.end_date:
			frappe.throw(_("Please set the Start and End dates for the coverage period."))
		if getdate(self.end_date) < getdate(self.start_date):
			frappe.throw(_("Service End Date cannot be earlier than Service Start Date."))
		if self.is_new() and frappe.db.get_value("Billing Year", self.fiscal_year, "is_closed"):
			frappe.throw(_("Billing Year {0} is closed.").format(self.fiscal_year))

	def validate_immutability(self):
		"""Reject changes to dates or effective bounds once established with readings, bills, or submission."""
		if self.is_new():
			return
		prev = frappe.db.get_value(
			"Billing Cycle",
			self.name,
			[
				"docstatus",
				"start_date",
				"end_date",
				"is_transition_cycle",
				"applied_cycle_start_day",
				"reading_window_days_applied",
			],
			as_dict=True,
		)
		if not prev:
			return
		has_readings = bool(
			frappe.db.exists("Meter Reading", {"billing_cycle": self.name, "docstatus": ["!=", 2]})
		)
		has_bills = bool(
			frappe.db.exists("Monthly Bill", {"billing_cycle": self.name, "docstatus": ["!=", 2]})
		)
		if prev.docstatus != 0 or has_readings or has_bills:
			if (
				str(getdate(prev.start_date)) != str(getdate(self.start_date))
				or str(getdate(prev.end_date)) != str(getdate(self.end_date))
				or cint(prev.is_transition_cycle) != cint(self.is_transition_cycle)
			):
				frappe.throw(
					_(
						"Coverage dates of Billing Cycle {0} cannot be modified once readings, bills, or "
						"submission exist."
					).format(self.name)
				)

	def validate_no_overlap_and_continuity(self):
		"""Ensure zero gaps, duplicates, or overlaps across all non-cancelled Billing Cycles."""
		start_dt = getdate(self.start_date)
		end_dt = getdate(self.end_date)

		existing = frappe.db.sql(
			"""
			SELECT name, start_date, end_date
			FROM `tabBilling Cycle`
			WHERE name != %s AND docstatus != 2
			ORDER BY end_date ASC, start_date ASC
			FOR UPDATE
			""",
			(self.name or "",),
			as_dict=True,
		)
		for row in existing:
			r_start = getdate(row.start_date)
			r_end = getdate(row.end_date)
			if start_dt <= r_end and end_dt >= r_start:
				frappe.throw(
					_(
						"Billing Cycle dates ({0} to {1}) overlap with existing Billing Cycle {2} ({3} to {4})."
					).format(
						formatdate(start_dt),
						formatdate(end_dt),
						row.name,
						formatdate(r_start),
						formatdate(r_end),
					)
				)

		# Must follow immediately after the latest prior cycle
		prior = [r for r in existing if getdate(r.end_date) < start_dt]
		if prior:
			last_end = getdate(prior[-1].end_date)
			expected_start = add_days(last_end, 1)
			if start_dt != expected_start:
				frappe.throw(
					_("Billing Sequence Error: New cycle must start on {0} to maintain continuity.").format(
						formatdate(expected_start)
					)
				)

		# Must precede any strictly later cycle without leaving a gap
		later = [r for r in existing if getdate(r.start_date) > end_dt]
		if later:
			next_start = getdate(later[0].start_date)
			expected_end = add_days(next_start, -1)
			if end_dt != expected_end:
				frappe.throw(
					_("Billing Sequence Error: Cycle must end on {0} before Billing Cycle {1}.").format(
						formatdate(expected_end), later[0].name
					)
				)

	def populate_cycle_metadata(self):
		"""Snapshot effective cycle start day and reading window bounds onto the Billing Cycle."""
		settings = frappe.get_cached_doc("Billing Settings")
		if not self.applied_cycle_start_day:
			self.applied_cycle_start_day = cint(getattr(settings, "cycle_start_day", None) or 1)

		# Freeze window snapshot once readings or bills are linked or once previously submitted
		has_linked_docs = (not self.is_new()) and bool(
			frappe.db.exists("Meter Reading", {"billing_cycle": self.name, "docstatus": ["!=", 2]})
			or frappe.db.exists("Monthly Bill", {"billing_cycle": self.name, "docstatus": ["!=", 2]})
			or self.docstatus == 1
		)

		if not has_linked_docs or self.reading_window_days_applied is None:
			window_days = cint(getattr(settings, "reading_window_days", 0) or 0)
			if window_days < 0:
				window_days = 0
			self.reading_window_days_applied = window_days
		else:
			window_days = cint(self.reading_window_days_applied or 0)

		end_dt = getdate(self.end_date)
		self.reading_window_start = str(add_days(end_dt, 1))
		self.reading_window_end = str(add_days(end_dt, window_days))
		self.earliest_billing_date = str(add_days(end_dt, window_days + 1))

	def validate_posting_date(self):
		"""Restrict future-dating and backdating past Billing Settings limits."""
		curr_today = getdate(today())
		post_dt = getdate(self.posting_date or curr_today)
		if post_dt > curr_today:
			frappe.throw(_("Posting Date cannot be in the future."))

		if self.edit_posting_date:
			limit_days = cint(frappe.db.get_single_value("Billing Settings", "max_backdating_limit_days") or 0)
			earliest_allowed = add_days(curr_today, -limit_days)
			if post_dt < earliest_allowed:
				frappe.throw(
					_(
						"Posting Date is too far in the past. Max allowed backdating is {0} days (Earliest: {1})."
					).format(limit_days, formatdate(earliest_allowed))
				)

	def validate_billing_window(self) -> None:
		"""Block submitting or generating bills before coverage end and reading window completion."""
		curr_today = getdate(today())
		end_dt = getdate(self.end_date)
		if end_dt >= curr_today:
			frappe.throw(
				_("Cannot generate cycle before coverage period finishes on {0}.").format(formatdate(end_dt))
			)

		earliest_dt = getdate(self.earliest_billing_date or add_days(end_dt, cint(self.reading_window_days_applied or 0) + 1))
		if curr_today < earliest_dt:
			frappe.throw(
				_(
					"Technical Window Error: You must wait until {0} to process this cycle, "
					"allowing {1} day(s) after {2} for meter readings."
				).format(
					formatdate(earliest_dt),
					cint(self.reading_window_days_applied or 0),
					formatdate(end_dt),
				)
			)

	def on_submit(self):
		self.db_set("status", "Queue")
		frappe.enqueue(
			method=execute_billing_process,
			billing_cycle_name=self.name,
			queue="long",
			timeout=3600,
			enqueue_after_commit=True,
		)
		frappe.msgprint(_("Process queued for background execution."), alert=True)

	def before_cancel(self):
		"""Protect historical cycles, recorded readings, later cycles, and settled invoices."""
		later = frappe.db.exists(
			"Billing Cycle",
			{"start_date": [">", self.end_date], "docstatus": ["!=", 2], "name": ["!=", self.name]},
		)
		if later:
			frappe.throw(
				_("Cannot cancel Billing Cycle {0} because later Billing Cycle {1} exists.").format(
					self.name, later
				)
			)

		readings = frappe.db.exists(
			"Meter Reading",
			{"billing_cycle": self.name, "docstatus": ["!=", 2]},
		)
		if readings:
			frappe.throw(
				_("Cannot cancel Billing Cycle {0} while linked Meter Readings exist (e.g. {1}).").format(
					self.name, readings
				)
			)

		if frappe.db.exists("DocType", "Billing Regularization Item") and frappe.db.exists(
			"Billing Regularization Item", {"billing_cycle": self.name, "docstatus": 1, "result": "Processed"},
		):
			frappe.throw(_("Cannot cancel a Billing Cycle with executed regularizations."))

		paid_bills = frappe.db.sql(
			"""
			SELECT mb.name
			FROM `tabMonthly Bill` mb
			JOIN `tabDebt Ledger Entry` dle
			  ON dle.reference_doctype = 'Monthly Bill' AND dle.reference_name = mb.name
			WHERE mb.billing_cycle = %s
			  AND mb.docstatus = 1
			  AND (COALESCE(dle.paid_amount, 0) + COALESCE(dle.advance_applied_amount, 0) + COALESCE(dle.refinanced_amount, 0)) > 0
			LIMIT 1
			""",
			(self.name,),
		)
		if paid_bills:
			frappe.throw(
				_(
					"Cannot cancel Billing Cycle {0} because Monthly Bill {1} already has recorded payments, "
					"applied advances, or refinancing."
				).format(self.name, paid_bills[0][0])
			)

	def on_cancel(self):
		self.cancel_generated_bills()
		self.db_set("status", "Cancelled")

	def on_trash(self):
		if frappe.db.exists("Meter Reading", {"billing_cycle": self.name, "docstatus": ["!=", 2]}):
			frappe.throw(_("Cannot delete Billing Cycle {0} with linked Meter Readings.").format(self.name))
		if frappe.db.exists("Monthly Bill", {"billing_cycle": self.name, "docstatus": ["!=", 2]}):
			frappe.throw(_("Cannot delete Billing Cycle {0} with linked Monthly Bills.").format(self.name))

	def cancel_generated_bills(self):
		"""Cancel unpaid submitted Monthly Bills linked to this cycle (atomic rollback of the latest cycle)."""
		bills = frappe.get_all(
			"Monthly Bill",
			filters={"billing_cycle": self.name, "docstatus": 1},
			pluck="name",
		)
		for bill_name in bills:
			doc = frappe.get_doc("Monthly Bill", bill_name)
			doc.cancel()

	@frappe.whitelist(methods=["POST"])
	def get_billing_diagnostics(self):
		"""Run a dry-run simulation to identify pending contracts or configuration issues."""
		frappe.has_permission("Billing Cycle", "read", self.name, throw=True)
		return self.run_billing_engine(is_dry_run=True, only_pending=False)

	@frappe.whitelist(methods=["POST"])
	def process_pending_bills(self):
		"""Generate Monthly Bills exclusively for contracts still pending in this submitted Billing Cycle."""
		if not any(r in frappe.get_roles() for r in ("System Manager", "Billing Manager", "Billing User")):
			frappe.throw(_("Insufficient permissions to process pending bills."), frappe.PermissionError)
		frappe.has_permission("Billing Cycle", "write", self.name, throw=True)
		if self.docstatus != 1:
			frappe.throw(_("Billing Cycle must be submitted before processing pending bills."))
		self.validate_billing_window()
		return self._run_locked_execution(only_pending=True)

	def _run_locked_execution(self, only_pending: bool = True) -> dict:
		"""Run billing under a MariaDB row lock and Redis guard to prevent concurrent double execution."""
		with frappe.cache().lock(f"qota:billing_cycle:{self.name}", timeout=600):
			frappe.db.sql("SELECT name FROM `tabBilling Cycle` WHERE name = %s FOR UPDATE", (self.name,))
			self.reload()
			out = self.run_billing_engine(is_dry_run=False, only_pending=only_pending)
			bill_rows = frappe.db.sql(
				"""
				SELECT grand_total
				FROM `tabMonthly Bill`
				WHERE billing_cycle = %s AND docstatus = 1
				FOR UPDATE
				""",
				(self.name,),
			)
			total_gen = float(sum((Decimal(str(r[0] or 0)) for r in bill_rows), Decimal("0")))
			total_cnt = len(bill_rows)
			new_status = "Pending" if cint(out.get("pending_count", 0)) > 0 else "Completed"
			self.db_set("total_generated", total_gen, update_modified=True)
			self.db_set("total_contracts", total_cnt, update_modified=True)
			self.db_set("status", new_status, update_modified=True)
			frappe.db.commit()
			return {**out, "total_generated": float(total_gen), "total_contracts": total_cnt, "status": new_status}

	def run_billing_engine(self, is_dry_run: bool = True, only_pending: bool = False) -> dict:
		"""Execute consolidated billing calculation and optionally persist bills."""
		from qota.billing.engine import execute_cycle_billing

		return execute_cycle_billing(self, is_dry_run=is_dry_run, only_pending=only_pending)


def execute_billing_process(billing_cycle_name: str):
	"""Background worker entry point to execute a submitted Billing Cycle safely."""
	try:
		cycle = frappe.get_doc("Billing Cycle", billing_cycle_name)
		if cycle.docstatus != 1:
			return
		out = cycle._run_locked_execution(only_pending=True)
		frappe.publish_realtime(
			"billing_cycle_finished",
			{
				"message": _("Finished: {0} bills generated ({1} pending).").format(
					out.get("count", 0), out.get("pending_count", 0)
				),
				"name": cycle.name,
			},
			user=cycle.owner,
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), _("Billing Process Critical Failure"))
		frappe.db.set_value("Billing Cycle", billing_cycle_name, "status", "Pending")
		frappe.publish_realtime(
			"billing_cycle_finished",
			{
				"message": _(
					"An error occurred while processing Billing Cycle {0}. Status set to Pending; "
					"use Process Pending Bills after reviewing Error Logs."
				).format(billing_cycle_name),
				"name": billing_cycle_name,
			},
		)

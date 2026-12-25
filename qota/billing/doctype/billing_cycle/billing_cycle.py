# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import calendar
import json
from datetime import date
from decimal import Decimal

import frappe
from qota.billing.doctype.billing_year.billing_year import closed_interval, resolve_open_year, open_year_filters, lock_calendar, resolve_period_scope, require_issuable_period
from qota.service_management.doctype.service_contract.service_contract import is_open_contract
from frappe import _
from frappe.utils import add_days, add_months, cint, flt, formatdate, getdate, now_datetime, today

from qota.billing.doctype.billing_cycle_issue.billing_cycle_issue import authorize_cycle_issue_replacement
from qota.billing.doctype.billing_settings.billing_settings import (
	compute_cycle_start_day_transition,
	set_cycle_start_day_controlled,
)
from qota.billing.doctype.monthly_bill.monthly_bill import find_overlapping_active_bills, issue_manual_monthly_bill
from qota.billing.periods import (
	BILLED,
	EXCLUDED,
	PENDING,
	ContractPeriodEvidence,
	billing_period,
)
from qota.common.transactions import DocumentWithProtectedChildren, block_document_rename, block_finalized_document_trash, isolated_savepoint
from qota.common.transactions import validate_child_row_provenance

_BILL_ACTION_ROLES = ("System Manager", "Billing Manager", "Billing User")
_CYCLE_MANAGER_ROLES = ("System Manager", "Billing Manager")


class BillingCycle(DocumentWithProtectedChildren):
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

	def before_insert(self):
		self._prelock_calendar_scope()

	def _prelock_calendar_scope(self) -> None:
		"""Acquire canonical L1a locks (Billing Year SHARE -> all active Billing Cycles UPDATE in name ASC)."""
		lock_calendar()
		frappe.db.sql(
			"SELECT name FROM `tabBilling Cycle` WHERE docstatus != 2 ORDER BY name ASC FOR UPDATE"
		)

	def load_from_db(self):
		if self.flags.for_update:
			self._prelock_calendar_scope()
		return super().load_from_db()

	def check_if_latest(self):
		self._prelock_calendar_scope()
		return super().check_if_latest()

	def validate(self):
		validate_child_row_provenance(self, 'issues', 'Billing Cycle Issue', frozen=False)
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

	def onload(self):
		self.set_onload(
			"can_process_pending",
			bool(self.docstatus == 1 and self.status == "Pending" and can_issue_missing_bills()),
		)

	def validate_dates(self):
		"""Ensure Start and End dates are logically ordered."""
		if not self.start_date or not self.end_date:
			frappe.throw(_("Please set the Start and End dates for the coverage period."))
		if getdate(self.end_date) < getdate(self.start_date):
			frappe.throw(_("Service End Date cannot be earlier than Service Start Date."))
		require_issuable_period(self.fiscal_year, self.start_date)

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
			if start_dt != expected_start and not (start_dt > expected_start and closed_interval(expected_start, add_days(start_dt,-1))):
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
			if end_dt != expected_end and not (end_dt < expected_end and closed_interval(add_days(end_dt,1), expected_end)):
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
		require_issuable_period(self.fiscal_year, self.start_date)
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

	def before_rename(self, old, new, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def on_trash(self):
		block_finalized_document_trash(self)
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
		self.reload()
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
		require_issuable_period(self.fiscal_year, self.start_date)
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

	def replace_cycle_issues(self, issues: list[dict], *, is_dry_run: bool = False) -> None:
		"""Owner operation to atomically replace diagnostic Billing Cycle Issue rows."""
		if is_dry_run:
			self.set("issues", [])
			for iss in issues or []:
				self.append("issues", iss)
			if self.docstatus == 0 and self.has_permission("write"):
				self.save()
			return

		with authorize_cycle_issue_replacement(self.name), self._child_writes():
			frappe.db.delete("Billing Cycle Issue", {"parent": self.name, "parenttype": "Billing Cycle"})
			self.set("issues", [])
			for idx, iss in enumerate(issues or [], start=1):
				row = self.append("issues", iss)
				row.parent = self.name
				row.parenttype = "Billing Cycle"
				row.parentfield = "issues"
				row.idx = idx
				row.db_insert()

	def run_billing_engine(self, is_dry_run: bool = True, only_pending: bool = False) -> dict:
		"""Execute consolidated billing calculation and persist diagnostic issues via owner."""
		from qota.billing.engine import execute_cycle_billing

		out = execute_cycle_billing(self, is_dry_run=is_dry_run, only_pending=only_pending)
		issues = out.pop("issues", [])
		self.replace_cycle_issues(issues, is_dry_run=is_dry_run)
		return out


def execute_billing_process(billing_cycle_name: str):
	"""Background worker entry point to execute a submitted Billing Cycle safely."""
	try:
		lock_calendar()
		cycle = frappe.get_doc("Billing Cycle", billing_cycle_name)
		if cycle.docstatus != 1 or resolve_period_scope(cycle.start_date, lock_calendar(), cycle.fiscal_year)[0] != "Open":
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


def evaluate_closure_gate_accrued_periods(
	contract_doc,
	method=None,
	*,
	seal,
	contract,
	closing_dt,
	quantum=None,
	lock: bool = False,
) -> None:
	"""Closure Gate (accrued_periods): verify every accrued billing period up to closing_dt is resolved."""
	for_update = " FOR UPDATE" if lock else ""
	bills = frappe.db.sql(
		f"""
		SELECT name, docstatus, status, billing_cycle, fiscal_year, fiscal_month, start_date, end_date
		FROM `tabMonthly Bill`
		WHERE service_contract = %s
		ORDER BY start_date ASC, name ASC
		{for_update}
		""",
		(contract.name,),
		as_dict=True,
	)
	has_services = bool(frappe.db.exists("Contract Service", {"service_contract": contract.name}))

	reasons: list[str] = []
	indeterminate = False
	evidence = ContractPeriodEvidence(contract.name, lock=lock, bills=bills)

	years = lock_calendar()
	def closed(bill):
		return bool(bill.start_date and resolve_period_scope(bill.start_date, years, bill.fiscal_year)[0] == "Closed")

	draft_bills = [b for b in bills if cint(b.docstatus) == 0 and not closed(b)]
	if draft_bills:
		reasons.append(_("Draft Monthly Bill(s) exist: {0}.").format(", ".join(b.name for b in draft_bills[:5])))

	submitted_bills = [b for b in bills if cint(b.docstatus) == 1]
	for bill in (b for b in bills if cint(b.docstatus) == 2 and not closed(b)):
		if (
			evidence.classify(
				billing_period(
					bill.start_date or contract.start_date,
					bill.end_date or closing_dt,
					cycle=bill.billing_cycle,
					year=bill.fiscal_year,
					month=bill.fiscal_month,
				),
				existing_only=True,
			)["state"]
			not in (BILLED, EXCLUDED)
		):
			reasons.append(
				_("Cancelled Monthly Bill {0} ({1} {2}) has no replacement bill or approved exclusion.").format(
					bill.name, _(bill.fiscal_month), bill.fiscal_year
				)
			)

	if has_services or contract.service_category:
		for period in billing_periods_between(contract.start_date, closing_dt, include_ordinary=True):
			if period["scope"] == "Closed":
				continue
			accrual = {**period, "end_date": min(period["end_date"], closing_dt)}
			resolution = evidence.classify(accrual)
			if resolution["state"] != PENDING:
				continue
			if resolution.get("issue") or period["scope"] != "Open":
				indeterminate = True
				reasons.append(
					resolution.get("issue")
					or _("No Billing Year configured to verify accrued period {0} {1}.").format(
						_(period["month"]),
						period["start_date"].year,
					)
				)
			else:
				reasons.append(
					_("Accrued period {0} {1} has not been billed.").format(
						_(period["month"]),
						period["start_date"].year,
					)
				)

	if not has_services:
		latest_bill_end = max((getdate(b.end_date) for b in submitted_bills if b.end_date), default=None)
		unbilled_readings = frappe.get_all(
			"Meter Reading",
			filters={
				"service_contract": contract.name,
				"docstatus": 1,
				**({"reading_date": [">", latest_bill_end]} if latest_bill_end else {}),
			},
			pluck="name",
		)
		if unbilled_readings:
			indeterminate = True
			reasons.append(
				_("Submitted Meter Reading(s) exist after the last Monthly Bill: {0}.").format(
					", ".join(unbilled_readings[:5])
				)
			)

	if not reasons:
		seal.record("accrued_periods", ok=True, summary={"status": "passed", "reasons": [], "details": {}})
	else:
		status = "indeterminate" if indeterminate else "impediment"
		seal.record(
			"accrued_periods",
			ok=False,
			reason="; ".join(reasons),
			summary={"status": status, "reasons": reasons, "details": {}},
		)


def _find_open_billing_year(target_date: date) -> str:
	by_name = resolve_open_year(target_date)
	if not by_name:
		frappe.throw(
			_(
				"No open Billing Year found covering {0}. Check the corresponding Billing Year."
			).format(formatdate(target_date))
		)
	return str(by_name)


@frappe.whitelist(methods=["POST"])
def preview_cycle_start_day_change(
	new_cycle_start_day: int | str,
	effective_date: str | None = None,
) -> dict:
	"""Preview the transition and first ordinary period for a Cycle Start Day change."""
	if not any(r in frappe.get_roles() for r in _CYCLE_MANAGER_ROLES):
		frappe.throw(
			_("Only Billing Manager or System Manager can preview Cycle Start Day changes."),
			frappe.PermissionError,
		)
	frappe.has_permission("Billing Settings", "read", throw=True)

	cycles = frappe.get_all(
		"Billing Cycle",
		filters={"docstatus": ["!=", 2]},
		fields=["name", "docstatus", "status", "start_date", "end_date"],
		order_by="end_date desc, creation desc",
		limit=1,
	)
	if not cycles:
		frappe.throw(_("No established Billing Cycles exist yet. Edit Cycle Start Day directly on Billing Settings."))

	last_cycle = cycles[0]
	prev_day = cint(frappe.db.get_single_value("Billing Settings", "cycle_start_day") or 1)
	preview = compute_cycle_start_day_transition(
		new_cycle_start_day=cint(new_cycle_start_day),
		previous_cycle_start_day=prev_day,
		last_end_date=last_cycle.end_date,
		effective_date=effective_date or None,
	)
	preview["last_cycle"] = last_cycle.name
	preview["user"] = frappe.session.user
	return preview


def apply_cycle_start_day_change(
	new_cycle_start_day: int | str,
	reason: str,
	effective_date: str | None = None,
) -> dict:
	"""Transactional owner operation (L1a -> L18, no internal commit) for Cycle Start Day changes."""
	clean_reason = (reason or "").strip()
	if not clean_reason:
		frappe.throw(_("A Reason is required to change Cycle Start Day."))
	if not any(r in frappe.get_roles() for r in _CYCLE_MANAGER_ROLES):
		frappe.throw(
			_("Only Billing Manager or System Manager can change Cycle Start Day."),
			frappe.PermissionError,
		)
	frappe.has_permission("Billing Settings", "write", throw=True)
	frappe.has_permission("Billing Cycle", "create", throw=True)

	# Canonical lock order: L1a (Billing Year / Billing Cycle) BEFORE L18 (Billing Settings Single)
	frappe.db.sql("SELECT name FROM `tabBilling Year` ORDER BY name ASC FOR UPDATE")
	cycles = frappe.db.sql(
		"""
		SELECT name, docstatus, status, start_date, end_date, is_transition_cycle
		FROM `tabBilling Cycle`
		WHERE docstatus != 2
		ORDER BY end_date DESC, creation DESC
		FOR UPDATE
		""",
		as_dict=True,
	)
	frappe.db.sql(
		"SELECT field FROM `tabSingles` WHERE doctype = 'Billing Settings' AND field = 'cycle_start_day' FOR UPDATE"
	)

	if not cycles:
		frappe.throw(_("No established Billing Cycles exist yet. Edit Cycle Start Day directly on Billing Settings."))

	blocking = [c for c in cycles if c.docstatus == 0 or c.status == "Queue"]
	if blocking:
		frappe.throw(
			_(
				"Cannot change Cycle Start Day while Draft or queued Billing Cycles exist ({0}). "
				"Submit, finish, or delete them first."
			).format(", ".join(c.name for c in blocking))
		)

	prev_day = cint(frappe.db.get_single_value("Billing Settings", "cycle_start_day") or 1)
	plan = compute_cycle_start_day_transition(
		new_cycle_start_day=cint(new_cycle_start_day),
		previous_cycle_start_day=prev_day,
		last_end_date=cycles[0].end_date,
		effective_date=effective_date or None,
	)

	transition_cycle_name = None
	if plan["transition_needed"]:
		t_start = getdate(plan["transition_start"])
		billing_year = _find_open_billing_year(t_start)
		cycle = frappe.new_doc("Billing Cycle")
		cycle.fiscal_year = billing_year
		cycle.fiscal_month = calendar.month_name[t_start.month]
		cycle.billing_basis = "All"
		cycle.start_date = plan["transition_start"]
		cycle.end_date = plan["transition_end"]
		cycle.posting_date = str(getdate())
		cycle.edit_posting_date = 0
		cycle.is_transition_cycle = 1
		cycle.previous_cycle_start_day = prev_day
		cycle.applied_cycle_start_day = plan["new_cycle_start_day"]
		cycle.transition_effective_date = plan["effective_date"]
		cycle.cycle_change_reason = clean_reason
		cycle.cycle_change_user = frappe.session.user
		cycle.cycle_change_at = now_datetime()
		cycle.insert()
		transition_cycle_name = cycle.name

	set_cycle_start_day_controlled(
		plan["new_cycle_start_day"],
		previous_cycle_start_day=prev_day,
		effective_date=plan["effective_date"],
		reason=clean_reason,
		transition_cycle_name=transition_cycle_name,
	)
	plan["transition_cycle"] = transition_cycle_name
	plan["user"] = frappe.session.user
	plan["reason"] = clean_reason
	return plan


@frappe.whitelist(methods=["POST"])
def change_cycle_start_day(
	new_cycle_start_day: int | str,
	reason: str,
	effective_date: str | None = None,
) -> dict:
	"""Controlled RPC to change Cycle Start Day and create the contiguous transition Billing Cycle."""
	return apply_cycle_start_day_change(
		new_cycle_start_day=new_cycle_start_day,
		reason=reason,
		effective_date=effective_date,
	)


@frappe.whitelist(methods=["GET", "POST"])
def get_period_defaults(fiscal_year: str, fiscal_month: str, use_cycle_continuity: bool = False) -> dict:
	"""Provide the dates for the selected billing period to the Desk forms."""
	frappe.has_permission("Billing Year", "read", doc=fiscal_year, throw=True)
	frappe.has_permission("Billing Settings", "read", throw=True)
	if use_cycle_continuity:
		next_cycle = get_next_cycle_defaults()
		if next_cycle["has_existing_cycles"]:
			return {"start_date": next_cycle["suggested_start_date"], "end_date": next_cycle["suggested_end_date"]}
	months = {name: number for number, name in enumerate(calendar.month_name) if number}
	if fiscal_month not in months:
		frappe.throw(_("Invalid fiscal month."))
	year = cint(frappe.db.get_value("Billing Year", fiscal_year, "year_name"))
	start_day = cint(frappe.db.get_single_value("Billing Settings", "cycle_start_day")) or 1
	start = date(year, months[fiscal_month], start_day)
	return {"start_date": start, "end_date": add_days(add_months(start, 1), -1)}


@frappe.whitelist(methods=["GET", "POST"])
def get_next_cycle_defaults() -> dict:
	"""Return continuity defaults for Billing Settings lock UI and new Billing Cycle creation."""
	frappe.has_permission("Billing Settings", "read", throw=True)
	settings = frappe.get_single("Billing Settings")
	start_day = cint(settings.cycle_start_day or 1)

	last_cycle = frappe.get_all(
		"Billing Cycle",
		filters={"docstatus": ["!=", 2]},
		fields=["name", "end_date", "start_date", "docstatus", "status"],
		order_by="end_date desc, creation desc",
		limit=1,
	)
	has_existing = bool(last_cycle)
	last_end = getdate(last_cycle[0].end_date) if has_existing else None

	if last_end is not None:
		sug_start = add_days(last_end, 1)
		if sug_start.day == start_day:
			sug_end = add_days(add_months(sug_start, 1), -1)
		elif sug_start.day < start_day:
			sug_end = add_days(date(sug_start.year, sug_start.month, start_day), -1)
		else:
			nm = add_months(date(sug_start.year, sug_start.month, 1), 1)
			sug_end = add_days(date(nm.year, nm.month, start_day), -1)
	else:
		curr = getdate(today())
		if curr.day >= start_day:
			curr_ord = date(curr.year, curr.month, start_day)
		else:
			pm = add_days(date(curr.year, curr.month, 1), -1)
			curr_ord = date(pm.year, pm.month, start_day)
		sug_start = add_months(curr_ord, -1)
		sug_end = add_days(curr_ord, -1)

	return {
		"has_existing_cycles": has_existing,
		"cycle_start_day": start_day,
		"last_cycle": last_cycle[0].name if has_existing else None,
		"last_cycle_end_date": str(last_end) if last_end else None,
		"suggested_start_date": str(sug_start),
		"suggested_end_date": str(sug_end),
		"suggested_month": calendar.month_name[sug_start.month],
	}


@frappe.whitelist(methods=["GET", "POST"])
def get_billing_gaps() -> list[dict]:
	"""Identify submitted contracts missed during ready submitted Billing Cycles in open Billing Years."""
	frappe.has_permission("Monthly Bill", "read", throw=True)
	curr_today = getdate(today())
	open_years = frappe.get_list("Billing Year", filters=open_year_filters(), pluck="name")
	if not open_years:
		return []

	cycles = frappe.get_list(
		"Billing Cycle",
		filters={
			"status": ["in", ["Pending", "Completed"]],
			"fiscal_year": ["in", open_years],
			"docstatus": 1,
		},
		fields=[
			"name",
			"fiscal_year",
			"fiscal_month",
			"start_date",
			"end_date",
			"earliest_billing_date",
			"reading_window_days_applied",
		],
		order_by="start_date asc",
	)
	if not cycles:
		return []

	contracts = frappe.get_list(
		"Service Contract",
		filters={"status": ["in", ["Active", "Suspended"]], "docstatus": 1},
		fields=["name", "full_name", "start_date"],
	)

	evidence_by_contract = {c.name: ContractPeriodEvidence(c.name) for c in contracts}
	gaps = []
	for cycle in cycles:
		earliest = getdate(
			cycle.earliest_billing_date or add_days(cycle.end_date, cint(cycle.reading_window_days_applied or 0) + 1)
		)
		if earliest > curr_today:
			continue
		period = billing_period(
			cycle.start_date,
			cycle.end_date,
			cycle=cycle.name,
			year=cycle.fiscal_year,
			month=cycle.fiscal_month,
		)
		for contract in contracts:
			if getdate(contract.start_date) > period["end_date"]:
				continue
			resolution = evidence_by_contract[contract.name].classify(period)
			if resolution["state"] != PENDING:
				continue
			gaps.append(
				{
					"contract": contract.name,
					"full_name": contract.full_name,
					"billing_cycle": cycle.name,
					"year": cycle.fiscal_year,
					"month": cycle.fiscal_month,
					"start_date": str(period["start_date"]),
					"end_date": str(period["end_date"]),
					"period": _("{0} {1}").format(_(cycle.fiscal_month), cycle.fiscal_year),
					"issue": resolution.get("issue"),
				}
			)

	return gaps


def can_issue_missing_bills() -> bool:
	return (
		bool(set(frappe.get_roles()).intersection(_BILL_ACTION_ROLES))
		and frappe.has_permission("Monthly Bill", "create")
		and frappe.has_permission("Monthly Bill", "submit")
	)


def require_missing_bill_issuer() -> None:
	if not can_issue_missing_bills():
		frappe.throw(_("Insufficient permissions for billing operations."), frappe.PermissionError)


@frappe.whitelist(methods=["POST"])
def generate_bills_and_link_advances(gap_list):
	"""Generate and submit missing Monthly Bills identified by get_billing_gaps."""
	require_missing_bill_issuer()

	if isinstance(gap_list, str):
		gap_list = json.loads(gap_list)

	gap_list.sort(key=lambda g: str(g.get("start_date") or ""))
	success_count = 0
	for gap in gap_list:
		sp_name = f"gap_bill_{success_count}"
		try:
			with isolated_savepoint(sp_name):
				issue_manual_monthly_bill(
					service_contract=gap.get("contract"),
					billing_cycle=gap.get("billing_cycle"),
					fiscal_year=gap.get("year"),
					fiscal_month=gap.get("month"),
					start_date=gap.get("start_date"),
					end_date=gap.get("end_date"),
					posting_date=today(),
				)
			success_count += 1
		except Exception as exc:
			frappe.log_error(f"Gap Error {gap.get('contract')}: {exc!s}", "Billing")

	return _("Successfully generated {0} bills.").format(success_count)


@frappe.whitelist(methods=["GET", "POST"])
def get_missing_periods_for_contract(contract, from_date, to_date):
	"""Return unbilled periods between `from_date` and `to_date` eligible for billing."""
	frappe.has_permission("Monthly Bill", "read", throw=True)
	frappe.has_permission("Service Contract", "read", doc=contract, throw=True)

	start = getdate(from_date)
	end = getdate(to_date)
	if start > end:
		frappe.throw(_("From date must be before To date."))

	contract_doc = frappe.get_doc("Service Contract", contract)
	if not is_open_contract(contract_doc):
		return []
	open_years = set(frappe.get_all("Billing Year", filters=open_year_filters(), pluck="name"))
	curr_today = getdate(today())
	evidence = ContractPeriodEvidence(contract)
	missing = []
	for period in billing_periods_between(start, end, include_ordinary=True):
		if (
			period["year"] not in open_years
			or getdate(period["earliest_billing_date"]) > curr_today
			or period["end_date"] < getdate(contract_doc.start_date)
		):
			continue
		resolution = evidence.classify(period)
		if resolution["state"] != PENDING:
			continue
		p_start = period["start_date"]
		missing.append(
			{
				"billing_cycle": period["billing_cycle"],
				"year": period["year"],
				"year_num": p_start.year,
				"month": period["month"],
				"month_num": list(calendar.month_name).index(period["month"]),
				"period": _("{0} {1}").format(_(period["month"]), p_start.year),
				"start_date": str(p_start),
				"end_date": str(period["end_date"]),
				"issue": resolution.get("issue"),
			}
		)
	return missing


@frappe.whitelist(methods=["POST"])
def generate_bills_for_periods(contract, periods):
	"""Generate Monthly Bills chronologically for selected missing periods."""
	require_missing_bill_issuer()

	if isinstance(periods, str):
		periods = json.loads(periods)

	periods.sort(
		key=lambda p: (
			str(p.get("start_date") or ""),
			int(p.get("year_num") or 0),
			int(p.get("month_num") or 0),
		)
	)

	success_count = 0
	errors = []

	for p in periods:
		sp_name = f"gen_period_{success_count}_{len(errors)}"
		try:
			with isolated_savepoint(sp_name):
				issue_manual_monthly_bill(
					service_contract=contract,
					billing_cycle=p.get("billing_cycle"),
					fiscal_year=p["year"],
					fiscal_month=p["month"],
					start_date=p["start_date"],
					end_date=p["end_date"],
					posting_date=today(),
				)
			success_count += 1
		except Exception as exc:
			errors.append(f"{p.get('period')}: {exc!s}")
			frappe.log_error(f"Bill generation error {contract} {p.get('period')}: {exc!s}", "Billing")

	msg = _("Successfully generated {0} bill(s).").format(success_count)
	if errors:
		msg += " " + _("Errors: {0}").format(", ".join(errors))
	return msg


def lock_billing_cycles(cycle_names) -> tuple[str, ...]:
	"""Lock Billing Cycle rows in ascending name order (`L1a`)."""
	names = tuple(sorted({str(cycle).strip() for cycle in (cycle_names or ()) if cycle and str(cycle).strip()}))
	if names:
		frappe.db.sql(
			"SELECT name FROM `tabBilling Cycle` WHERE name IN %s ORDER BY name FOR UPDATE",
			(names,),
		)
	return names


def get_contiguous_cycle_range(
	first_cycle: str,
	last_cycle: str | None = None,
	*,
	for_update: bool = False,
) -> list[str]:
	"""Validate and return a chronological, gap-free range of non-cancelled Billing Cycle names."""
	first = frappe.get_doc("Billing Cycle", first_cycle, for_update=for_update)
	last = frappe.get_doc("Billing Cycle", last_cycle or first.name, for_update=for_update)
	if first.docstatus == 2 or last.docstatus == 2 or first.start_date > last.start_date:
		frappe.throw(_("Select a valid, chronological range of Billing Cycles."))
	cycles = frappe.get_all(
		"Billing Cycle",
		filters={"start_date": ["between", [first.start_date, last.start_date]], "docstatus": ["!=", 2]},
		fields=["name", "start_date", "end_date"],
		order_by="start_date, name",
	)
	if any(add_days(previous.end_date, 1) != current.start_date for previous, current in zip(cycles, cycles[1:])):
		frappe.throw(_("The range contains missing or overlapping Billing Cycles."))
	return [cycle.name for cycle in cycles]


def get_cycle_transition_metadata(cycle_name: str | None):
	"""Return transition-cycle flags for gross billing recalculation."""
	if not cycle_name:
		return None
	return frappe.db.get_value(
		"Billing Cycle",
		cycle_name,
		["is_transition_cycle", "previous_cycle_start_day"],
		as_dict=True,
	)


def get_verified_historical_cycle(
	cycle_name: str | None,
	start_date,
	end_date,
	*,
	requires_transition: bool = False,
) -> tuple[object | None, str | None]:
	"""Verify original Billing Cycle date boundaries and transition metadata for historical repricing."""
	start_dt, end_dt = getdate(start_date), getdate(end_date)
	cycle = (
		frappe.db.get_value(
			"Billing Cycle",
			cycle_name,
			["start_date", "end_date", "is_transition_cycle", "previous_cycle_start_day"],
			as_dict=True,
		)
		if cycle_name
		else None
	)
	if cycle_name and (not cycle or (getdate(cycle.start_date), getdate(cycle.end_date)) != (start_dt, end_dt)):
		return None, "missing_cycle_dates"
	if not cycle and requires_transition:
		return None, "missing_transition_cycle"
	return cycle, None


def project_contract_advance_billing_periods(
	contract_name: str,
	*,
	qty: int = 12,
	ignore_existing: bool = False,
	evaluation_date=None,
) -> dict:
	"""Owner calendar and consolidated billing projection for future contract advance periods."""
	from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
	from qota.billing.doctype.monthly_bill.monthly_bill import (
		get_pending_billing_periods,
		project_monthly_billing_breakdown,
	)
	from qota.common.dates import local_today
	from qota.common.money import to_decimal

	contract = frappe.get_doc("Service Contract", contract_name)
	as_of = getdate(evaluation_date or local_today())
	dated_years = frappe.get_all(
		"Billing Year",
		filters=open_year_filters(),
		fields=["name", "year_name", "start_date", "end_date"],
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
	if not ignore_existing and (not is_open_contract(contract)):
		return {"periods": [], "status": "no_periods"}

	start_day = cint(frappe.db.get_single_value("Billing Settings", "cycle_start_day")) or 1
	contract_start = getdate(contract.start_date)
	contract_end = getdate(contract.end_date) if contract.end_date else None
	candidates = []
	for year in dated_years:
		year_number = int(year.year_name)
		for number in range(1, 13):
			month = calendar.month_name[number]
			period = f"{number:02d}-{year_number:04d}"
			cycle = cycles.get((year.name, month))
			start = getdate(cycle.start_date) if cycle else date(year_number, number, start_day)
			end = getdate(cycle.end_date) if cycle else add_days(add_months(start, 1), -1)
			if not ignore_existing and (
				start <= as_of
				or end < contract_start
				or (contract_end and start > contract_end)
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
		advances.append(
			{
				"billing_period": period,
				"month_num": number,
				"month_label": f"{_(month)} {year_number}",
				"year": year_number,
				"due_date": as_of,
				"amount": float(amount),
				"discount_amount": frappe.utils.flt(breakdown.get("discount_amount")),
				"description": _("Estimated Future Period: {0}").format(f"{_(month)} {year_number}"),
				"billing_details": list(breakdown.get("detailed_items") or []),
				"currency_precision": precision,
				"is_rate_adjustment": False,
			}
		)
	status = "incomplete" if incomplete else "available" if advances else "no_periods"
	return {"periods": advances, "status": status}


def _compute_next_period(last_end_date: date | None, curr_today: date, cycle_start_day: int) -> tuple[date, date]:
	"""Compute the contiguous next billing period based on last_end_date or cycle_start_day."""
	if last_end_date is not None:
		start_dt = add_days(last_end_date, 1)
		if start_dt.day == cycle_start_day:
			end_dt = add_days(add_months(start_dt, 1), -1)
		else:
			# Snap next ordinary boundary strictly after start_dt
			if start_dt.day < cycle_start_day:
				next_ord = date(start_dt.year, start_dt.month, cycle_start_day)
			else:
				nm = add_months(date(start_dt.year, start_dt.month, 1), 1)
				next_ord = date(nm.year, nm.month, cycle_start_day)
			end_dt = add_days(next_ord, -1)
		return start_dt, end_dt

	# Initial cycle when no prior Billing Cycle exists
	if curr_today.day >= cycle_start_day:
		curr_ord_start = date(curr_today.year, curr_today.month, cycle_start_day)
	else:
		prev_month_end = add_days(date(curr_today.year, curr_today.month, 1), -1)
		curr_ord_start = date(prev_month_end.year, prev_month_end.month, cycle_start_day)
	start_dt = add_months(curr_ord_start, -1)
	end_dt = add_days(curr_ord_start, -1)
	return start_dt, end_dt


def _process_existing_cycles(curr_today: date) -> None:
	"""Submit ready Draft cycles and re-attempt pending submitted cycles in open years."""
	open_years = frappe.get_all("Billing Year", filters=open_year_filters(), pluck="name")
	if not open_years:
		return
	draft_cycles = frappe.get_all(
		"Billing Cycle",
		filters={"docstatus": 0, "fiscal_year": ["in", open_years]},
		fields=["name", "earliest_billing_date", "end_date", "reading_window_days_applied"],
		order_by="start_date asc",
	)
	for dc in draft_cycles:
		earliest = earliest_billing_date(dc)
		if earliest <= curr_today:
			try:
				doc = frappe.get_doc("Billing Cycle", dc.name)
				doc.posting_date = str(curr_today)
				doc.submit()
				frappe.db.commit()
			except Exception:
				frappe.db.rollback()
				frappe.log_error(
					title=_("Auto Billing: Draft Cycle Submission Failed ({0})").format(dc.name),
					message=frappe.get_traceback(),
				)

	pending_cycles = frappe.get_all(
		"Billing Cycle",
		filters={"docstatus": 1, "status": "Pending", "fiscal_year": ["in", open_years]},
		fields=["name", "earliest_billing_date", "end_date", "reading_window_days_applied"],
		order_by="start_date asc",
	)
	for pc in pending_cycles:
		earliest = earliest_billing_date(pc)
		if earliest <= curr_today:
			try:
				doc = frappe.get_doc("Billing Cycle", pc.name)
				doc.process_pending_bills()
				frappe.db.commit()
			except Exception:
				frappe.db.rollback()
				frappe.log_error(
					title=_("Auto Billing: Pending Cycle Processing Failed ({0})").format(pc.name),
					message=frappe.get_traceback(),
				)


def run_scheduled_billing(curr_today: date):
	"""
	Scheduled billing job:
	1. Process Pending and due Draft Billing Cycles (preserving chronological backlog).
	2. Create and submit the next contiguous Billing Cycle once its reading window finishes.
	"""
	settings = frappe.get_doc("Billing Settings")
	if not getattr(settings, "auto_billing_enabled", False):
		return

	_process_existing_cycles(curr_today)

	if frappe.db.exists("Billing Cycle", {"docstatus": 0, "fiscal_year": ["in",
			frappe.get_all("Billing Year", filters=open_year_filters(), pluck="name")]}):
		# Do not advance past an unsubmitted Draft cycle
		return

	last_cycle = frappe.get_all(
		"Billing Cycle",
		filters={"docstatus": 1},
		fields=["name", "end_date"],
		order_by="end_date desc",
		limit=1,
	)
	last_end = getdate(last_cycle[0].end_date) if last_cycle else None
	cycle_start_day = cint(getattr(settings, "cycle_start_day", None) or 1)
	window_days = max(cint(getattr(settings, "reading_window_days", None) or 0), 0)

	start_dt, end_dt = _compute_next_period(last_end, curr_today, cycle_start_day)
	years = lock_calendar()
	while start_dt <= curr_today and resolve_period_scope(start_dt, years)[0] == "Closed":
		start_dt, end_dt = _compute_next_period(end_dt, curr_today, cycle_start_day)
	earliest_billing_dt = add_days(end_dt, window_days + 1)
	if curr_today < earliest_billing_dt:
		return

	billing_year = resolve_open_year(start_dt)
	if not billing_year:
		frappe.log_error(
			title=_("Auto Billing: Billing Year Not Found"),
			message=_("No open Billing Year found for period starting {0}.").format(start_dt),
		)
		return

	try:
		cycle = frappe.new_doc("Billing Cycle")
		cycle.fiscal_year = billing_year
		cycle.fiscal_month = calendar.month_name[start_dt.month]
		cycle.billing_basis = "All"
		cycle.start_date = str(start_dt)
		cycle.end_date = str(end_dt)
		cycle.posting_date = str(curr_today)
		cycle.edit_posting_date = 0
		cycle.insert()
		cycle.submit()
		frappe.db.commit()
	except Exception:
		frappe.db.rollback()
		frappe.log_error(
			title=_("Auto Billing: Cycle Creation Failed"),
			message=frappe.get_traceback(),
		)


_CYCLE_FIELDS = (
	"name", "fiscal_year", "fiscal_month", "start_date", "end_date", "docstatus", "status", "billing_basis",
	"earliest_billing_date", "reading_window_days_applied", "reading_window_start", "is_transition_cycle",
)


def earliest_billing_date(cycle):
	return getdate(cycle.earliest_billing_date or add_days(cycle.end_date, cint(cycle.reading_window_days_applied) + 1))


def get_recent_visible_cycles(today):
	from qota.common.home import read_rows

	return read_rows("Billing Cycle", _CYCLE_FIELDS,
		{"docstatus": ["!=", 2], "start_date": ["<=", today]},
		order_by="start_date desc, name desc", limit_page_length=2)


def get_visible_due_cycles(from_date, to_date, today):
	from qota.common.home import read_rows

	years = read_rows("Billing Year", ("name",), open_year_filters(), order_by=None, limit_page_length=0)
	if years is None:
		return None
	filters = {"docstatus": 1, "status": ["in", ["Pending", "Completed"]],
		"fiscal_year": ["in", [row.name for row in years]]}
	if from_date:
		filters["end_date"] = [">=", getdate(from_date)]
	if to_date:
		filters["start_date"] = ["<=", getdate(to_date)]
	cycles = read_rows("Billing Cycle", _CYCLE_FIELDS, filters,
		order_by="start_date, name", limit_page_length=0) if years else []
	if cycles is None:
		return None
	return [cycle for cycle in cycles if earliest_billing_date(cycle) <= today]


def billing_periods_between(start, end, *, include_ordinary: bool = False) -> list[dict]:
	"""Use established cycles and, where requested, complete gaps with ordinary periods."""
	start, end = getdate(start), getdate(end)
	cycles = frappe.db.sql(
		"""SELECT name,start_date,end_date,fiscal_year,fiscal_month,earliest_billing_date,
			reading_window_days_applied,docstatus,status FROM `tabBilling Cycle`
			WHERE docstatus!=2 AND start_date<=%s AND end_date>=%s
			ORDER BY start_date,name LOCK IN SHARE MODE""", (end,start), as_dict=True)
	issues = set(frappe.db.sql(
		"""SELECT DISTINCT parent FROM `tabBilling Cycle Issue` WHERE parent IN %s
		AND issue_code NOT IN ('NO_BILLABLE_DAYS','PERIOD_EXCLUDED','ALREADY_BILLED')
		LOCK IN SHARE MODE""", ([c.name for c in cycles],), pluck=True)) if cycles else set()
	periods = [
		{
			**billing_period(c.start_date, c.end_date, cycle=c.name, year=c.fiscal_year, month=c.fiscal_month),
			"earliest_billing_date": earliest_billing_date(c),
			"docstatus": c.docstatus,
			"status": c.status,
		}
		for c in cycles
	]
	if not include_ordinary:
		return periods

	settings = frappe.get_cached_doc("Billing Settings")
	start_day = cint(settings.cycle_start_day or 1)
	if not 1 <= start_day <= 28:
		frappe.throw(_("Billing Settings cycle_start_day ({0}) is invalid.").format(start_day))
	years = lock_calendar()
	window = max(cint(settings.reading_window_days), 0)
	cursor = date(start.year, start.month, start_day)
	if cursor > start:
		cursor = getdate(add_months(cursor, -1))
	for established in [*periods, None]:
		while cursor <= end and (established is None or cursor < established["start_date"]):
			boundary = date(cursor.year, cursor.month, start_day)
			if boundary <= cursor:
				boundary = getdate(add_months(boundary, 1))
			period_end = add_days(boundary, -1)
			if established is not None and period_end >= established["start_date"]:
				period_end = add_days(established["start_date"], -1)
			if period_end >= start:
				periods.append({
					**billing_period(cursor, period_end, year=resolve_period_scope(cursor, years)[1],
						month=calendar.month_name[cursor.month]),
					"earliest_billing_date": add_days(period_end, window + 1),
				})
			cursor = add_days(period_end, 1)
		if established is not None:
			cursor = max(cursor, add_days(established["end_date"], 1))
	for period in periods:
		period["scope"] = resolve_period_scope(period["start_date"], years, period["year"])[0]
		period["processed"] = not period["billing_cycle"] or (
			period["docstatus"] == 1 and period["status"] == "Completed" and period["billing_cycle"] not in issues
		)
	return sorted(periods, key=lambda period: period["start_date"])


def validate_issuance_sequence(doc, method=None):
	"""Veto out-of-order issuance, including uncovered intervals without a cycle."""
	start = getdate(doc.start_date)
	contract = frappe.db.get_value("Service Contract", doc.service_contract, "start_date")
	if getdate(contract) >= start:
		return
	periods = billing_periods_between(contract, add_days(start, -1), include_ordinary=True)
	evidence = ContractPeriodEvidence(doc.service_contract, lock=True)
	for period in periods:
		if period["end_date"] >= start or period["scope"] == "Closed":
			continue
		result = evidence.classify(period)
		if result["state"] == PENDING or (period["scope"] != "Open" and result["state"] in (BILLED, EXCLUDED)):
			frappe.throw(_("Billing Continuity Error: Missing Monthly Bill for prior cycle {0} ({1} to {2}).").format(
				period["billing_cycle"] or period["month"], formatdate(period["start_date"]), formatdate(period["end_date"])
			))


def validate_service_reconnection(doc, method=None, *, effective_date):
	"""A new active interval cannot silently change an existing bill or an excluded period."""
	contract = doc.service_contract
	bills = find_overlapping_active_bills(contract, None, effective_date, date.max, for_update=True)
	if bills:
		frappe.throw(_("The selected date range overlaps with an existing Monthly Bill: {0}").format(bills[0]))
	evidence = ContractPeriodEvidence(contract, bills=[], lock=True)
	if evidence.exclusions:
		for period in billing_periods_between(effective_date, getdate(today()), include_ordinary=True):
			if evidence.classify(period, existing_only=True)["state"] == EXCLUDED:
				frappe.throw(_("An approved regularization excludes this period."))

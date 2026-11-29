# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import calendar
from datetime import date

import frappe
from frappe import _
from frappe.utils import add_days, add_months, cint, getdate, today


def _resolve_billing_year(target_date: date) -> str | None:
	"""Locate an open Billing Year covering target_date (or matching year)."""
	by_name = frappe.db.get_value(
		"Billing Year",
		{
			"is_closed": 0,
			"start_date": ["<=", str(target_date)],
			"end_date": [">=", str(target_date)],
		},
		"name",
	)
	if by_name:
		return str(by_name)
	return frappe.db.get_value(
		"Billing Year",
		{"year_name": target_date.year, "is_closed": 0},
		"name",
	)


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
	open_years = frappe.get_all("Billing Year", filters={"is_closed": 0}, pluck="name")
	if not open_years:
		return
	draft_cycles = frappe.get_all(
		"Billing Cycle",
		filters={"docstatus": 0, "fiscal_year": ["in", open_years]},
		fields=["name", "earliest_billing_date", "end_date", "reading_window_days_applied"],
		order_by="start_date asc",
	)
	for dc in draft_cycles:
		earliest = getdate(
			dc.earliest_billing_date
			or add_days(dc.end_date, cint(dc.reading_window_days_applied or 0) + 1)
		)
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
		earliest = getdate(
			pc.earliest_billing_date
			or add_days(pc.end_date, cint(pc.reading_window_days_applied or 0) + 1)
		)
		if earliest <= curr_today:
			try:
				doc = frappe.get_doc("Billing Cycle", pc.name)
				doc._run_locked_execution(only_pending=True)
				frappe.db.commit()
			except Exception:
				frappe.db.rollback()
				frappe.log_error(
					title=_("Auto Billing: Pending Cycle Processing Failed ({0})").format(pc.name),
					message=frappe.get_traceback(),
				)


def run_monthly_billing_cycle():
	"""
	Scheduled billing job:
	1. Process Pending and due Draft Billing Cycles (preserving chronological backlog).
	2. Create and submit the next contiguous Billing Cycle once its reading window finishes.
	"""
	settings = frappe.get_doc("Billing Settings")
	if not getattr(settings, "auto_billing_enabled", False):
		return

	curr_today = getdate(today())
	_process_existing_cycles(curr_today)

	if frappe.db.exists("Billing Cycle", {"docstatus": 0}):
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
	earliest_billing_dt = add_days(end_dt, window_days + 1)
	if curr_today < earliest_billing_dt:
		return

	billing_year = _resolve_billing_year(start_dt)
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
		cycle.insert(ignore_permissions=True)
		cycle.submit()
		frappe.db.commit()
	except Exception:
		frappe.db.rollback()
		frappe.log_error(
			title=_("Auto Billing: Cycle Creation Failed"),
			message=frappe.get_traceback(),
		)

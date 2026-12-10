# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Consolidated Billing API & UI Projection Helpers."""

import calendar
import json
from datetime import date
from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import add_days, add_months, cint, getdate, today

from qota.billing.engine import build_contract_bill_payload
from qota.billing.periods import PENDING, ContractPeriodEvidence, billing_period, billing_periods_between
from qota.common.money import get_currency_quantum


_BILL_ACTION_ROLES = ("System Manager", "Billing Manager", "Billing User")


def _require_billing_actor():
	if not any(r in frappe.get_roles() for r in _BILL_ACTION_ROLES):
		frappe.throw(_("Insufficient permissions for billing operations."), frappe.PermissionError)


@frappe.whitelist(methods=["GET", "POST"])
def get_monthly_billing_breakdown(contract_name, billing_month, billing_year, start_date, end_date, billing_cycle=None):
	"""
	Read-only consolidated billing breakdown adapter for advance projections and coupon books.
	Delegates directly to the Decimal billing engine in projection mode.
	"""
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


@frappe.whitelist(methods=["GET", "POST"])
def get_annual_payment_projection(contract_name: str, billing_year: str) -> dict:
	"""Compute an annual consolidated projection across the 12 periods of `billing_year`."""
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
		"services": services,
		"periods": periods,
		"annual_total": float(annual_total),
		"currency_precision": get_currency_quantum()[1],
	}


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
def get_billing_gaps():
	"""
	Identify submitted contracts missed during ready submitted Billing Cycles in open Billing Years,
	respecting active Contract Service days and reading windows.
	"""
	frappe.has_permission("Monthly Bill", "read", throw=True)
	curr_today = getdate(today())
	open_years = frappe.get_list("Billing Year", filters={"is_closed": 0}, pluck="name")
	if not open_years:
		return []

	cycles = frappe.get_list(
		"Billing Cycle",
		filters={
			"status": ["in", ["Pending", "Completed"]],
			"fiscal_year": ["in", open_years],
			"docstatus": 1,
		},
		fields=["name", "fiscal_year", "fiscal_month", "start_date", "end_date", "earliest_billing_date", "reading_window_days_applied"],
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
			cycle.earliest_billing_date
			or add_days(cycle.end_date, cint(cycle.reading_window_days_applied or 0) + 1)
		)
		if earliest > curr_today:
			continue
		period = billing_period(
			cycle.start_date, cycle.end_date, cycle=cycle.name, year=cycle.fiscal_year, month=cycle.fiscal_month,
		)
		for contract in contracts:
			if getdate(contract.start_date) > period["end_date"]:
				continue
			resolution = evidence_by_contract[contract.name].classify(period)
			if resolution["state"] != PENDING:
				continue
			gaps.append({
				"contract": contract.name,
				"full_name": contract.full_name,
				"billing_cycle": cycle.name,
				"year": cycle.fiscal_year,
				"month": cycle.fiscal_month,
				"start_date": str(period["start_date"]),
				"end_date": str(period["end_date"]),
				"period": _("{0} {1}").format(_(cycle.fiscal_month), cycle.fiscal_year),
				"issue": resolution.get("issue"),
			})

	return gaps


@frappe.whitelist(methods=["POST"])
def generate_bills_and_link_advances(gap_list):
	"""Generate and submit missing Monthly Bills identified by get_billing_gaps."""
	_require_billing_actor()
	frappe.has_permission("Monthly Bill", "create", throw=True)
	frappe.has_permission("Monthly Bill", "submit", throw=True)

	if isinstance(gap_list, str):
		gap_list = json.loads(gap_list)

	gap_list.sort(key=lambda g: str(g.get("start_date") or ""))
	success_count = 0
	for gap in gap_list:
		sp_name = f"gap_bill_{success_count}"
		frappe.db.savepoint(sp_name)
		try:
			bill = frappe.new_doc("Monthly Bill")
			bill.service_contract = gap.get("contract")
			bill.billing_cycle = gap.get("billing_cycle")
			bill.fiscal_year = gap.get("year")
			bill.fiscal_month = gap.get("month")
			bill.start_date = gap.get("start_date")
			bill.end_date = gap.get("end_date")
			bill.posting_date = today()
			bill.insert()
			bill.submit()
			frappe.db.release_savepoint(sp_name)
			success_count += 1
		except Exception as exc:
			frappe.db.rollback(save_point=sp_name)
			frappe.log_error(f"Gap Error {gap.get('contract')}: {exc!s}", "Billing")

	return _("Successfully generated {0} bills.").format(success_count)


@frappe.whitelist(methods=["GET", "POST"])
def get_missing_periods_for_contract(contract, from_date, to_date):
	"""
	Return unbilled periods between `from_date` and `to_date` eligible for billing
	using established Billing Cycles as source of truth when available.
	"""
	frappe.has_permission("Monthly Bill", "read", throw=True)
	frappe.has_permission("Service Contract", "read", doc=contract, throw=True)

	start = getdate(from_date)
	end = getdate(to_date)
	if start > end:
		frappe.throw(_("From date must be before To date."))

	contract_doc = frappe.get_doc("Service Contract", contract)
	if cint(contract_doc.docstatus) != 1 or contract_doc.status in ("Closed", "Cancelled"):
		return []
	open_years = set(frappe.get_all("Billing Year", filters={"is_closed": 0}, pluck="name"))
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
		missing.append({
			"billing_cycle": period["billing_cycle"],
			"year": period["year"],
			"year_num": p_start.year,
			"month": period["month"],
			"month_num": list(calendar.month_name).index(period["month"]),
			"period": _("{0} {1}").format(_(period["month"]), p_start.year),
			"start_date": str(p_start),
			"end_date": str(period["end_date"]),
			"issue": resolution.get("issue"),
		})
	return missing


@frappe.whitelist(methods=["POST"])
def generate_bills_for_periods(contract, periods):
	"""Generate Monthly Bills chronologically for selected missing periods."""
	_require_billing_actor()
	frappe.has_permission("Monthly Bill", "create", throw=True)
	frappe.has_permission("Monthly Bill", "submit", throw=True)

	if isinstance(periods, str):
		periods = json.loads(periods)

	periods.sort(key=lambda p: (str(p.get("start_date") or ""), int(p.get("year_num") or 0), int(p.get("month_num") or 0)))

	success_count = 0
	errors = []

	for p in periods:
		sp_name = f"gen_period_{success_count}_{len(errors)}"
		frappe.db.savepoint(sp_name)
		try:
			bill = frappe.new_doc("Monthly Bill")
			bill.service_contract = contract
			if p.get("billing_cycle"):
				bill.billing_cycle = p["billing_cycle"]
			bill.fiscal_year = p["year"]
			bill.fiscal_month = p["month"]
			bill.start_date = p["start_date"]
			bill.end_date = p["end_date"]
			bill.posting_date = today()
			bill.insert()
			bill.submit()
			frappe.db.release_savepoint(sp_name)
			success_count += 1
		except Exception as exc:
			frappe.db.rollback(save_point=sp_name)
			errors.append(f"{p.get('period')}: {exc!s}")
			frappe.log_error(f"Bill generation error {contract} {p.get('period')}: {exc!s}", "Billing")

	msg = _("Successfully generated {0} bill(s).").format(success_count)
	if errors:
		msg += " " + _("Errors: {0}").format(", ".join(errors))
	return msg

# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Canonical evidence for contractual billing periods."""

import calendar
from datetime import date, timedelta

import frappe
from frappe import _
from frappe.utils import add_days, add_months, cint, getdate

BILLED = "Billed"
EXCLUDED = "Excluded"
RESOLVED_WITHOUT_CHARGE = "Resolved Without Charge"
PENDING = "Pending"


class BillingIssueError(Exception):
	def __init__(self, code: str, reason: str, details: str = "", contract_service: str | None = None):
		self.code = code
		self.reason = reason
		self.details = details
		self.contract_service = contract_service
		super().__init__(f"{code}: {reason} ({details})")


def iter_dates(start: date, end: date):
	while start <= end:
		yield start
		start += timedelta(days=1)


def active_service_days(service, period_start: date, period_end: date) -> list[dict]:
	"""Resolve active days against the service's accredited interval history."""
	history = sorted(service.plan_history or [], key=lambda row: cint(row.sequence_no))
	if cint(service.has_ambiguous_history) and not any(
		row.event_type == "Historical Ambiguity" and not cint(row.is_accredited) for row in history
	):
		raise BillingIssueError(
			"AMBIGUOUS_HISTORY", _("Ambiguous Contract Service History"),
			service.ambiguity_notes or _("Service {0} is marked as having ambiguous history.").format(service.name),
			service.name,
		)
	if service.status == "Pending Activation":
		return []
	if not history:
		raise BillingIssueError(
			"AMBIGUOUS_HISTORY", _("Missing Contract Service History"),
			_("Service {0} has no history records to establish active days.").format(service.name), service.name,
		)
	intervals = []
	for row in history:
		start = getdate(row.effective_from) if row.effective_from else None
		end = getdate(row.effective_to) if row.effective_to else None
		if (start is None or start <= period_end) and (end is None or end >= period_start):
			if not cint(row.is_accredited) or row.operational_status == "Unknown" or start is None:
				raise BillingIssueError(
					"AMBIGUOUS_HISTORY", _("Unaccredited Service Interval"),
					_("Service {0} contains an unaccredited or Unknown history interval.").format(service.name),
					service.name,
				)
			intervals.append((start, end, row))

	active_days = []
	activation = getattr(service, "activation_date", None)
	termination = getattr(service, "end_date", None)
	for day in iter_dates(period_start, period_end):
		covering = next(
			(row for start, end, row in reversed(intervals) if start <= day and (end is None or day <= end)),
			None,
		)
		if not covering and activation and getdate(activation) <= day and (not termination or day < getdate(termination)):
			raise BillingIssueError(
				"AMBIGUOUS_HISTORY", _("Unaccredited Service Interval"),
				_("Service {0} has no accredited history for {1}.").format(service.name, day), service.name,
			)
		if covering and covering.operational_status == "Active":
			active_days.append({
				"date": day,
				"service_category": covering.service_category or service.service_category,
				"requires_individual_rate": cint(covering.get("requires_individual_rate")),
				"billing_basis": covering.billing_basis or service.billing_basis,
				"meter_id": covering.meter_id or service.meter_id,
			})
	return active_days


def billing_period(start, end, *, cycle=None, year=None, month=None) -> dict:
	return {
		"billing_cycle": cycle,
		"year": year,
		"month": month,
		"start_date": getdate(start),
		"end_date": getdate(end),
	}


def billing_periods_between(start, end, *, include_ordinary: bool = False) -> list[dict]:
	"""Use established cycles and, where requested, complete gaps with ordinary periods."""
	start, end = getdate(start), getdate(end)
	cycles = frappe.get_all(
		"Billing Cycle",
		filters={"docstatus": ["!=", 2], "start_date": ["<=", end], "end_date": [">=", start]},
		fields=["name", "start_date", "end_date", "fiscal_year", "fiscal_month",
			"earliest_billing_date", "reading_window_days_applied", "docstatus", "status"],
		order_by="start_date asc, name asc",
	)
	periods = [
		{
			**billing_period(c.start_date, c.end_date, cycle=c.name, year=c.fiscal_year, month=c.fiscal_month),
			"earliest_billing_date": c.earliest_billing_date
			or add_days(c.end_date, cint(c.reading_window_days_applied) + 1),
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
	years = {str(row.year_name): row.name for row in frappe.get_all("Billing Year", fields=["name", "year_name"])}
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
					**billing_period(cursor, period_end, year=years.get(str(cursor.year)),
						month=calendar.month_name[cursor.month]),
					"earliest_billing_date": add_days(period_end, window + 1),
				})
			cursor = add_days(period_end, 1)
		if established is not None:
			cursor = max(cursor, add_days(established["end_date"], 1))
	return sorted(periods, key=lambda period: period["start_date"])


class ContractPeriodEvidence:
	"""Read one contract's evidence once, then classify all of its periods consistently."""

	def __init__(
		self, contract: str, *, lock: bool = False, bills=None, exclusions=None, services=None, consumption=None,
	):
		self.contract = contract
		self.bills = bills if bills is not None else frappe.get_all(
			"Monthly Bill", filters={"service_contract": contract, "docstatus": 1},
			fields=["name", "docstatus", "billing_cycle", "fiscal_year", "fiscal_month", "start_date", "end_date"],
		)
		self.exclusions = exclusions if exclusions is not None else []
		if exclusions is None and frappe.db.exists("DocType", "Billing Regularization"):
			self.exclusions = frappe.db.sql(
				"""
				SELECT regularization.name, item.billing_cycle, item.billing_year AS fiscal_year, item.fiscal_month
				FROM `tabBilling Regularization Item` item
				INNER JOIN `tabBilling Regularization` regularization ON regularization.name = item.parent
				WHERE item.service_contract = %s AND regularization.docstatus = 1
				  AND regularization.mode = 'Period Exclusion'
				  AND item.result = 'Processed'
				""" + (" FOR UPDATE" if lock else ""),
				(contract,), as_dict=True,
			)
		self.services = services
		self.consumption = consumption

	def classify(self, period: dict, *, ignored_bill: str | None = None, existing_only: bool = False) -> dict:
		"""Return the state and any evidence issue. Missing history is never zero activity."""
		start, end = getdate(period["start_date"]), getdate(period["end_date"])
		cycle = period.get("billing_cycle")
		fiscal_key = (period.get("year"), period.get("month"))
		exclusion = next((row for row in self.exclusions if
			(cycle and row.billing_cycle == cycle)
			or (fiscal_key[0] and fiscal_key[1] and (row.fiscal_year, row.fiscal_month) == fiscal_key)
		), None)
		if exclusion:
			return {"state": EXCLUDED, "regularization": exclusion.name}

		matching_bills = []
		for row in self.bills:
			if cint(row.docstatus) != 1 or row.name == ignored_bill:
				continue
			if (
				(cycle and row.billing_cycle == cycle)
				or (row.start_date and row.end_date and getdate(row.start_date) <= start and getdate(row.end_date) >= end)
				or (not row.start_date and not row.end_date and fiscal_key[0] and fiscal_key[1]
					and (row.fiscal_year, row.fiscal_month) == fiscal_key)
			):
				matching_bills.append(row.name)
		if len(matching_bills) == 1:
			return {"state": BILLED, "monthly_bill": matching_bills[0]}
		if len(matching_bills) > 1:
			return {"state": PENDING, "issue": _("Multiple Monthly Bills cover this period.")}
		if existing_only:
			return {"state": PENDING}

		if self.services is None:
			self.services = [frappe.get_doc("Contract Service", name) for name in frappe.get_all(
				"Contract Service", filters={"service_contract": self.contract}, pluck="name",
			)]
		if not self.services:
			return {"state": PENDING, "issue": _("No Contract Services Configured")}
		try:
			active_days = [active_service_days(service, start, end) for service in self.services]
		except BillingIssueError as exc:
			return {"state": PENDING, "issue": exc.details}
		if any(active_days):
			return {"state": PENDING}

		if self.consumption is not None:
			has_consumption = any(
				(cycle and reading.billing_cycle == cycle)
				or (reading.reading_date and start <= reading.reading_date <= end)
				for reading in self.consumption
			)
		else:
			has_consumption = self.has_recorded_consumption(start, end, cycle)
		if has_consumption:
			return {"state": PENDING, "issue": _("Meter consumption exists without accredited active days.")}
		return {"state": RESOLVED_WITHOUT_CHARGE}

	def has_recorded_consumption(self, start, end, cycle):
		reading_filters = {
			"service_contract": self.contract, "docstatus": 1, "consumption": [">", 0],
			"reading_date": ["between", [start, end]],
		}
		return frappe.db.exists("Meter Reading", reading_filters) or (
			cycle and frappe.db.exists("Meter Reading", {
				"service_contract": self.contract, "docstatus": 1, "consumption": [">", 0], "billing_cycle": cycle,
			})
		)

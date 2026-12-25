# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Canonical evidence for contractual billing periods."""

from datetime import date, timedelta

import frappe
from frappe import _
from frappe.utils import cint, getdate

from qota.service_management.doctype.contract_service.contract_service import (
	ServiceHistoryIssueError,
	active_service_days as _owner_active_service_days,
)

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
	"""Delegate accredited active-day resolution to Contract Service and translate errors."""
	try:
		return _owner_active_service_days(service, period_start, period_end)
	except ServiceHistoryIssueError as exc:
		raise BillingIssueError(exc.code, exc.reason, exc.details, contract_service=exc.contract_service) from exc


def billing_period(start, end, *, cycle=None, year=None, month=None) -> dict:
	return {
		"billing_cycle": cycle,
		"year": year,
		"month": month,
		"start_date": getdate(start),
		"end_date": getdate(end),
	}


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
		if exclusions is None:
			from qota.billing.doctype.billing_regularization_item.billing_regularization_item import (
				get_processed_period_exclusions,
			)

			self.exclusions = get_processed_period_exclusions(contract, lock=lock)
		self.services = services
		self.consumption = consumption

	def classify(self, period: dict, *, ignored_bill: str | None = None, existing_only: bool = False) -> dict:
		"""Return the state and any evidence issue. Missing history is never zero activity."""
		start, end = getdate(period["start_date"]), getdate(period["end_date"])
		cycle = period.get("billing_cycle")
		fiscal_key = (period.get("year"), period.get("month"))
		exclusions = [row for row in self.exclusions if
			(cycle and row.billing_cycle == cycle)
			or (fiscal_key[0] and fiscal_key[1] and (row.fiscal_year, row.fiscal_month) == fiscal_key)
		]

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
		if exclusions:
			if len(exclusions) > 1 or matching_bills:
				return {"state": PENDING, "issue": _("Conflicting billing evidence.")}
			return {"state": EXCLUDED, "regularization": exclusions[0].name}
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


def annual_pairs(contracts, periods, bills, effects, services, consumption):
	"""Keep the period identity while clipping activity to the legal relationship."""
	from collections import defaultdict

	grouped = defaultdict(lambda: dict(bills=[], exclusions=[], services=[], consumption=[]))
	for key, rows in (("bills", bills), ("exclusions", [r for r in effects if r.excluded]),
			("services", services), ("consumption", consumption)):
		for row in rows:
			grouped[row.service_contract][key].append(row)
	pairs = []
	for contract in contracts:
		evidence = ContractPeriodEvidence(contract.name, **grouped[contract.name])
		for period in periods:
			start, end = period["start_date"], period["end_date"]
			if end < contract.start_date or (contract.end_date and start > contract.end_date):
				continue
			if period["scope"] == "Closed":
				continue
			interval = dict(period, start_date=max(start, contract.start_date),
				end_date=min(end, contract.end_date or end))
			result = evidence.classify(interval)
			if period["scope"] != "Open" and result["state"] != RESOLVED_WITHOUT_CHARGE:
				result["issue"] = _("No matching billing year covers the start of this period.")
			if result["state"] == BILLED:
				bill = next(b for b in evidence.bills if b.name == result["monthly_bill"])
				if (bill.fiscal_year != period["year"] or bill.start_date != start or bill.end_date != end
						or (bill.billing_cycle and bill.billing_cycle != period["billing_cycle"])):
					result["issue"] = _("Inconsistent bill coverage")
			if contract.closed and not contract.end_date:
				result["issue"] = _("Missing contract end date")
			pairs.append(dict(contract=contract.name, closed=contract.closed, start=start,
				year=period["year"], **result))
	return pairs

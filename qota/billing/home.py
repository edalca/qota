# Copyright (c) 2026, Edwin Carrillo and Contributors
# For license information, please see license.txt

"""Read-only billing period and continuity projections for Desk."""

from collections import defaultdict
from decimal import Decimal

import frappe
from frappe.query_builder.functions import Count
from frappe.utils import add_days, cint

from qota.billing.doctype.billing_cycle.billing_cycle import (
	can_issue_missing_bills,
	earliest_billing_date,
	get_recent_visible_cycles,
	get_visible_due_cycles,
	generate_bills_and_link_advances,
	require_missing_bill_issuer,
)
from qota.billing.doctype.billing_regularization.billing_regularization import (
	get_visible_cycle_regularization_metrics,
	get_visible_period_exclusions,
)
from qota.billing.doctype.meter_reading.meter_reading import (
	count_pending_periodic_readings,
	missing_meter_reading,
)
from qota.billing.periods import (
	BILLED,
	EXCLUDED,
	PENDING,
	BillingIssueError,
	ContractPeriodEvidence,
	active_service_days,
	billing_period,
)
from qota.common.dates import local_today
from qota.common.home import can_read_fields, read_rows
from qota.billing.doctype.billing_settings.billing_settings import (
	get_currency_quantum,
	get_institutional_currency,
)
from qota.common.money import to_decimal

_BILL_FIELDS = ("name", "service_contract", "docstatus", "billing_cycle", "fiscal_year", "fiscal_month", "start_date", "end_date")
_CONTRACT_FILTERS = {"docstatus": 1, "status": ["in", ["Active", "Suspended"]]}
_PAGE_SIZE = 40


def _period(cycle):
	return billing_period(cycle.start_date, cycle.end_date, cycle=cycle.name, year=cycle.fiscal_year, month=cycle.fiscal_month)


def _children(doctype, parenttype, parents, parentfield, fields, **kwargs):
	meta = frappe.get_meta(parenttype)
	if meta.get_field(parentfield).permlevel not in meta.get_permlevel_access("read"):
		return None
	if not can_read_fields(doctype, (*fields, *kwargs), parent_doctype=parenttype):
		return None
	if not parents:
		return []
	# Child records inherit the already checked parent scope and the table's permlevel.
	return frappe.get_list(doctype, parent_doctype=parenttype, fields=["parent", *fields],
		filters={"parenttype": parenttype, "parentfield": parentfield, "parent": ["in", parents], **kwargs},
		order_by=None, limit_page_length=0)


def _complete_rows(doctype, fields, filters):
	rows = read_rows(doctype, fields, filters, limit_page_length=0, order_by=None)
	# A hidden bill, exclusion, service or reading can change the classification.
	# We use the unrestricted cardinality only as a guard, never as a metric.
	return rows if rows is not None and len(rows) == frappe.db.count(doctype, filters) else None


def _exclusions(contracts):
	return get_visible_period_exclusions(contracts)


def _evidence(contracts, *, needs_consumption=True):
	names = [row.name for row in contracts]
	if not names:
		return {}
	filters = {"service_contract": ["in", names]}
	bills = _complete_rows("Monthly Bill", _BILL_FIELDS, {**filters, "docstatus": 1})
	exclusions = _exclusions(names)
	services = _complete_rows("Contract Service", (
		"name", "service_contract", "status", "activation_date", "end_date", "has_ambiguous_history",
		"ambiguity_notes", "service_category", "billing_basis", "meter_id",
	), filters)
	if any(rows is None for rows in (bills, exclusions, services)):
		return None
	history = _children("Contract Service History", "Contract Service", [row.name for row in services], "plan_history", (
		"sequence_no", "event_type", "is_accredited", "operational_status", "effective_from", "effective_to",
		"service_category", "requires_individual_rate", "billing_basis", "meter_id",
	))
	if history is None:
		return None
	by_service = _group(history, "parent")
	for service in services:
		service.plan_history = by_service[service.name]

	consumption = _complete_rows(
		"Meter Reading", ("service_contract", "reading_date", "billing_cycle"),
		{**filters, "docstatus": 1, "consumption": [">", 0]},
	) if needs_consumption else []
	if consumption is None:
		return None
	by_bill, by_exclusion, by_contract, by_consumption = (
		_group(rows, "service_contract") for rows in (bills, exclusions, services, consumption)
	)
	return {name: ContractPeriodEvidence(
		name, bills=by_bill[name], exclusions=by_exclusion[name], services=by_contract[name],
		consumption=by_consumption[name],
	) for name in names}


def _group(rows, key):
	grouped = defaultdict(list)
	for row in rows:
		grouped[row[key]].append(row)
	return grouped


def _candidates(end, contract=None):
	filters = {**_CONTRACT_FILTERS, "start_date": ["<=", end]}
	if contract:
		filters["name"] = contract
	return read_rows("Service Contract", ("name", "start_date"), filters, order_by="name", limit_page_length=0)


def _visible_year(cycle, *, open_only=False):
	filters = {"name": cycle.fiscal_year}
	if open_only:
		from qota.billing.doctype.billing_year.billing_year import open_year_filters

		filters.update(open_year_filters())
	return bool(read_rows("Billing Year", ("name",), filters))


def _bill_matches(row, cycle):
	if row.billing_cycle:
		return row.billing_cycle == cycle.name
	if row.start_date and row.end_date:
		return row.start_date <= cycle.start_date and row.end_date >= cycle.end_date
	return not row.start_date and not row.end_date


def _period_bills(cycle):
	rows = read_rows("Monthly Bill", (*_BILL_FIELDS, "grand_total"), {
		"docstatus": 1, "fiscal_year": cycle.fiscal_year, "fiscal_month": cycle.fiscal_month,
	}, order_by=None, limit_page_length=0)
	if rows is None:
		return None
	rows = [row for row in rows if _bill_matches(row, cycle)]
	if len({row.service_contract for row in rows}) != len(rows):
		return None
	return rows


def _distribution(bills, quantum):
	items = _children("Monthly Bill Item", "Monthly Bill", [row.name for row in bills], "items",
		("service_type", "amount"))
	if items is None:
		return None
	by_type = defaultdict(Decimal)
	for row in items:
		by_type[row.service_type or None] += to_decimal(row.amount, quantum)
	visible_types = read_rows("Service Type", ("name", "service_name"), order_by=None, limit_page_length=0)
	if visible_types is None and by_type.keys() - {None}:
		return None
	names = {row.name: row.service_name or row.name for row in visible_types or []}
	if by_type.keys() - {None} - names.keys():
		return None
	distribution = [(names[key], amount) for key, amount in by_type.items() if key is not None]
	residual = sum((to_decimal(row.grand_total, quantum) for row in bills), Decimal(0)) - sum(
		amount for _, amount in distribution
	)
	return {"services": sorted(distribution, key=lambda row: (-row[1], row[0])), "other": residual}


def _regularization_metrics(cycle):
	return get_visible_cycle_regularization_metrics(cycle)


def _period_pending(cycle, contracts, evidence):
	period = _period(cycle)
	pending = 0
	inconsistent = False
	for contract in contracts:
		if contract.start_date > cycle.end_date:
			continue
		resolution = evidence[contract.name].classify(period)
		if resolution["state"] != PENDING:
			continue
		if resolution.get("issue"):
			inconsistent = True
			continue
		if cycle.billing_basis not in ("All", "", None):
			bases = {
				day["billing_basis"]
				for service in evidence[contract.name].services
				for day in active_service_days(service, cycle.start_date, cycle.end_date)
			}
			if bases != {cycle.billing_basis}:
				continue
		pending += 1
	return None if inconsistent else pending


@frappe.whitelist(methods=["GET"])
@frappe.read_only()
def get_home():
	today = local_today()
	currency = get_institutional_currency()
	quantum, precision = get_currency_quantum(currency)
	result = {"metrics": {}, "currency": currency, "currency_precision": precision, "period": None}
	cycles = get_recent_visible_cycles(today)
	if not cycles or not _visible_year(cycle := cycles[0]):
		return result
	result["period"] = {"cycle": cycle.name, "start": cycle.start_date, "end": cycle.end_date}
	metrics = result["metrics"]
	bills = _period_bills(cycle)
	if bills is not None:
		metrics["bills"] = len(bills)
		metrics["billed"] = sum((to_decimal(row.grand_total, quantum) for row in bills), Decimal(0))
		result["bill_filters"] = {"docstatus": 1, "billing_cycle": cycle.name}
		if any(not row.billing_cycle for row in bills):
			result["bill_filters"] = {"docstatus": 1, "fiscal_year": cycle.fiscal_year, "fiscal_month": cycle.fiscal_month}
		result["distribution"] = _distribution(bills, quantum)
	metrics.update(_regularization_metrics(cycle))

	if earliest_billing_date(cycle) > today or cycle.docstatus != 1 or not _visible_year(cycle, open_only=True):
		return result
	contracts = _candidates(cycle.end_date)
	if contracts is None or not can_read_fields("Meter Reading", ("consumption", "reading_date", "billing_cycle", "docstatus")):
		return result
	evidence = _evidence(contracts)
	if evidence is None:
		return result
	pending = _period_pending(cycle, contracts, evidence)
	if pending is None:
		return result
	metrics["pending"] = pending
	if bills is not None and len(bills) + pending:
		metrics["progress"] = len(bills) / (len(bills) + pending)
	if len(cycles) == 2 and bills is not None and not pending:
		previous = cycles[1]
		adjacent = add_days(previous.end_date, 1) == cycle.start_date
		comparable = adjacent and cycle.status == previous.status == "Completed" and (
			not cycle.is_transition_cycle and not previous.is_transition_cycle
			and cycle.billing_basis == previous.billing_basis and previous.docstatus == 1
		)
		if comparable and _visible_year(previous) and _period_pending(previous, contracts, evidence) == 0:
			previous_bills = _period_bills(previous)
			if previous_bills is not None:
				previous_total = sum((to_decimal(row.grand_total, quantum) for row in previous_bills), Decimal(0))
				if previous_total > 0:
					metrics["variation"] = (metrics["billed"] - previous_total) / previous_total
	return result


def _continuity(contract=None, from_date=None, to_date=None):
	bill_fields = ("service_contract", "billing_cycle", "docstatus", "fiscal_year", "fiscal_month", "start_date", "end_date")
	if not can_read_fields("Monthly Bill", bill_fields) or not can_read_fields(
		"Meter Reading", ("docstatus", "consumption", "reading_date", "billing_cycle"),
	):
		return None
	cycles = get_visible_due_cycles(from_date, to_date, local_today())
	if cycles is None:
		return None
	if not cycles:
		return []
	contracts = _candidates(cycles[-1].end_date, contract)
	if contracts is None:
		return None
	evidence = _evidence(contracts)
	if evidence is None:
		return None

	gaps = []
	for cycle in cycles:
		period = _period(cycle)
		for row in contracts:
			if row.start_date > cycle.end_date:
				continue
			resolution = evidence[row.name].classify(period)
			if resolution["state"] == PENDING:
				gaps.append({"contract": row.name, "billing_cycle": cycle.name, "year": cycle.fiscal_year,
					"month": cycle.fiscal_month, "start_date": cycle.start_date, "end_date": cycle.end_date,
					"issue": resolution.get("issue")})
	return gaps


@frappe.whitelist(methods=["GET"])
@frappe.read_only()
def get_continuity(offset=None, contract=None, from_date=None, to_date=None):
	gaps = _continuity(contract, from_date, to_date)
	if gaps is None:
		return {"available": False}
	result = {
		"available": True,
		"pending": len(gaps),
		"contracts": len({row["contract"] for row in gaps}),
		"issues": sum(bool(row["issue"]) for row in gaps),
		"can_generate": can_issue_missing_bills(),
	}
	if offset is not None:
		start = max(0, cint(offset))
		rows = gaps[start:start + _PAGE_SIZE]
		contracts = {row["contract"] for row in rows}
		names = read_rows("Service Contract", ("name", "full_name"), {"name": ["in", contracts]}) if contracts else []
		labels = {row.name: row.full_name for row in names or []}
		result.update(rows=[{**row, "full_name": labels.get(row["contract"])} for row in rows], page_size=_PAGE_SIZE)
	return result


@frappe.whitelist(methods=["POST"])
def generate_missing_bills(contract=None, from_date=None, to_date=None):
	require_missing_bill_issuer()
	gaps = _continuity(contract, from_date, to_date)
	if gaps is None:
		raise frappe.PermissionError
	return generate_bills_and_link_advances(gaps)

# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import frappe
from decimal import Decimal

from frappe import _
from frappe.utils import add_days, cint, flt, getdate, today

from qota.governance.contract_closure import get_currency_quantum, to_decimal
from qota.governance.doctype.service_status_cycle.service_status_cycle import (
	IndeterminateServiceAttribution,
	SUBMITTED_OPEN_CYCLE_STATUSES,
	evaluate_service_suspension_eligibility,
)


def execute(filters=None):
	columns = get_columns()
	data = get_data(filters)
	summary = get_report_summary(data)
	return columns, data, None, None, summary


def get_columns():
	return [
		{
			"label": _("Contract"),
			"fieldname": "contract",
			"fieldtype": "Link",
			"options": "Service Contract",
			"width": 130,
		},
		{
			"label": _("Subscriber Name"),
			"fieldname": "subscriber_name",
			"fieldtype": "Data",
			"width": 200,
		},
		{
			"label": _("Block"),
			"fieldname": "block",
			"fieldtype": "Int",
			"width": 90,
		},
		{
			"label": _("House No."),
			"fieldname": "house_number",
			"fieldtype": "Int",
			"width": 90,
		},
		{
			"label": _("Contract Status"),
			"fieldname": "contract_status",
			"fieldtype": "Data",
			"width": 110,
		},
		{
			"label": _("Overdue Periods"),
			"fieldname": "overdue_periods",
			"fieldtype": "Int",
			"width": 110,
		},
		{
			"label": _("Overdue Refinancing"),
			"fieldname": "overdue_refinancing",
			"fieldtype": "Int",
			"width": 120,
		},
		{
			"label": _("Total Outstanding"),
			"fieldname": "total_outstanding",
			"fieldtype": "Currency",
			"width": 140,
		},
		{
			"label": _("Advance Balance"),
			"fieldname": "advance_balance",
			"fieldtype": "Currency",
			"width": 130,
		},
		{
			"label": _("Projected Outstanding After Advances"),
			"fieldname": "net_outstanding",
			"fieldtype": "Currency",
			"width": 130,
		},
		{
			"label": _("Oldest Unpaid Period"),
			"fieldname": "oldest_period",
			"fieldtype": "Data",
			"width": 140,
		},
		{
			"label": _("Suspension"),
			"fieldname": "suspension_status",
			"fieldtype": "Data",
			"width": 150,
		},
	]


def _to_int(value):
	try:
		return int(value)
	except (TypeError, ValueError):
		return None


def get_data(filters):
	filters = filters or {}
	as_of = getdate(today())
	quantum, _prec = get_currency_quantum()

	contract_status_filter = filters.get("contract_status")
	min_periods = cint(filters.get("min_periods") or 0)
	premises_filter = filters.get("premises")

	entries = frappe.get_all(
		"Debt Ledger Entry",
		filters={
			"entry_type": ["in", ["Monthly Fee", "Refinancing Installment"]],
			"outstanding_amount": [">", 0],
			"docstatus": ["!=", 2],
		},
		fields=["name", "service_contract", "entry_type", "outstanding_amount", "due_date", "billing_period"],
	)
	if not entries:
		return []

	contract_names = list({e.service_contract for e in entries})
	status_conditions = [contract_status_filter] if contract_status_filter else ["Active", "Suspended"]

	contract_filters = {"name": ["in", contract_names], "status": ["in", status_conditions], "docstatus": 1}
	if premises_filter:
		contract_filters["premises"] = premises_filter

	contracts = frappe.get_all(
		"Service Contract",
		filters=contract_filters,
		fields=["name", "subscriber", "full_name", "premises", "status"],
	)
	if not contracts:
		return []

	contract_map = {c.name: c for c in contracts}
	active_contract_names = list(contract_map.keys())

	premises_names = list({c.premises for c in contracts if c.premises})
	premises_map = {}
	if premises_names:
		for p in frappe.get_all(
			"Premises",
			filters={"name": ["in", premises_names]},
			fields=["name", "block", "house_number"],
		):
			premises_map[p.name] = p

	advance_map = _get_advance_balance_map(active_contract_names)

	# Active Contract Services per contract (migrated/P02+ sites) vs empty (legacy pre-migration site)
	cs_rows = frappe.get_all(
		"Contract Service",
		filters={"service_contract": ["in", active_contract_names]},
		fields=["name", "service_contract", "service_type", "status"],
	)
	cs_by_contract: dict[str, list[dict]] = {}
	for row in cs_rows:
		cs_by_contract.setdefault(row.service_contract, []).append(row)

	cycle_status_map: dict[str, str] = {}
	if frappe.db.exists("DocType", "Service Status Cycle"):
		for c in frappe.get_all(
			"Service Status Cycle",
			filters={
				"service_contract": ["in", active_contract_names],
				"docstatus": 1,
				"status": ["in", list(SUBMITTED_OPEN_CYCLE_STATUSES)],
			},
			fields=["service_contract", "status"],
		):
			cycle_status_map[c.service_contract] = _(c.status)

	for s in frappe.get_all(
		"Service Suspension",
		filters={
			"service_contract": ["in", active_contract_names],
			"status": ["in", ["Scheduled", "Executed"]],
			"docstatus": ["!=", 2],
		},
		fields=["service_contract", "status"],
	):
		cycle_status_map.setdefault(s.service_contract, _(s.status))

	# Fallback global settings only for unmigrated contracts with 0 Contract Service records
	settings = frappe.get_single("Billing Settings")
	legacy_threshold = int(settings.suspension_months_limit or 1)
	legacy_min_debt = flt(settings.min_debt_for_suspension or 0)
	legacy_grace = int(settings.grace_period or 0)

	entries_by_contract: dict[str, list[dict]] = {}
	for e in entries:
		if e.service_contract in contract_map:
			entries_by_contract.setdefault(e.service_contract, []).append(e)

	rows = []
	for cid, contract in contract_map.items():
		p = premises_map.get(contract.premises, frappe._dict())
		period_advances = advance_map.get(cid, {})
		c_services = cs_by_contract.get(cid, [])

		if c_services:
			row = _evaluate_migrated_contract_delinquency(
				contract, p, c_services, entries_by_contract.get(cid, []), period_advances, as_of, quantum
			)
		else:
			row = _evaluate_legacy_contract_delinquency(
				contract,
				p,
				entries_by_contract.get(cid, []),
				period_advances,
				as_of,
				legacy_grace,
				min_periods or legacy_threshold,
				legacy_min_debt,
			)

		if not row:
			continue
		if min_periods and row["overdue_periods"] < min_periods and row["overdue_refinancing"] == 0:
			continue
		row["suspension_status"] = cycle_status_map.get(cid, "")
		rows.append(row)

	rows.sort(key=lambda r: (r["block"] or 0, r["house_number"] or 0))
	return rows


def _evaluate_migrated_contract_delinquency(contract, premises, services, entries, period_advances, as_of, quantum):
	captured_names = set()
	max_monthly_cnt = 0
	max_ref_cnt = 0
	for cs in services:
		if cs.status not in ("Active", "Suspended"):
			continue
		try:
			ev = evaluate_service_suspension_eligibility(
				cs.name,
				"Arrears",
				eval_date=as_of,
				check_schedule_rules=False,
				economic_only=True,
			)
		except (IndeterminateServiceAttribution, frappe.ValidationError):
			ev = {"eligible": False, "metrics": {}}
		metrics = ev.get("metrics") or {}
		max_monthly_cnt = max(max_monthly_cnt, cint(metrics.get("monthly_count") or 0))
		max_ref_cnt = max(max_ref_cnt, cint(metrics.get("refinancing_count") or 0))
		if ev.get("eligible"):
			captured_names.update(ob["debt_ledger_entry"] for ob in ev["captured_obligations"])

	if not captured_names:
		return None

	entries = [e for e in entries if e.name in captured_names]
	monthly_entries = [e for e in entries if e.entry_type == "Monthly Fee" and e.due_date]
	total_out, net_out = _outstanding_projection(entries, period_advances, quantum)
	oldest = ""
	if monthly_entries:
		oldest_entry = min(monthly_entries, key=lambda e: (getdate(e.due_date), e.billing_period or ""))
		oldest = oldest_entry.billing_period or ""

	return {
		"contract": contract.name,
		"subscriber_name": contract.full_name,
		"block": _to_int(premises.get("block")),
		"house_number": _to_int(premises.get("house_number")),
		"contract_status": contract.status,
		"overdue_periods": max_monthly_cnt,
		"overdue_refinancing": max_ref_cnt,
		"total_outstanding": total_out,
		"advance_balance": sum(period_advances.values()),
		"net_outstanding": net_out,
		"oldest_period": oldest,
	}


def _evaluate_legacy_contract_delinquency(
	contract, premises, entries, period_advances, as_of, grace_days, min_periods, min_debt
):
	quantum, _precision = get_currency_quantum()
	overdue = sorted(
		(e for e in entries if e.entry_type == "Monthly Fee" and _is_past_due(e.due_date, as_of, grace_days)),
		key=lambda e: (e.due_date, e.name),
	)
	total_out, net_out = _outstanding_projection(overdue, period_advances, quantum)
	if not overdue or len(overdue) < min_periods or total_out < to_decimal(min_debt, quantum):
		return None
	return {
		"contract": contract.name,
		"subscriber_name": contract.full_name,
		"block": _to_int(premises.get("block")),
		"house_number": _to_int(premises.get("house_number")),
		"contract_status": contract.status,
		"overdue_periods": len(overdue),
		"overdue_refinancing": 0,
		"total_outstanding": total_out,
		"advance_balance": sum(period_advances.values()),
		"net_outstanding": net_out,
		"oldest_period": overdue[0].billing_period,
	}


def _outstanding_projection(entries, period_advances, quantum):
	total = sum((to_decimal(e.outstanding_amount, quantum) for e in entries), Decimal(0))
	remaining = dict(period_advances)
	projected = total
	for entry in sorted(entries, key=lambda e: (e.due_date, e.name)):
		if entry.entry_type == "Monthly Fee" and entry.billing_period in remaining:
			credit = min(remaining[entry.billing_period], to_decimal(entry.outstanding_amount, quantum))
			remaining[entry.billing_period] -= credit
			projected -= credit
	return total, projected


def _is_past_due(due_date, as_of, grace_days):
	"""A monthly fee is overdue only after its due date plus the grace period."""
	if not due_date:
		return False
	return as_of > getdate(add_days(due_date, grace_days))


def _get_advance_balance_map(contract_names):
	"""Group unused monthly receipt balances by contract and matching billing period."""
	if not contract_names:
		return {}

	receipts = frappe.get_all(
		"Payment Receipt",
		filters={"service_contract": ["in", contract_names], "docstatus": 1},
		fields=["name", "service_contract"],
	)
	if not receipts:
		return {}

	receipt_map = {r.name: r.service_contract for r in receipts}
	items = frappe.get_all(
		"Payment Receipt Item",
		filters={"parent": ["in", list(receipt_map)], "payment_concept": "Monthly Fee", "balance": [">", 0]},
		fields=["parent", "billing_period", "balance"],
	)

	advance_map = {}
	for item in items:
		cid = receipt_map.get(item.parent)
		if cid:
			periods = advance_map.setdefault(cid, {})
			periods[item.billing_period] = periods.get(item.billing_period, 0) + Decimal(str(item.balance))

	return advance_map


def get_report_summary(data):
	if not data:
		return []

	total_subscribers = len(data)
	total_outstanding = sum(r["total_outstanding"] for r in data)
	total_net = sum(r["net_outstanding"] for r in data)
	total_advance = sum(r["advance_balance"] for r in data)

	return [
		{
			"value": total_subscribers,
			"label": _("Delinquent Subscribers"),
			"datatype": "Int",
			"indicator": "Red",
		},
		{
			"value": total_outstanding,
			"label": _("Gross Outstanding"),
			"datatype": "Currency",
			"indicator": "Orange",
		},
		{
			"value": total_advance,
			"label": _("Total Advance Balance"),
			"datatype": "Currency",
			"indicator": "Blue",
		},
		{
			"value": total_net,
			"label": _("Projected Outstanding After Advances"),
			"datatype": "Currency",
			"indicator": "Red",
		},
	]

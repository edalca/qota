# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Delinquent Subscribers report differentiating economic debt, reserved debt, and suspension-eligible debt."""

from __future__ import annotations

from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, getdate, today

from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import (
	get_contract_advance_balance,
	get_contract_available_credit_balance,
)
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	get_operative_monthly_bill,
	has_live_reservation,
)
from qota.common.dates import local_now
from qota.common.money import get_currency_quantum, to_decimal
from qota.service_management.doctype.service_status_cycle.service_status_cycle import (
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
			"width": 125,
		},
		{
			"label": _("Subscriber Name"),
			"fieldname": "subscriber_name",
			"fieldtype": "Data",
			"width": 190,
		},
		{
			"label": _("Block"),
			"fieldname": "block",
			"fieldtype": "Int",
			"width": 80,
		},
		{
			"label": _("House No."),
			"fieldname": "house_number",
			"fieldtype": "Int",
			"width": 85,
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
			"label": _("Economic Debt"),
			"fieldname": "economic_debt",
			"fieldtype": "Currency",
			"width": 135,
		},
		{
			"label": _("Reserved Debt"),
			"fieldname": "reserved_debt",
			"fieldtype": "Currency",
			"width": 125,
		},
		{
			"label": _("Suspension-Eligible Debt"),
			"fieldname": "total_outstanding",
			"fieldtype": "Currency",
			"width": 150,
		},
		{
			"label": _("Advance Balance"),
			"fieldname": "advance_balance",
			"fieldtype": "Currency",
			"width": 130,
		},
		{
			"label": _("Available Credit"),
			"fieldname": "available_credit",
			"fieldtype": "Currency",
			"width": 130,
		},
		{
			"label": _("Oldest Unpaid Period"),
			"fieldname": "oldest_period",
			"fieldtype": "Data",
			"width": 130,
		},
		{
			"label": _("Suspension"),
			"fieldname": "suspension_status",
			"fieldtype": "Data",
			"width": 145,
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
	now = local_now()
	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)


	contract_status_filter = filters.get("contract_status")
	min_periods = cint(filters.get("min_periods") or 0)
	premises_filter = filters.get("premises")

	all_open_entries = frappe.get_all(
		"Debt Ledger Entry",
		filters={
			"outstanding_amount": [">", 0],
			"docstatus": ["!=", 2],
		},
		fields=[
			"name",
			"service_contract",
			"entry_type",
			"reference_doctype", "reference_name", "monthly_bill", "is_independent_charge",
			"outstanding_amount",
			"due_date",
			"billing_period",
			"is_reserved",
			"reserved_until",
		],
	)
	entries = [
		e for e in all_open_entries if (get_operative_monthly_bill(e) or e.entry_type == "Refinancing Installment")
	]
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

	advance_totals = _get_total_advance_balance_map(active_contract_names, quantum)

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

	settings = frappe.get_single("Billing Settings")
	legacy_threshold = int(settings.suspension_months_limit or 1)
	legacy_min_debt = flt(settings.min_debt_for_suspension or 0)
	legacy_grace = int(settings.grace_period or 0)

	entries_by_contract: dict[str, list[dict]] = {}
	economic_by_contract: dict[str, Decimal] = {}
	reserved_by_contract: dict[str, Decimal] = {}
	for e in all_open_entries:
		if e.service_contract not in contract_map:
			continue
		amt = to_decimal(e.outstanding_amount, quantum)
		economic_by_contract[e.service_contract] = (
			economic_by_contract.get(e.service_contract, zero) + amt
		).quantize(quantum)
		e.is_reserved = has_live_reservation(e, now)
		if e.is_reserved:
			reserved_by_contract[e.service_contract] = (
				reserved_by_contract.get(e.service_contract, zero) + amt
			).quantize(quantum)
		if (get_operative_monthly_bill(e) or e.entry_type == "Refinancing Installment"):
			entries_by_contract.setdefault(e.service_contract, []).append(e)

	rows = []
	for cid, contract in contract_map.items():
		p = premises_map.get(contract.premises, frappe._dict())
		avail_adv = advance_totals.get(cid, zero)
		econ_debt = economic_by_contract.get(cid, zero)
		res_debt = reserved_by_contract.get(cid, zero)
		c_services = cs_by_contract.get(cid, [])

		if c_services:
			row = _evaluate_migrated_contract_delinquency(
				contract, p, c_services, entries_by_contract.get(cid, []), econ_debt, res_debt, avail_adv, as_of, quantum
			)
		else:
			row = _evaluate_legacy_contract_delinquency(
				contract,
				p,
				entries_by_contract.get(cid, []),
				econ_debt,
				res_debt,
				avail_adv,
				as_of,
				legacy_grace,
				min_periods or legacy_threshold,
				legacy_min_debt,
				quantum,
			)

		if not row:
			continue
		if min_periods and row["overdue_periods"] < min_periods and row["overdue_refinancing"] == 0:
			continue
		row["available_credit"] = float(get_contract_available_credit_balance(cid))
		row["suspension_status"] = cycle_status_map.get(cid, "")
		rows.append(row)

	rows.sort(key=lambda r: (r["block"] or 0, r["house_number"] or 0))
	return rows


def _evaluate_migrated_contract_delinquency(
	contract, premises, services, entries, econ_debt, res_debt, avail_adv, as_of, quantum
):
	zero = Decimal("0").quantize(quantum)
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

	eligible_entries = [e for e in entries if e.name in captured_names and not cint(e.is_reserved)]
	monthly_entries = [e for e in eligible_entries if get_operative_monthly_bill(e) and e.due_date]
	eligible_total = sum((to_decimal(e.outstanding_amount, quantum) for e in eligible_entries), zero).quantize(quantum)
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
		"economic_debt": float(econ_debt),
		"reserved_debt": float(res_debt),
		"total_outstanding": float(eligible_total),
		"advance_balance": float(avail_adv),
		"oldest_period": oldest,
	}


def _evaluate_legacy_contract_delinquency(
	contract, premises, entries, econ_debt, res_debt, avail_adv, as_of, grace_days, min_periods, min_debt, quantum
):
	zero = Decimal("0").quantize(quantum)
	overdue_unreserved = sorted(
		(
			e
			for e in entries
			if get_operative_monthly_bill(e)
			and not cint(e.is_reserved)
			and _is_past_due(e.due_date, as_of, grace_days)
		),
		key=lambda e: (e.due_date, e.name),
	)
	eligible_total = sum((to_decimal(e.outstanding_amount, quantum) for e in overdue_unreserved), zero).quantize(quantum)
	if not overdue_unreserved or len({get_operative_monthly_bill(e) for e in overdue_unreserved}) < min_periods or eligible_total < to_decimal(min_debt, quantum):
		return None
	return {
		"contract": contract.name,
		"subscriber_name": contract.full_name,
		"block": _to_int(premises.get("block")),
		"house_number": _to_int(premises.get("house_number")),
		"contract_status": contract.status,
		"overdue_periods": len({get_operative_monthly_bill(e) for e in overdue_unreserved}),
		"overdue_refinancing": 0,
		"economic_debt": float(econ_debt),
		"reserved_debt": float(res_debt),
		"total_outstanding": float(eligible_total),
		"advance_balance": float(avail_adv),
		"oldest_period": overdue_unreserved[0].billing_period,
	}


def _is_past_due(due_date, as_of, grace_days):
	if not due_date:
		return False
	return as_of > getdate(add_days(due_date, grace_days))


def _get_total_advance_balance_map(contract_names: list[str], quantum: Decimal) -> dict[str, Decimal]:
	"""Return available contract advance balance from Advance Ledger Entry plus unmigrated receipt item balances."""
	if not contract_names:
		return {}
	zero = Decimal("0").quantize(quantum)
	totals = {contract: get_contract_advance_balance(contract, lock=False) for contract in contract_names}

	# Legacy fallback: Payment Receipt Items with balance > 0 on unmigrated contracts
	legacy_rows = frappe.db.sql(
		"""
		SELECT pr.service_contract, COALESCE(SUM(pri.balance), 0) AS bal
		FROM `tabPayment Receipt Item` pri
		INNER JOIN `tabPayment Receipt` pr ON pr.name = pri.parent
		WHERE pr.service_contract IN %s
		  AND pr.docstatus = 1
		  AND pri.balance > 0
		GROUP BY pr.service_contract
		""",
		(tuple(contract_names),),
		as_dict=True,
	)
	for row in legacy_rows:
		totals[row.service_contract] = (
			totals.get(row.service_contract, zero) + to_decimal(row.bal, quantum)
		).quantize(quantum)

	return totals


def get_report_summary(data):
	if not data:
		return []

	return [
		{
			"value": len(data),
			"label": _("Delinquent Subscribers"),
			"datatype": "Int",
			"indicator": "Red",
		},
		{
			"value": sum(flt(r["economic_debt"]) for r in data),
			"label": _("Total Economic Debt"),
			"datatype": "Currency",
			"indicator": "Orange",
		},
		{
			"value": sum(flt(r["total_outstanding"]) for r in data),
			"label": _("Suspension-Eligible Debt"),
			"datatype": "Currency",
			"indicator": "Red",
		},
		{
			"value": sum(flt(r["advance_balance"]) for r in data),
			"label": _("Total Advance Balance"),
			"datatype": "Currency",
			"indicator": "Blue",
		},
	]

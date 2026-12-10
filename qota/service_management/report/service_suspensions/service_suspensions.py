# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import flt

from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	get_monthly_bill_obligations,
	get_operative_monthly_bill,
)
from qota.common.money import get_currency_quantum, to_decimal

OPERATIONAL_STATUSES = (
	"Suspension Scheduled",
	"Suspension Executed",
	"Pending Reconnection Payment",
	"Reconnection Scheduled",
	"Completed",
	"Cancelled",
	"Closed by Termination",
)


def execute(filters=None):
	columns = get_columns()
	data = get_data(filters)
	summary = get_report_summary(data)
	return columns, data, None, None, summary


def get_columns():
	return [
		{
			"label": _("Service Status Cycle"),
			"fieldname": "cycle",
			"fieldtype": "Link",
			"options": "Service Status Cycle",
			"width": 150,
		},
		{
			"label": _("Subscriber Name"),
			"fieldname": "full_name",
			"fieldtype": "Data",
			"width": 190,
		},
		{
			"label": _("Status"),
			"fieldname": "status",
			"fieldtype": "Data",
			"width": 160,
		},
		{
			"label": _("Contract"),
			"fieldname": "service_contract",
			"fieldtype": "Link",
			"options": "Service Contract",
			"width": 120,
		},
		{
			"label": _("Contract Service"),
			"fieldname": "contract_service",
			"fieldtype": "Link",
			"options": "Contract Service",
			"width": 140,
		},
		{
			"label": _("Service Type"),
			"fieldname": "service_type",
			"fieldtype": "Link",
			"options": "Service Type",
			"width": 130,
		},
		{
			"label": _("Sector"),
			"fieldname": "sector",
			"fieldtype": "Data",
			"width": 100,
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
			"width": 80,
		},
		{
			"label": _("Suspension Reason"),
			"fieldname": "suspension_reason",
			"fieldtype": "Data",
			"width": 150,
		},
		{
			"label": _("Scheduled Suspension"),
			"fieldname": "scheduled_suspension_date",
			"fieldtype": "Date",
			"width": 120,
		},
		{
			"label": _("Executed Suspension"),
			"fieldname": "executed_suspension_date",
			"fieldtype": "Date",
			"width": 120,
		},
		{
			"label": _("Reconnection Charge"),
			"fieldname": "reconnection_final_amount",
			"fieldtype": "Currency",
			"width": 130,
		},
		{
			"label": _("Executed Reconnection"),
			"fieldname": "executed_reconnection_date",
			"fieldtype": "Date",
			"width": 120,
		},
		{
			"label": _("Outstanding"),
			"fieldname": "outstanding",
			"fieldtype": "Currency",
			"width": 120,
		},
	]


def _to_int(value):
	try:
		return int(value)
	except (TypeError, ValueError):
		return None


def cycle_filters(status_filter, reason_filter, service_type_filter=None):
	filters = {"docstatus": 1}
	if status_filter == "Draft":
		filters["docstatus"] = 0
		filters["status"] = "Draft"
	elif status_filter and status_filter != "All":
		filters["status"] = status_filter
	if reason_filter:
		filters["suspension_reason"] = reason_filter
	if service_type_filter:
		filters["service_type"] = service_type_filter
	return filters


def get_data(filters):
	filters = filters or {}
	if not frappe.db.exists("DocType", "Service Status Cycle"):
		return []

	status_filter = filters.get("status") or "All"
	reason_filter = filters.get("suspension_reason")
	service_type_filter = filters.get("service_type")
	premises_filter = filters.get("premises")

	cycles = frappe.get_list(
		"Service Status Cycle",
		filters=cycle_filters(status_filter, reason_filter, service_type_filter),
		fields=[
			"name",
			"full_name",
			"service_contract",
			"contract_service",
			"service_type",
			"premises",
			"suspension_reason",
			"status",
			"scheduled_suspension_date",
			"executed_suspension_date",
			"reconnection_final_amount",
			"reconnection_payment_status",
			"executed_reconnection_date",
			"reconnection_dle",
		],
		order_by="scheduled_suspension_date desc, creation desc",
	)
	if not cycles:
		return []

	premises_names = list({c.premises for c in cycles if c.premises})
	premises_map = {}
	if premises_names:
		for p in frappe.get_all(
			"Premises",
			filters={"name": ["in", premises_names]},
			fields=["name", "sector", "block", "house_number"],
		):
			premises_map[p.name] = p

	cycle_names = [c.name for c in cycles]
	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)
	captured_rows = frappe.db.sql(
		"""
		SELECT DISTINCT ob.parent AS cycle, dle.name, dle.entry_type, dle.reference_doctype,
		                dle.reference_name, dle.monthly_bill, dle.is_independent_charge, dle.outstanding_amount
		FROM `tabService Status Cycle Obligation` ob
		INNER JOIN `tabDebt Ledger Entry` dle ON dle.name = ob.debt_ledger_entry
		WHERE ob.parent IN %s
		  AND dle.docstatus != 2
		""",
		(tuple(cycle_names),),
		as_dict=True,
	)
	captured_by_cycle: dict[str, dict[str, dict]] = {}
	for row in captured_rows:
		captured_by_cycle.setdefault(row.cycle, {})[row.name] = row

	captured_out_map: dict[str, float] = {}
	for cycle_name, obligations in captured_by_cycle.items():
		all_obs = dict(obligations)
		for bill in sorted({bill for row in list(all_obs.values()) if (bill := get_operative_monthly_bill(row))}):
			for rel in get_monthly_bill_obligations(bill, operative_only=True):
				all_obs[rel.name] = rel
		total_out = sum((to_decimal(d.outstanding_amount, quantum) for d in all_obs.values()), zero).quantize(quantum)
		captured_out_map[cycle_name] = float(total_out)

	reconn_dles = [c.reconnection_dle for c in cycles if c.reconnection_dle]
	reconn_out_map = {}
	if reconn_dles:
		for d in frappe.get_all(
			"Debt Ledger Entry",
			filters={"name": ["in", reconn_dles], "docstatus": ["!=", 2]},
			fields=["name", "outstanding_amount"],
		):
			reconn_out_map[d.name] = flt(d.outstanding_amount)

	rows = []
	for c in cycles:
		if premises_filter and c.premises != premises_filter:
			continue
		p = premises_map.get(c.premises, frappe._dict())
		outstanding = captured_out_map.get(c.name, 0.0) + reconn_out_map.get(c.reconnection_dle or "", 0.0)
		rows.append(
			{
				"cycle": c.name,
				"full_name": c.full_name,
				"status": _(c.status),
				"status_key": c.status,
				"service_contract": c.service_contract,
				"contract_service": c.contract_service,
				"service_type": c.service_type,
				"sector": p.get("sector") or "-",
				"block": _to_int(p.get("block")),
				"house_number": _to_int(p.get("house_number")),
				"suspension_reason": _(c.suspension_reason) if c.suspension_reason else "",
				"scheduled_suspension_date": c.scheduled_suspension_date,
				"executed_suspension_date": c.executed_suspension_date,
				"reconnection_final_amount": flt(c.reconnection_final_amount),
				"executed_reconnection_date": c.executed_reconnection_date,
				"outstanding": outstanding,
			}
		)

	rows.sort(key=lambda r: (r["block"] or 0, r["house_number"] or 0, str(r["scheduled_suspension_date"] or "")))
	return rows


def get_report_summary(data):
	if not data:
		return []

	counts = {status: 0 for status in OPERATIONAL_STATUSES}
	for row in data:
		if row["status_key"] in counts:
			counts[row["status_key"]] += 1

	return [
		{
			"value": counts["Suspension Scheduled"],
			"label": _("Suspension Scheduled"),
			"datatype": "Int",
			"indicator": "Orange",
		},
		{
			"value": counts["Suspension Executed"] + counts["Pending Reconnection Payment"] + counts["Reconnection Scheduled"],
			"label": _("Active Suspensions"),
			"datatype": "Int",
			"indicator": "Red",
		},
		{
			"value": counts["Completed"],
			"label": _("Completed"),
			"datatype": "Int",
			"indicator": "Green",
		},
		{
			"value": counts["Cancelled"],
			"label": _("Cancelled"),
			"datatype": "Int",
			"indicator": "Gray",
		},
		{
			"value": sum(r["outstanding"] for r in data),
			"label": _("Total Outstanding"),
			"datatype": "Currency",
			"indicator": "Red",
		},
	]

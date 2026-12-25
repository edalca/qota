# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from collections import Counter

import frappe
from frappe import _

from qota.common.home import read_rows
from qota.service_management.doctype.service_status_cycle.service_status_cycle import get_suspension_history


def execute(filters=None):
	columns = get_columns()
	cycles = get_suspension_history(filters)
	data = get_data(cycles)
	summary = get_report_summary(cycles)
	return columns, data, None, None, summary


def get_columns():
	return [
		{
			"label": _("Service Status Cycle"),
			"fieldname": "cycle",
			"fieldtype": "Link",
			"options": "Service Status Cycle",
			"width": 320,
		},
		{
			"label": _("Subscriber Name"),
			"fieldname": "full_name",
			"fieldtype": "Data",
			"width": 285,
		},
		{
			"label": _("Status"),
			"fieldname": "status",
			"fieldtype": "Data",
			"width": 260,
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
			"width": 175,
		},
		{
			"label": _("Service Type"),
			"fieldname": "service_type",
			"fieldtype": "Link",
			"options": "Service Type",
			"width": 180,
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
			"label": _("Suspension Class"),
			"fieldname": "suspension_reason",
			"fieldtype": "Data",
			"width": 150,
		},
		{
			"label": _("Administrative Reason"), "fieldname": "administrative_reason",
			"fieldtype": "Link", "options": "Suspension Reason", "width": 170,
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


def get_data(cycles):
	premises_names = sorted({c.premises for c in cycles if c.premises})
	premises_map = {}
	if premises_names:
		premises = read_rows(
			"Premises", ["name", "sector", "block", "house_number"],
			{"name": ["in", premises_names]},
		)
		premises_map = {p.name: p for p in premises or []}

	rows = []
	for c in cycles:
		p = premises_map.get(c.premises, {})
		rows.append(
			{
				"cycle": c.name,
				"full_name": c.full_name,
				"status": _(c.status),
				"status_key": c.status,
				"cancelled": c.cancelled,
				"service_contract": c.service_contract,
				"contract_service": c.contract_service,
				"service_type": c.service_type,
				"sector": p.get("sector") or "-",
				"block": _to_int(p.get("block")),
				"house_number": _to_int(p.get("house_number")),
				"administrative_reason": c.administrative_reason,
				"suspension_reason": _(c.suspension_reason) if c.suspension_reason else "",
				"scheduled_suspension_date": c.scheduled_suspension_date,
				"executed_suspension_date": c.executed_suspension_date,
				"reconnection_final_amount": c.reconnection_final_amount or 0,
				"executed_reconnection_date": c.executed_reconnection_date,
				"outstanding": sum(c.balances.values()),
			}
		)

	rows.sort(key=lambda r: (r["block"] or 0, r["house_number"] or 0, str(r["scheduled_suspension_date"] or "")))
	return rows


def get_report_summary(cycles):
	if not cycles:
		return []

	counts = Counter(c.status for c in cycles)
	# The same obligation may support suspensions of several services.
	balances = {name: amount for cycle in cycles for name, amount in cycle.balances.items()}

	return [
		{
			"value": counts["Suspension Scheduled"],
			"label": _("Suspension Scheduled"),
			"datatype": "Int",
			"indicator": "Orange",
		},
		{
			"value": sum(c.active_suspension for c in cycles),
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
			"value": counts["Closed by Termination"],
			"label": _("Closed by Termination"),
			"datatype": "Int",
			"indicator": "Gray",
		},
		{
			"value": counts["Cancelled"],
			"label": _("Cancelled", context="Suspensions"),
			"datatype": "Int",
			"indicator": "Gray",
		},
		{
			"value": sum(balances.values()),
			"label": _("Total Outstanding"),
			"datatype": "Currency",
			"indicator": "Red",
		},
	]

# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Aging Report differentiating issued, overdue, reserved, refinanced unissued, and projected surcharges."""

from __future__ import annotations

from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import cint, date_diff, flt, getdate, nowdate

from qota.billing.doctype.service_charge.service_charge import project_monthly_bill_late_surcharges_batch
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	get_monthly_bill_obligations_batch,
	get_operative_monthly_bill,
	has_live_reservation,
)
from qota.collections.doctype.debt_refinancing.debt_refinancing import (
	get_active_refinancing_aging_summary,
)
from qota.common.dates import local_now
from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.common.money import to_decimal


def execute(filters=None):
	filters = filters or {}
	columns = get_columns()
	data = get_data(filters)
	summary = get_report_summary(data)
	return columns, data, None, None, summary


def get_columns():
	return [
		{"label": _("Contract"), "fieldname": "contract", "fieldtype": "Link", "options": "Service Contract", "width": 120},
		{"label": _("Subscriber Name"), "fieldname": "subscriber_name", "fieldtype": "Data", "width": 180},
		{"label": _("Location"), "fieldname": "location", "fieldtype": "Data", "width": 135},
		{"label": _("Total Outstanding"), "fieldname": "total_outstanding", "fieldtype": "Currency", "width": 130},
		{"label": _("Not Due"), "fieldname": "not_due", "fieldtype": "Currency", "width": 110},
		{"label": _("Historical Debt"), "fieldname": "historical_debt", "fieldtype": "Currency", "width": 130},
		{"label": _("Overdue Total"), "fieldname": "overdue_total", "fieldtype": "Currency", "width": 120},
		{"label": _("1-30 Days"), "fieldname": "range_1", "fieldtype": "Currency", "width": 105},
		{"label": _("31-60 Days"), "fieldname": "range_2", "fieldtype": "Currency", "width": 105},
		{"label": _("61-90 Days"), "fieldname": "range_3", "fieldtype": "Currency", "width": 105},
		{"label": _("91+ Days"), "fieldname": "range_4", "fieldtype": "Currency", "width": 105},
		{"label": _("Reserved Amount"), "fieldname": "reserved_amount", "fieldtype": "Currency", "width": 125},
		{"label": _("Unissued Refinancing Principal"), "fieldname": "unissued_refinancing", "fieldtype": "Currency", "width": 150},
		{"label": _("Projected Late Surcharges"), "fieldname": "projected_surcharges", "fieldtype": "Currency", "width": 145},
		{"label": _("Collectability Status"), "fieldname": "collectability_status", "fieldtype": "Data", "width": 155},
	]


def get_data(filters):
	"""Return outstanding debt grouped by contract, keeping reserved obligations visible without duplicating capital."""
	filters = filters or {}
	service_contract_filter = (filters.get("service_contract") or "").strip()
	subscriber_filter = (filters.get("subscriber") or "").strip()
	premises_filter = (filters.get("premises") or "").strip()
	if service_contract_filter:
		frappe.has_permission("Service Contract", "read", doc=service_contract_filter, throw=True)
	if subscriber_filter:
		frappe.has_permission("Subscriber", "read", doc=subscriber_filter, throw=True)
	if premises_filter:
		frappe.has_permission("Premises", "read", doc=premises_filter, throw=True)

	report_date = getdate(filters.get("to_date") or nowdate())
	now = local_now()
	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)

	dle_filters = {"outstanding_amount": [">", 0], "docstatus": ["!=", 2]}
	if service_contract_filter:
		dle_filters["service_contract"] = service_contract_filter

	entries = frappe.get_all(
		"Debt Ledger Entry",
		filters=dle_filters,
		fields=[
			"name",
			"service_contract",
			"entry_type",
			"monthly_bill", "is_independent_charge", "reference_name", "reference_doctype",
			"outstanding_amount",
			"due_date",
			"is_reserved",
			"reserved_until",
			"reserved_by_refinancing",
		],
	)

	# Include active refinancing unissued principal (without adding to total_outstanding emitted ledger)
	unissued_by_contract, ref_status_by_contract = get_active_refinancing_aging_summary(
		service_contract=service_contract_filter or None
	)

	contract_names = list({e.service_contract for e in entries} | set(unissued_by_contract.keys()))
	if not contract_names:
		return []

	contract_filters = {"name": ["in", contract_names]}
	if subscriber_filter:
		contract_filters["subscriber"] = subscriber_filter
	if premises_filter:
		contract_filters["premises"] = premises_filter

	contracts = frappe.get_list(
		"Service Contract",
		filters=contract_filters,
		fields=["name", "full_name", "premises", "status"],
		limit_page_length=0,
	)
	contract_map = {c.name: c for c in contracts}
	if not contract_map:
		return []

	premises_names = list({c.premises for c in contracts if c.premises})
	premises = (
		frappe.get_all(
			"Premises",
			filters={"name": ["in", premises_names]},
			fields=["name", "block", "house_number"],
		)
		if premises_names
		else []
	)
	premises_map = {p.name: p for p in premises}

	include_projected = cint(filters.get("include_projected_surcharges") or 0)
	grouped_data: dict[str, dict] = {}

	def _ensure_row(cid: str):
		if cid in grouped_data:
			return grouped_data[cid]
		contract = contract_map.get(cid)
		if not contract:
			return None
		p = premises_map.get(contract.premises, frappe._dict())
		grouped_data[cid] = {
			"contract": cid,
			"subscriber_name": contract.full_name,
			"location": _("Block: {0} House: {1}").format(p.get("block"), p.get("house_number")),
			"total_outstanding": zero,
			"not_due": zero,
			"historical_debt": zero,
			"overdue_total": zero,
			"range_1": zero,
			"range_2": zero,
			"range_3": zero,
			"range_4": zero,
			"reserved_amount": zero,
			"unissued_refinancing": unissued_by_contract.get(cid, zero),
			"projected_surcharges": zero,
			"collectability_status": "",
		}
		return grouped_data[cid]

	overdue_bills = (
		sorted(
			{
				bill
				for d in entries
				if d.service_contract in contract_map
				and to_decimal(d.outstanding_amount, quantum) > zero
				and (bill := get_operative_monthly_bill(d))
				and (date_diff(report_date, d.due_date) if d.due_date else 0) > 0
			}
		)
		if include_projected
		else []
	)
	bill_obligations_map = (
		get_monthly_bill_obligations_batch(overdue_bills, operative_only=True) if overdue_bills else {}
	)

	late_sources = {
		bill: next((entry.name for entry in entries if entry.entry_type == "Monthly Fee"), None)
		for bill, entries in bill_obligations_map.items()
	}
	projections = project_monthly_bill_late_surcharges_batch(late_sources.values(), report_date)
	projected_bills = set()
	for d in entries:
		if to_decimal(d.outstanding_amount, quantum) <= zero:
			continue
		row = _ensure_row(d.service_contract)
		if not row:
			continue

		amount = to_decimal(d.outstanding_amount, quantum)
		row["total_outstanding"] = (row["total_outstanding"] + amount).quantize(quantum)
		if has_live_reservation(d, now):
			row["reserved_amount"] = (row["reserved_amount"] + amount).quantize(quantum)

		days = date_diff(report_date, d.due_date) if d.due_date else 0
		if d.entry_type == "Historical Debt":
			row["historical_debt"] += amount
		elif days <= 0:
			row["not_due"] = (row["not_due"] + amount).quantize(quantum)
		else:
			row["overdue_total"] = (row["overdue_total"] + amount).quantize(quantum)
			if days <= 30:
				row["range_1"] = (row["range_1"] + amount).quantize(quantum)
			elif days <= 60:
				row["range_2"] = (row["range_2"] + amount).quantize(quantum)
			elif days <= 90:
				row["range_3"] = (row["range_3"] + amount).quantize(quantum)
			else:
				row["range_4"] = (row["range_4"] + amount).quantize(quantum)

		bill = get_operative_monthly_bill(d)
		if include_projected and bill and bill not in projected_bills and days > 0:
			projected_bills.add(bill)
			for proj in projections.get(late_sources.get(bill), ()):
				row["projected_surcharges"] = (
					row["projected_surcharges"] + to_decimal(proj["amount"], quantum)
				).quantize(quantum)

	for cid in unissued_by_contract:
		_ensure_row(cid)

	output = []
	for cid, row in sorted(grouped_data.items()):
		statuses = ref_status_by_contract.get(cid, set())
		if row["reserved_amount"] >= quantum and row["reserved_amount"] == row["total_outstanding"]:
			status_label = _("Reserved (Pending Down Payment)")
		elif row["reserved_amount"] >= quantum:
			status_label = _("Partially Reserved")
		elif "Active" in statuses and row["overdue_total"] >= quantum:
			status_label = _("Overdue + Active Refinancing")
		elif "Active" in statuses:
			status_label = _("Active Refinancing")
		elif row["overdue_total"] >= quantum:
			status_label = _("Overdue")
		else:
			status_label = _("Current")

		row["collectability_status"] = status_label
		for k in (
			"total_outstanding",
			"not_due",
			"historical_debt",
			"overdue_total",
			"range_1",
			"range_2",
			"range_3",
			"range_4",
			"reserved_amount",
			"unissued_refinancing",
			"projected_surcharges",
		):
			row[k] = float(row[k])
		output.append(row)

	return output


def get_report_summary(data):
	if not data:
		return []
	return [
		{
			"value": sum(flt(r["total_outstanding"]) for r in data),
			"label": _("Total Emitted Outstanding"),
			"datatype": "Currency",
			"indicator": "Orange",
		},
		{
			"value": sum(flt(r["overdue_total"]) for r in data),
			"label": _("Overdue Debt"),
			"datatype": "Currency",
			"indicator": "Red",
		},
		{
			"value": sum(flt(r["reserved_amount"]) for r in data),
			"label": _("Reserved Under Pending Refinancing"),
			"datatype": "Currency",
			"indicator": "Blue",
		},
		{
			"value": sum(flt(r["unissued_refinancing"]) for r in data),
			"label": _("Unissued Refinancing Principal"),
			"datatype": "Currency",
			"indicator": "Purple",
		},
	]

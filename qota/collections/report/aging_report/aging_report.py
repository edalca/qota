# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Aging Report differentiating issued, overdue, reserved, refinanced unissued, and projected surcharges."""

from __future__ import annotations

from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import cint, date_diff, flt, getdate, nowdate

from qota.billing.doctype.service_charge.service_charge import project_monthly_bill_late_surcharges
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	get_monthly_bill_obligations,
	get_operative_monthly_bill,
	has_live_reservation,
)
from qota.common.dates import local_now
from qota.common.money import get_currency_quantum, to_decimal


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
	report_date = getdate(filters.get("to_date") or nowdate())
	now = local_now()
	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)


	dle_filters = {"outstanding_amount": [">", 0], "docstatus": ["!=", 2]}
	if filters.get("service_contract"):
		dle_filters["service_contract"] = filters.get("service_contract")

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
	ref_filters = {"docstatus": 1, "status": ["in", ["Active", "Pending Down Payment"]]}
	if filters.get("service_contract"):
		ref_filters["service_contract"] = filters.get("service_contract")
	active_refs = frappe.get_all(
		"Debt Refinancing",
		filters=ref_filters,
		fields=["service_contract", "status", "unissued_principal"],
	)
	unissued_by_contract: dict[str, Decimal] = {}
	ref_status_by_contract: dict[str, set[str]] = {}
	for r in active_refs:
		ref_status_by_contract.setdefault(r.service_contract, set()).add(r.status)
		if r.status == "Active":
			unissued_by_contract[r.service_contract] = (
				unissued_by_contract.get(r.service_contract, zero)
				+ to_decimal(r.unissued_principal, quantum)
			).quantize(quantum)

	contract_names = list({e.service_contract for e in entries} | set(unissued_by_contract.keys()))
	if not contract_names:
		return []

	contracts = frappe.get_all(
		"Service Contract",
		filters={"name": ["in", contract_names]},
		fields=["name", "full_name", "premises", "status"],
	)
	contract_map = {c.name: c for c in contracts}

	premises_names = list({c.premises for c in contracts if c.premises})
	premises = frappe.get_all(
		"Premises",
		filters={"name": ["in", premises_names]},
		fields=["name", "block", "house_number"],
	)
	premises_map = {p.name: p for p in premises}

	premises_filter = filters.get("premises")
	include_projected = cint(filters.get("include_projected_surcharges") or 0)
	grouped_data: dict[str, dict] = {}

	def _ensure_row(cid: str):
		if cid in grouped_data:
			return grouped_data[cid]
		contract = contract_map.get(cid)
		if not contract:
			return None
		if premises_filter and contract.premises != premises_filter:
			return None
		p = premises_map.get(contract.premises, frappe._dict())
		grouped_data[cid] = {
			"contract": cid,
			"subscriber_name": contract.full_name,
			"location": _("Block: {0} House: {1}").format(p.get("block"), p.get("house_number")),
			"total_outstanding": zero,
			"not_due": zero,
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
		if days <= 0:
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
			original = next((entry.name for entry in get_monthly_bill_obligations(bill, operative_only=True)
			                 if entry.entry_type == "Monthly Fee"), None)
			for proj in project_monthly_bill_late_surcharges(original, report_date):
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

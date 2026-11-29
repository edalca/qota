# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import frappe
from frappe import _


def execute(filters=None):
	filters = frappe._dict(filters or {})
	columns = [
		_column("regularization", _("Billing Regularization"), "Link", 170, "Billing Regularization"),
		_column("mode", _("Regularization Mode"), "Data", 145),
		_column("result", _("Execution Result"), "Data", 155),
		_column("service_contract", _("Service Contract"), "Link", 125, "Service Contract"),
		_column("subscriber", _("Subscriber"), "Link", 125, "Subscriber"),
		_column("monthly_bill", _("Original Monthly Bill"), "Link", 155, "Monthly Bill"),
		_column("replacement_bill", _("Replacement Monthly Bill"), "Link", 155, "Monthly Bill"),
		_column("billing_period", _("Period"), "Data", 90),
		_column("source_debt", _("Original Obligation"), "Link", 160, "Debt Ledger Entry"),
		_column("adjustment_debt", _("Adjustment Obligation"), "Link", 160, "Debt Ledger Entry"),
		_column("original_amount", _("Original Net Amount"), "Currency", 125),
		_column("current_amount", _("Current Economic Amount"), "Currency", 125),
		_column("target_amount", _("Corrected Net Amount"), "Currency", 125),
		_column("delta", _("Economic Difference"), "Currency", 125),
		_column("debt_reduction", _("Debt Reduction"), "Currency", 120),
		_column("waived_amount", _("Waived Amount"), "Currency", 120),
		_column("available_credit", _("Available Credit"), "Currency", 120),
		_column("late_fee_credit", _("Late Payment Surcharge Credit"), "Currency", 120),
		_column("due_date", _("Due Date"), "Date", 100),
		_column("authorized_by", _("Authorized By"), "Link", 145, "User"),
		_column("executed_at", _("Executed At"), "Datetime", 150),
		_column("reversed_at", _("Reversed At"), "Datetime", 150),
		_column("result_message", _("Result Explanation"), "Data", 300),
	]
	parent_filters = {"docstatus": ["in", [1, 2]]}
	for field in ("mode", "service_rate"):
		if filters.get(field):
			parent_filters[field] = filters[field]
	if limits := [filters.get("from_date"), filters.get("to_date")]:
		if all(limits):
			parent_filters["authorized_at"] = ["between", [limits[0], f"{limits[1]} 23:59:59"]]
		elif limits[0]:
			parent_filters["authorized_at"] = [">=", limits[0]]
		elif limits[1]:
			parent_filters["authorized_at"] = ["<=", f"{limits[1]} 23:59:59"]
	parents = frappe.get_list(
		"Billing Regularization", filters=parent_filters,
		fields=["name", "mode", "authorized_by", "reversed_at"], limit_page_length=0,
	)
	if not parents:
		return columns, []
	index = {row.name: row for row in parents}
	child_filters = {"parenttype": "Billing Regularization", "parent": ["in", sorted(index)]}
	for field in ("service_contract", "result", "adjustment_debt"):
		if filters.get(field):
			child_filters[field] = filters[field]
	rows = frappe.get_all(
		"Billing Regularization Item", filters=child_filters, fields=["parent", *[
			column["fieldname"] for column in columns if column["fieldname"] not in {
				"regularization", "mode", "authorized_by", "reversed_at",
			}
		]], order_by="parent desc, idx asc",
	)
	visible = {
		contract for contract in {row.service_contract for row in rows}
		if frappe.has_permission("Service Contract", "read", contract)
	}
	for row in rows:
		parent = index[row.parent]
		row.update(
			regularization=parent.name,
			mode=_(parent.mode),
			result=_(row.result),
			authorized_by=parent.authorized_by,
			reversed_at=parent.reversed_at,
		)
	return columns, [row for row in rows if row.service_contract in visible]


def _column(fieldname, label, fieldtype, width, options=None):
	return dict(fieldname=fieldname, label=label, fieldtype=fieldtype, width=width, options=options)

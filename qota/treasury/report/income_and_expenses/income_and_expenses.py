# Copyright (c) 2026, Edwin Carrillo and Contributors
# For license information, please see license.txt

"""Recognized income and expenses, with financial reversals on their effective dates."""

import frappe
from frappe import _
from frappe.utils import cint, getdate

from qota.common.money import to_decimal
from qota.treasury.report.common import (
	ADVANCE,
	LEDGER,
	RECONCILIATION,
	ZERO,
	authorized_references,
	can_see_container,
	column,
	container_rows,
	cycle_quantum,
	date_filters,
	get_report_cycle,
	money_column,
	operation_amounts,
	read_ledger,
	read_rows,
	require_report,
	summary_value,
	visible_containers,
	with_currency_precision,
)

_COLLECTION = "Collection"
_INCOME = "Income"
_EXPENSE = "Expense"
_LOSS = "Written-Off Shortage"
_SURPLUS = "Surplus Recognition"
_SETTLED_EXPENSE = "Settled Expense"
_MOVEMENTS = {
	"Payment Receipt Cash": (_COLLECTION, 1),
	"Bank Deposit Confirmation": (_COLLECTION, 1),
	"Bank Deposit Confirmation Reversal": (_COLLECTION, -1),
	"Bank Deposit Refund": (_COLLECTION, -1),
	"Bank Deposit Refund Reversal": (_COLLECTION, 1),
	"Historical Bank Receipt Refund": (_COLLECTION, -1),
	"Receipt Cancellation Refund": (_COLLECTION, -1),
	"Subscriber Advance Refund": (_COLLECTION, -1),
	"Subscriber Advance Refund Reversal": (_COLLECTION, 1),
	"Direct Income": (_INCOME, 1),
	"Direct Income Reversal": (_INCOME, -1),
	"Reconciliation Surplus Recognition": (_SURPLUS, 1),
	"Reconciliation Reversal": (_SURPLUS, -1),
	"Direct Expense": (_EXPENSE, 1),
	"Direct Expense Reversal": (_EXPENSE, -1),
}
_INCOME_CATEGORIES = {_COLLECTION, _INCOME, _SURPLUS}


def execute(filters=None):
	require_report(LEDGER)
	filters = filters or {}
	columns = [
		column("posting_date", _("Posting Date"), "Date"),
		column("classification", _("Classification"), width=185),
		column("container_type", _("Container Type")),
		column("container_name", _("Container"), "Dynamic Link", "container_type", 155),
		column("reference_doctype", _("Reference DocType"), width=175),
		column("reference_name", _("Reference Name"), "Dynamic Link", "reference_doctype", 145),
		money_column("income", _("Income")),
		money_column("expense", _("Expense")),
	]
	scope = visible_containers(filters)
	cycle = get_report_cycle(filters.get("enablement_cycle"))
	if not cycle:
		return columns, []

	rows = [
		*_ledger_events(filters, cycle, scope),
		*_write_off_events(filters, cycle, scope),
		*_fund_expense_events(filters, cycle, scope),
	]
	rows.sort(key=lambda row: (row["posting_date"], row["container_name"], row.get("reference_name") or ""))
	income = sum((row["income"] for row in rows), ZERO)
	expense = sum((row["expense"] for row in rows), ZERO)
	return (
		with_currency_precision(columns, cycle),
		rows,
		None,
		None,
		[
			summary_value(_("Income"), income, cycle),
			summary_value(_("Expense"), expense, cycle),
			summary_value(_("Net Income"), income - expense, cycle),
		],
	)


def _ledger_events(filters, cycle, scope):
	records = read_ledger(
		[
			"name",
			"posting_date",
			"currency",
			"container_type",
			"container_name",
			"movement_type",
			"amount",
			"reverses_entry",
			"reference_doctype",
			"reference_name",
		],
		[
			["enablement_cycle", "=", cycle.name],
			["movement_type", "in", list(_MOVEMENTS)],
			*date_filters(filters),
		],
		scope,
	)
	reversal_references = {
		row.reverses_entry
		for row in records
		if row.movement_type == "Reconciliation Reversal" and row.reverses_entry
	}
	reverses_surplus = (
		{
			row.name
			for row in read_rows(
				LEDGER,
				["name"],
				{
					"name": ["in", list(reversal_references)],
					"movement_type": "Reconciliation Surplus Recognition",
				},
			)
		}
		if reversal_references
		else set()
	)
	visible_references = authorized_references(records)
	quantum = cycle_quantum(cycle)
	result = []
	for row in records:
		if row.movement_type == "Reconciliation Reversal" and row.reverses_entry not in reverses_surplus:
			continue
		category, sign = _MOVEMENTS[row.movement_type]
		key = (row.reference_doctype, row.reference_name)
		result.append(
			_event(
				row.posting_date,
				cycle.currency,
				row.container_type,
				row.container_name,
				category,
				sign * to_decimal(row.amount, quantum),
				key if key in visible_references else (),
			)
		)
	return result


def _write_off_events(filters, cycle, scope):
	operations = container_rows(
		read_rows(
			RECONCILIATION,
			["name", "operation_type", "posting_date", "cancelled_at", "container_type", "container_name"],
			{"enablement_cycle": cycle.name, "docstatus": ["in", [1, 2]], "operation_type": "Write-off"},
		),
		scope,
	)
	amounts = operation_amounts(operations, cycle_quantum(cycle))
	return [
		_event(
			date,
			cycle.currency,
			row.container_type,
			row.container_name,
			_LOSS,
			sign * amounts.get(row.name, ZERO),
			(RECONCILIATION, row.name),
		)
		for row in operations
		for date, sign in _recognition_dates(row.posting_date, row.cancelled_at, filters)
	]


def _fund_expense_events(filters, cycle, scope):
	settlements = {
		row.name: row
		for row in read_rows(
			"Fund Settlement",
			["name", "posting_date", "modified", "docstatus"],
			{"enablement_cycle": cycle.name, "docstatus": ["in", [1, 2]]},
		)
	}
	if not settlements:
		return []
	# A settlement allows its expense links to be read. Expense and advance
	# amounts are loaded from their own native permission-filtered populations.
	links = frappe.get_all(
		"Fund Settlement Expense",
		fields=["parent", "expense_receipt"],
		filters={
			"parent": ["in", list(settlements)],
			"parenttype": "Fund Settlement",
			"parentfield": "expenses",
		},
	)
	if not links:
		return []
	expenses = {
		row.name: row
		for row in read_rows(
			"Expense Receipt",
			["name", "fund_advance", "amount"],
			{
				"name": ["in", [row.expense_receipt for row in links]],
				"enablement_cycle": cycle.name,
				"funding_source_type": "Fund Advance",
				"docstatus": ["in", [1, 2]],
			},
		)
		if row.get("fund_advance")
	}
	if not expenses:
		return []
	origins = {
		row.name: row
		for row in read_rows(
			ADVANCE,
			["name", "origin_type", "origin_name"],
			{"name": ["in", list({expense.fund_advance for expense in expenses.values()})]},
		)
		if can_see_container(scope, row.origin_type, row.origin_name)
	}
	result = []
	quantum = cycle_quantum(cycle)
	for link in links:
		expense = expenses.get(link.expense_receipt)
		if not expense or expense.fund_advance not in origins:
			continue
		settlement = settlements[link.parent]
		origin = origins[expense.fund_advance]
		cancelled_at = settlement.modified if cint(settlement.docstatus) == 2 else None
		for date, sign in _recognition_dates(settlement.posting_date, cancelled_at, filters):
			result.append(
				_event(
					date,
					cycle.currency,
					origin.origin_type,
					origin.origin_name,
					_SETTLED_EXPENSE,
					sign * to_decimal(expense.amount, quantum),
					("Expense Receipt", expense.name),
				)
			)
	return result


def _recognition_dates(posting_date, reversed_at, filters):
	start = getdate(filters["from_date"]) if filters.get("from_date") else None
	end = getdate(filters["to_date"]) if filters.get("to_date") else None
	for value, sign in ((posting_date, 1), (reversed_at, -1)):
		if value:
			date = getdate(value)
			if (not start or date >= start) and (not end or date <= end):
				yield date, sign


def _event(date, currency, container_type, container_name, category, amount, reference):
	is_income = category in _INCOME_CATEGORIES
	labels = {
		_COLLECTION: _("Collection"),
		_INCOME: _("Income"),
		_EXPENSE: _("Expense"),
		_LOSS: _("Written-Off Shortage"),
		_SURPLUS: _("Surplus Recognition"),
		_SETTLED_EXPENSE: _("Settled Expense"),
	}
	return {
		"posting_date": getdate(date),
		"currency": currency,
		"container_type": container_type,
		"container_name": container_name,
		"classification": labels[category],
		"reference_doctype": reference[0] if reference else None,
		"reference_name": reference[1] if reference else None,
		"income": amount if is_income else ZERO,
		"expense": ZERO if is_income else amount,
	}

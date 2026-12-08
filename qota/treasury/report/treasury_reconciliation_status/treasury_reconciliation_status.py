# Copyright (c) 2026, Edwin Carrillo and Contributors
# For license information, please see license.txt

from frappe import _
from frappe.utils import cint, getdate

from qota.treasury.report.common import (
	ACCOUNT_RECONCILIATION,
	CYCLE,
	ITEM,
	RECONCILIATION,
	can_see_container,
	column,
	container_rows,
	cycle_quantum,
	date_filters,
	get_report_cycle,
	money_column,
	operation_amounts,
	read_rows,
	require_report,
	visible_containers,
	with_currency_precision,
)

_SOURCES = (ITEM, RECONCILIATION, ACCOUNT_RECONCILIATION)


def execute(filters=None):
	require_report(CYCLE)
	filters = filters or {}
	columns = [
		column("date", _("Date"), "Date"),
		column("record_type", _("Record Type"), width=205),
		column("name", _("Record"), "Dynamic Link", "record_type", 160),
		column("container_type", _("Container Type")),
		column("container_name", _("Container"), "Dynamic Link", "container_type", 155),
		column("classification", _("Classification"), width=175),
		column("status", _("Status")),
		money_column("amount", _("Amount")),
		money_column("pending_amount", _("Pending Amount")),
		money_column("registered_balance", _("Registered Balance")),
		money_column("observed_balance", _("Observed Balance")),
		money_column("difference", _("Difference")),
	]
	scope = visible_containers(filters)
	cycle = get_report_cycle(filters.get("enablement_cycle"))
	if not cycle:
		return columns, []

	stream = filters.get("record_type")
	selected = (stream,) if stream in _SOURCES else _SOURCES
	rows = []
	for source in selected:
		if source == ITEM:
			rows.extend(_item_rows(filters, cycle, scope))
		elif source == RECONCILIATION:
			rows.extend(_operation_rows(filters, cycle, scope))
		else:
			rows.extend(_account_rows(filters, cycle, scope))
	return with_currency_precision(columns, cycle), sorted(rows, key=lambda row: (getdate(row["date"]), row["name"]), reverse=True)


def _item_rows(filters, cycle, scope):
	rows = container_rows(
		read_rows(
			ITEM,
			[
				"name",
				"item_type",
				"status",
				"detected_at",
				"container_type",
				"container_name",
				"original_amount",
				"pending_amount",
				"currency",
			],
			[["enablement_cycle", "=", cycle.name], *date_filters(filters, "detected_at", datetime=True)],
		),
		scope,
	)
	return [
		{
			**row,
			"date": getdate(row.detected_at),
			"record_type": ITEM,
			"classification": _(row.item_type),
			"status": _(row.status),
			"amount": row.original_amount,
		}
		for row in rows
	]


def _operation_rows(filters, cycle, scope):
	visible = visible_containers()
	operations = [
		row
		for row in read_rows(
			RECONCILIATION,
			[
				"name",
				"operation_type",
				"status",
				"posting_date",
				"container_type",
				"container_name",
				"recovery_destination_type",
				"recovery_destination_name",
				"currency",
			],
			[["enablement_cycle", "=", cycle.name], ["docstatus", "in", [1, 2]], *date_filters(filters)],
		)
		if can_see_container(visible, row.container_type, row.container_name)
		and (
			not row.recovery_destination_type
			or can_see_container(visible, row.recovery_destination_type, row.recovery_destination_name)
		)
		and (
			can_see_container(scope, row.container_type, row.container_name)
			or can_see_container(scope, row.recovery_destination_type, row.recovery_destination_name)
		)
	]
	amounts = operation_amounts(operations, cycle_quantum(cycle))
	return [
		{
			"name": row.name,
			"date": row.posting_date,
			"record_type": RECONCILIATION,
			"container_type": row.container_type,
			"container_name": row.container_name,
			"currency": row.currency,
			"classification": _(row.operation_type),
			"status": _(row.status),
			"amount": amounts.get(row.name),
		}
		for row in operations
	]


def _account_rows(filters, cycle, scope):
	records = container_rows(
		read_rows(
			ACCOUNT_RECONCILIATION,
			[
				"name",
				"result",
				"status",
				"posting_date",
				"target_type",
				"target_name",
				"registered_balance",
				"observed_balance",
				"difference",
				"currency",
			],
			[["enablement_cycle", "=", cycle.name], ["docstatus", "=", 1], *date_filters(filters)],
			"posting_date desc, reconciled_at desc, name desc",
		),
		scope,
		"target_type",
		"target_name",
	)
	seen = set()
	rows = []
	for row in records:
		target = row.target_type, row.target_name
		if target in seen and not cint(filters.get("include_account_history")):
			continue
		seen.add(target)
		rows.append(
			{
				**row,
				"date": row.posting_date,
				"record_type": ACCOUNT_RECONCILIATION,
				"container_type": row.target_type,
				"container_name": row.target_name,
				"classification": _(row.result),
				"status": _(row.status),
			}
		)
	return rows

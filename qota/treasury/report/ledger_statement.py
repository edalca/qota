# Copyright (c) 2026, Edwin Carrillo and Contributors
# For license information, please see license.txt

"""Shared presentation for account and collection point statements."""

import frappe
from frappe import _

from qota.common.money import to_decimal
from qota.treasury.report.common import (
	LEDGER,
	MULTI_CONTAINER_REFERENCES,
	SESSION,
	authorized_references,
	column,
	cycle_quantum,
	date_filters,
	money_column,
	read_container_balances,
	read_ledger,
	read_rows,
)

_STATEMENT_FIELDS = [
	"name",
	"posting_date",
	"posting_datetime",
	"container_type",
	"container_name",
	"movement_type",
	"reference_doctype",
	"reference_name",
	"currency",
	"physical_delta",
	"available_delta",
	"physical_balance_after",
	"available_balance_after",
	"verification_reserve_delta",
	"custodial_reserve_delta",
	"surplus_reserve_delta",
	"expense_hold_delta",
	"transfer_reserve_delta",
	"cash_session",
]


def statement_columns():
	return [
		column("posting_date", _("Posting Date"), "Date"),
		column("posting_datetime", _("Recorded At"), "Datetime", width=175),
		column("name", _("Treasury Ledger Entry"), "Link", LEDGER, 155),
		column("cash_session", _("Cash Session"), "Link", SESSION),
		column("movement_type", _("Movement Type"), width=210),
		column("reference_doctype", _("Reference DocType")),
		column("reference_name", _("Reference Name"), "Dynamic Link", "reference_doctype", 155),
		money_column("physical_delta", _("Physical Movement")),
		money_column("available_delta", _("Available Movement")),
		money_column("transfer_reserve_delta", _("Transfer Reserve Movement"), 160),
		money_column("other_reserve_delta", _("Other Reserve Movement"), 160),
		money_column("physical_balance_after", _("Physical Balance After"), 155),
		money_column("available_balance_after", _("Available Balance After"), 155),
	]


def statement_rows(filters, cycle, containers):
	rows = read_ledger(
		_STATEMENT_FIELDS,
		[["enablement_cycle", "=", cycle.name], *date_filters(filters)],
		containers,
	)
	if not rows:
		return []

	all_balances = {
		(balance.container_type, balance.container_name)
		for balance in read_container_balances(cycle.name, containers)
	}
	links = authorized_references(rows)
	session_names = {row.cash_session for row in rows if row.cash_session}
	visible_sessions = {
		row.name for row in read_rows(SESSION, ["name"], {"name": ["in", list(session_names)]})
	} if session_names else set()
	quantum = cycle_quantum(cycle)
	for row in rows:
		if (row.reference_doctype, row.reference_name) not in links:
			if row.reference_doctype in MULTI_CONTAINER_REFERENCES:
				# Linking the underlying entry would also expose the stored counterpart.
				row.name = None
			row.reference_doctype = row.reference_name = None
		if row.cash_session not in visible_sessions:
			row.cash_session = None
		row.other_reserve_delta = sum(
			to_decimal(row.get(field), quantum)
			for field in (
				"verification_reserve_delta",
				"custodial_reserve_delta",
				"surplus_reserve_delta",
				"expense_hold_delta",
			)
		)
		if (row.container_type, row.container_name) not in all_balances:
			row.physical_balance_after = row.available_balance_after = None
		for field in (
			"physical_delta", "available_delta", "transfer_reserve_delta",
			"physical_balance_after", "available_balance_after",
		):
			if row.get(field) is not None:
				row[field] = to_decimal(row[field], quantum)
		row.movement_type = _(row.movement_type)
	return rows

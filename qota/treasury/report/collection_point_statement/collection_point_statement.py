# Copyright (c) 2026, Edwin Carrillo and Contributors
# For license information, please see license.txt

import frappe

from qota.treasury.report.cash_session_summary.cash_session_summary import session_totals_for_statement
from qota.treasury.report.common import (
	LEDGER,
	POINT,
	SESSION,
	get_report_cycle,
	require_report,
	visible_containers,
	with_currency_precision,
)
from qota.treasury.report.ledger_statement import statement_columns, statement_rows


def execute(filters=None):
	require_report(POINT)
	frappe.has_permission(SESSION, "read", throw=True)
	filters = filters or {}
	point = filters.get("collection_point")
	cycle = get_report_cycle(filters.get("enablement_cycle"))
	containers = visible_containers({"collection_point": point}) if point else None
	if not frappe.has_permission(LEDGER, "read"):
		return session_totals_for_statement(filters, cycle, containers)
	return with_currency_precision(statement_columns(), cycle), statement_rows(filters, cycle, containers) if cycle and containers else []

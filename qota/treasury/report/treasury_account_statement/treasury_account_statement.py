# Copyright (c) 2026, Edwin Carrillo and Contributors
# For license information, please see license.txt

from qota.treasury.report.common import (
	LEDGER,
	get_report_cycle,
	require_report,
	visible_containers,
	with_currency_precision,
)
from qota.treasury.report.ledger_statement import statement_columns, statement_rows


def execute(filters=None):
	require_report(LEDGER)
	columns = statement_columns()
	filters = filters or {}
	account = filters.get("treasury_account")
	if not account:
		return columns, []
	containers = visible_containers({"treasury_account": account})
	cycle = get_report_cycle(filters.get("enablement_cycle"))
	return with_currency_precision(columns, cycle), statement_rows(filters, cycle, containers) if cycle else []

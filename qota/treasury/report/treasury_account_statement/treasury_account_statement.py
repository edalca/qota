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
	bank_account = filters.get("bank_account")
	if not account and not bank_account:
		return columns, []
	scope_filter = {}
	if account:
		scope_filter["treasury_account"] = account
	if bank_account:
		scope_filter["bank_account"] = bank_account
	containers = visible_containers(scope_filter)
	cycle = get_report_cycle(filters.get("enablement_cycle"))
	return with_currency_precision(columns, cycle), statement_rows(filters, cycle, containers) if cycle else []

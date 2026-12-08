# Copyright (c) 2026, Edwin Carrillo and Contributors
# For license information, please see license.txt

from frappe import _

from qota.treasury.report.common import (
	LEDGER,
	ZERO,
	column,
	get_report_cycle,
	money_column,
	read_container_balances,
	require_report,
	summary_value,
	visible_containers,
	with_currency_precision,
)


def execute(filters=None):
	require_report(LEDGER)
	filters = filters or {}
	columns = [
		column("container_type", _("Container Type")),
		column("container_name", _("Container"), "Dynamic Link", "container_type", 165),
		column("account_type", _("Account Type")),
		money_column("physical_balance", _("Physical or Bank Balance"), 160),
		money_column("encumbered_balance", _("Nominal Reserves")),
		money_column("effective_reserved", _("Physically Backed Reserves"), 185),
		money_column("verification_reserved", _("Verification Reserve")),
		money_column("custodial_reserved", _("Custodial Reserve")),
		money_column("surplus_reserved", _("Surplus Reserve")),
		money_column("transfer_reserved", _("Transfer Reserve")),
		money_column("expense_held", _("Expense Holds")),
		money_column("impaired_reserve", _("Impaired Reserves")),
		money_column("available_balance", _("Available Balance")),
	]
	containers = visible_containers(filters)
	cycle = get_report_cycle(filters.get("enablement_cycle"))
	if not cycle:
		return columns, []

	rows = read_container_balances(cycle.name, containers)
	summary = [
		summary_value(label, sum((row[field] for row in rows), ZERO), cycle)
		for field, label in (
			("physical_balance", _("Physical or Bank Balance")),
			("effective_reserved", _("Physically Backed Reserves")),
			("impaired_reserve", _("Impaired Reserves")),
			("available_balance", _("Available Balance")),
		)
	]
	return with_currency_precision(columns, cycle), rows, None, None, summary

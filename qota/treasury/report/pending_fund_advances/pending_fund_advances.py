# Copyright (c) 2026, Edwin Carrillo and Contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.utils import getdate

from qota.common.dates import local_today
from qota.common.money import to_decimal
from qota.treasury.report.common import (
	ADVANCE,
	ZERO,
	column,
	cycle_quantum,
	get_report_cycle,
	money_column,
	read_pending_advances,
	read_rows,
	require_report,
	summary_value,
	visible_containers,
	with_currency_precision,
)

_BENEFICIARY = "Treasury Beneficiary"


def execute(filters=None):
	require_report(ADVANCE)
	filters = filters or {}
	columns = [
		column("name", _("Fund Advance"), "Link", ADVANCE),
		column("treasury_beneficiary", _("Treasury Beneficiary"), "Link", _BENEFICIARY, 155),
		column("origin_type", _("Origin Type")),
		column("origin_name", _("Origin"), "Dynamic Link", "origin_type", 145),
		column("status", _("Status")),
		column("posting_date", _("Disbursement Date"), "Date"),
		column("due_date", _("Due Date"), "Date"),
		column("days_outstanding", _("Days Outstanding"), "Int"),
		column("overdue", _("Overdue"), "Check"),
		money_column("amount", _("Disbursed Amount")),
		money_column("pending_amount", _("Pending Amount")),
	]
	containers = visible_containers(filters)
	cycle = get_report_cycle(filters.get("enablement_cycle"))
	if not cycle:
		return columns, []
	query = {"enablement_cycle": cycle.name}
	beneficiary = filters.get("treasury_beneficiary")
	if beneficiary:
		frappe.has_permission(_BENEFICIARY, "read", doc=beneficiary, throw=True)
		query["treasury_beneficiary"] = beneficiary
	as_of = local_today()
	if frappe.utils.cint(filters.get("overdue_only")):
		query["due_date"] = ["<", as_of]
	rows = read_pending_advances(
		query,
		[
			"name",
			"treasury_beneficiary",
			"origin_type",
			"origin_name",
			"status",
			"posting_date",
			"due_date",
			"amount",
			"pending_amount",
			"currency",
		],
		containers,
	)
	beneficiary_names = {row.treasury_beneficiary for row in rows if row.get("treasury_beneficiary")}
	visible_beneficiaries = (
		{row.name for row in read_rows(_BENEFICIARY, ["name"], {"name": ["in", list(beneficiary_names)]})}
		if beneficiary_names
		else set()
	)
	pending = overdue = ZERO
	quantum = cycle_quantum(cycle)
	for row in rows:
		if row.treasury_beneficiary not in visible_beneficiaries:
			row.treasury_beneficiary = None
		row.days_outstanding = max(0, (as_of - getdate(row.posting_date)).days)
		row.overdue = bool(row.due_date and getdate(row.due_date) < as_of)
		row.status = _(row.status)
		amount = to_decimal(row.pending_amount, quantum)
		pending += amount
		if row.overdue:
			overdue += amount
	summary = [
		summary_value(_("Pending Amount"), pending, cycle),
		summary_value(_("Overdue Amount"), overdue, cycle),
	]
	return with_currency_precision(columns, cycle), rows, None, None, summary

# Copyright (c) 2026, Edwin Carrillo and Contributors
# For license information, please see license.txt

from frappe import _

from qota.treasury.report.common import (
	TRANSFER,
	can_see_container,
	column,
	date_filters,
	get_report_cycle,
	money_column,
	read_transfers,
	require_report,
	visible_containers,
	with_currency_precision,
)

_STATES = ("Pending Receipt", "Received", "Rejected", "Cancelled")


def execute(filters=None):
	require_report(TRANSFER)
	filters = filters or {}
	columns = [
		column("name", _("Treasury Transfer"), width=160),
		column("emitted_at", _("Requested At"), "Datetime", width=180),
		column("decided_at", _("Decided At"), "Datetime", width=180),
		column("status", _("Status")),
		column("origin_type", _("Origin Type")),
		column("origin_name", _("Origin"), "Dynamic Link", "origin_type", 155),
		column("destination_type", _("Destination Type")),
		column("destination_name", _("Destination"), "Dynamic Link", "destination_type", 155),
		money_column("amount", _("Amount")),
		column("reference_no", _("Reference No")),
	]
	scope = visible_containers(filters)
	cycle = get_report_cycle(filters.get("enablement_cycle"))
	if not cycle:
		return columns, []
	visible = visible_containers()
	status = filters.get("status")
	query = [
		["enablement_cycle", "=", cycle.name],
		["status", "in", [status] if status in _STATES else _STATES],
		*date_filters(filters, "emitted_at", datetime=True),
	]
	rows = []
	for row, origin, destination in read_transfers(
		query,
		[
			"name",
			"emitted_at",
			"decided_at",
			"status",
			"amount",
			"currency",
			"reference_no",
			"origin_type",
			"origin_name",
			"destination_type",
			"destination_name",
		],
		visible,
	):
		if not (
			can_see_container(scope, row.origin_type, row.origin_name)
			or can_see_container(scope, row.destination_type, row.destination_name)
		):
			continue
		if not origin:
			row.origin_type = row.origin_name = None
		if not destination:
			row.destination_type = row.destination_name = None
		if not (origin and destination):
			row.name = row.reference_no = None
		row.status = _(row.status)
		rows.append(row)
	return with_currency_precision(columns, cycle), rows

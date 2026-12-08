# Copyright (c) 2026, Edwin Carrillo and Contributors
# For license information, please see license.txt

"""Cash count evidence and authorized cash movements by session."""

from collections import defaultdict
from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import getdate

from qota.common.money import to_decimal
from qota.treasury.report.common import (
	LEDGER,
	POINT,
	SESSION,
	ZERO,
	column,
	date_filters,
	get_report_cycle,
	money_column,
	read_cash_sessions,
	read_rows,
	require_report,
	visible_containers,
	with_currency_precision,
)

_SESSION_FIELDS = [
	"name",
	"collection_point",
	"collection_user",
	"status",
	"currency",
	"currency_precision",
	"opened_at",
	"closed_at",
	"expected_opening_cash",
	"counted_opening_cash",
	"opening_difference",
	"expected_closing_cash",
	"counted_closing_cash",
	"closing_difference",
	"closed_by_user",
	"is_exceptional_closure",
]
_FLOW_FIELDS = ["cash_session", "container_name", "movement_type", "physical_delta"]
_CASH_RECEIPTS = {"Payment Receipt Cash", "Combined Payment Cash Reserve"}
_OTHER_TENDERS = ("Bank Transfer", "Bank Deposit", "Card", "Check")


def execute(filters=None):
	require_report(POINT)
	frappe.has_permission(SESSION, "read", throw=True)
	filters = filters or {}
	columns = _session_columns()
	cycle = get_report_cycle(filters.get("enablement_cycle"))
	containers = visible_containers({"collection_point": filters.get("collection_point")})
	if not cycle:
		return with_currency_precision(columns, cycle), []
	session_filters = [["enablement_cycle", "=", cycle.name], ["docstatus", "=", 1]]
	session_filters.extend(date_filters(filters, "opened_at", datetime=True))
	if filters.get("status") in ("Open", "Closed"):
		session_filters.append(["status", "=", filters["status"]])
	sessions = read_cash_sessions(session_filters, _SESSION_FIELDS, containers)
	return with_currency_precision(columns, cycle), _session_rows(sessions)


def session_totals_for_statement(filters, cycle, containers):
	columns = [
		column("name", _("Cash Session"), "Link", SESSION, 150),
		column("opened_at", _("Opened At"), "Datetime", width=175),
		column("closed_at", _("Closed At"), "Datetime", width=175),
		money_column("cash_collected", _("Cash Collected")),
		money_column("cash_inflows", _("Cash Inflows")),
		money_column("cash_outflows", _("Cash Outflows")),
		money_column("cash_differences", _("Cash Differences")),
	]
	if not cycle or not containers:
		return with_currency_precision(columns, cycle), []
	sessions = read_cash_sessions(
		[["enablement_cycle", "=", cycle.name], ["docstatus", "=", 1]],
		_SESSION_FIELDS,
		containers,
	)
	movement_filters = date_filters(filters)
	session_rows = _session_rows(sessions, movement_filters, include_non_cash=False)
	return with_currency_precision(columns, cycle), [
		row
		for row in session_rows
		if row.pop("has_movements") or _inside_opening_range(row.opened_at, filters)
	]


def _inside_opening_range(opened_at, filters):
	opened_date = getdate(opened_at)
	return (not filters.get("from_date") or opened_date >= getdate(filters["from_date"])) and (
		not filters.get("to_date") or opened_date <= getdate(filters["to_date"])
	)


def _session_columns():
	return [
		column("name", _("Cash Session"), "Link", SESSION, 150),
		column("collection_point", _("Collection Point"), "Link", POINT, 145),
		column("collection_user", _("Collection User"), "Link", "Collection User"),
		column("status", _("Status")),
		column("opened_at", _("Opened At"), "Datetime", width=175),
		column("closed_at", _("Closed At"), "Datetime", width=175),
		money_column("expected_opening_cash", _("Expected Opening Cash")),
		money_column("counted_opening_cash", _("Counted Opening Cash")),
		money_column("opening_difference", _("Opening Difference")),
		money_column("cash_collected", _("Cash Collected")),
		money_column("cash_inflows", _("Cash Inflows")),
		money_column("cash_outflows", _("Cash Outflows")),
		money_column("transfer_inflows", _("Transfers Received")),
		money_column("transfer_outflows", _("Transfers Sent")),
		money_column("fund_advance_outflows", _("Fund Advances Disbursed")),
		money_column("fund_settlement_returns", _("Fund Settlement Returns")),
		money_column("non_cash_amount", _("Non-Cash Payments (Informational)"), 200),
		money_column("expected_closing_cash", _("Expected Closing Cash")),
		money_column("counted_closing_cash", _("Counted Closing Cash")),
		money_column("closing_difference", _("Closing Difference")),
		column("closed_by_user", _("Closed By"), "Link", "User"),
		column("is_exceptional_closure", _("Exceptional Closure"), "Check"),
	]


def _session_rows(sessions, movement_filters=(), *, include_non_cash=True):
	if not sessions:
		return []
	by_session = {row.name: row for row in sessions}
	quantums = {row.name: Decimal(1).scaleb(-int(row.currency_precision)) for row in sessions}
	filters = [["cash_session", "in", list(by_session)], ["container_type", "=", POINT], *movement_filters]
	if frappe.has_permission(LEDGER, "read"):
		movements = read_rows(LEDGER, _FLOW_FIELDS, filters)
	else:
		# Cash Session authorizes its custody totals. This projection is limited
		# to the already authorized sessions and does not return ledger documents.
		movements = frappe.get_all(LEDGER, fields=_FLOW_FIELDS, filters=filters)
	non_cash = _session_non_cash(by_session, quantums) if include_non_cash else {}
	flows = defaultdict(lambda: defaultdict(lambda: ZERO))
	for movement in movements:
		session = by_session[movement.cash_session]
		if movement.container_name != session.collection_point:
			continue
		flow = flows[session.name]
		flow["has_movements"] = True
		delta = to_decimal(movement.physical_delta, quantums[session.name])
		kind = movement.movement_type
		if kind in (
			"Opening Cash Shortage",
			"Opening Cash Surplus",
			"Closing Cash Shortage",
			"Closing Cash Surplus",
		):
			flow["cash_differences"] += delta
			continue
		flow["cash_inflows"] += max(ZERO, delta)
		flow["cash_outflows"] += max(ZERO, -delta)
		if kind in _CASH_RECEIPTS:
			flow["cash_collected"] += delta
		elif kind == "Transfer In":
			flow["transfer_inflows"] += delta
		elif kind == "Transfer Out":
			flow["transfer_outflows"] -= delta
		elif kind in ("Fund Advance Disbursement", "Fund Advance Reversal"):
			flow["fund_advance_outflows"] -= delta
		elif kind in ("Fund Settlement Return", "Fund Settlement Return Reversal"):
			flow["fund_settlement_returns"] += delta
	for row in sessions:
		row.update(
			{
				field: flows[row.name][field]
				for field in (
					"cash_collected",
					"cash_inflows",
					"cash_outflows",
					"cash_differences",
					"transfer_inflows",
					"transfer_outflows",
					"fund_advance_outflows",
					"fund_settlement_returns",
				)
			}
		)
		row.status = _(row.status)
		row.has_movements = bool(flows[row.name]["has_movements"])
		row.non_cash_amount = non_cash.get(row.name, ZERO)
		if not row.closed_at:
			row.expected_closing_cash = row.counted_closing_cash = row.closing_difference = None
	return sessions


def _session_non_cash(sessions, quantums):
	receipts = {
		row.name: row.cash_session
		for row in read_rows(
			"Payment Receipt",
			["name", "cash_session", "collection_point"],
			{"docstatus": 1, "cash_session": ["in", list(sessions)]},
		)
		if row.get("cash_session") in sessions
		and row.get("collection_point") == sessions[row.cash_session].collection_point
	}
	if not receipts:
		return {}
	accounts = visible_containers()["Treasury Account"]
	rows = frappe.get_all(
		"Payment Receipt Payment",
		fields=["parent", "amount", "destination_account"],
		filters={
			"parent": ["in", list(receipts)],
			"parenttype": "Payment Receipt",
			"parentfield": "payment_methods",
			"payment_method": ["in", _OTHER_TENDERS],
		},
	)
	totals = defaultdict(lambda: ZERO)
	for row in rows:
		session = receipts[row.parent]
		if not row.destination_account or row.destination_account in accounts:
			totals[session] += to_decimal(row.amount, quantums[session])
	return totals

# Copyright (c) 2026, Edwin Carrillo and Contributors
# For license information, please see license.txt

"""Server data for the native Treasury Desk workspace."""

import json
from collections import defaultdict
from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import cint, getdate

from qota.common.dates import local_today
from qota.common.money import to_decimal
from qota.treasury.doctype.treasury_settings.treasury_settings import is_treasury_enabled
from qota.treasury.fund_advance_policy import calculate_fund_advance_capacity
from qota.treasury.report.common import (
	ACCOUNT,
	ADVANCE,
	CYCLE,
	ITEM,
	LEDGER,
	POINT,
	SESSION,
	TRANSFER,
	ZERO,
	container_rows,
	cycle_quantum,
	get_report_cycle,
	read_cash_sessions,
	read_container_balances,
	read_pending_advances,
	read_rows,
	read_transfers,
	visible_containers,
)

_VERIFICATION = "Payment Verification"


def _labels():
	return {
		"total_available": _("Total Available"),
		"available_collection_points": _("Collection Points"),
		"available_main_cash": _("Treasury Cash Offices"),
		"available_bank_accounts": _("Bank Accounts"),
		"reserved_for_transfers": _("Reserved for Transfers"),
		"pending_advances": _("Advances Pending Settlement"),
		"reserved_cash": _("Cash in Custody"),
		"pending_shortages": _("Shortages"),
		"pending_surpluses": _("Surpluses"),
		"pending_transfers": _("Pending Transfers"),
		"open_sessions": _("Open Sessions"),
		"pending_verifications": _("Payment Verifications"),
		"overdue_advances": _("Overdue Fund Advances"),
		"impaired_reserves": _("Insufficiently Backed Reserves"),
		"pending_verification_amount": _("Pending Verification Amount"),
		"overdue_advance_count": _("Overdue Advances"),
	}


@frappe.whitelist(methods=["GET"])
def get_treasury_monitor():
	frappe.has_permission(CYCLE, "read", throw=True)
	enabled = is_treasury_enabled()
	cycle = get_report_cycle() if enabled else None
	if not cycle:
		return {
			"enablement_cycle": None,
			"enabled": enabled,
			"title": _("Treasury Monitor"),
			"message": _("No active Treasury Enablement Cycle."),
			"metrics": {},
		}

	containers = visible_containers()
	quantum = cycle_quantum(cycle)
	metrics = {}
	capacity = []
	balances = []
	pending_filters = [
		["status", "in", ["Open", "Partially Resolved"]], ["pending_amount", ">", 0],
	]
	if frappe.has_permission(LEDGER, "read"):
		balances = read_container_balances(cycle.name, containers)
		for field, account_type in (
			("available_collection_points", POINT),
			("available_main_cash", "Main Cash"),
			("available_bank_accounts", "Bank"),
		):
			if containers[POINT if account_type == POINT else ACCOUNT]:
				metrics[field] = sum(
					(row.available_balance for row in balances if row.account_type == account_type), ZERO
				)
		metrics["total_available"] = sum(metrics.values(), ZERO)
		metrics["reserved_for_transfers"] = sum((row.transfer_reserved for row in balances), ZERO)
		metrics["reserved_cash"] = sum(
			(row.verification_reserved + row.custodial_reserved for row in balances), ZERO
		)
		metrics["impaired_reserves"] = sum((row.impaired_reserve for row in balances), ZERO)

	if frappe.has_permission(TRANSFER, "read"):
		metrics["pending_transfers"] = len(
			read_transfers(
				{"enablement_cycle": cycle.name, "docstatus": 1, "status": "Pending Receipt"},
				["name", "origin_type", "origin_name", "destination_type", "destination_name"],
				containers,
			)
		)
	if frappe.has_permission(ADVANCE, "read"):
		advances = read_pending_advances(
			{"enablement_cycle": cycle.name},
			["origin_type", "origin_name", "due_date", "pending_amount"],
			containers,
		)
		today = local_today()
		outstanding = defaultdict(lambda: ZERO)
		advance_counts = defaultdict(int)
		for row in advances:
			key = row.origin_type, row.origin_name
			outstanding[key] += to_decimal(row.pending_amount, quantum)
			advance_counts[key] += 1
		metrics["pending_advances"] = sum(outstanding.values(), ZERO)
		overdue = [row for row in advances if row.due_date and getdate(row.due_date) < today]
		metrics["overdue_advances"] = sum((to_decimal(row.pending_amount, quantum) for row in overdue), ZERO)
		metrics["overdue_advance_count"] = len(overdue)
		capacity = _cash_origin_capacity(containers, outstanding, advance_counts, quantum)

	pending_items = None
	if frappe.has_permission(ITEM, "read"):
		items = container_rows(
			read_rows(
				ITEM,
				["container_type", "container_name", "item_type", "pending_amount"],
				{"enablement_cycle": cycle.name},
				or_filters=pending_filters,
			),
			containers,
		)
		for field, item_type in (
			("pending_shortages", "Cash Shortage"),
			("pending_surpluses", "Cash Surplus"),
		):
			metrics[field] = sum(
				(to_decimal(row.pending_amount, quantum) for row in items if row.item_type == item_type), ZERO
			)
		pending_items = len(items)

	if frappe.has_permission(SESSION, "read"):
		metrics["open_sessions"] = len(
			read_cash_sessions(
				[["enablement_cycle", "=", cycle.name], ["docstatus", "=", 1], ["status", "=", "Open"]],
				["name", "collection_point"],
				containers,
			)
		)
	if frappe.has_permission(_VERIFICATION, "read"):
		count, amount = _pending_verifications(cycle.name, containers, quantum)
		metrics.update(pending_verifications=count, pending_verification_amount=amount)

	return {
		"enablement_cycle": cycle.name,
		"enabled": enabled,
		"title": _("Treasury Monitor"),
		"currency": cycle.currency,
		"currency_precision": cycle.currency_precision,
		"labels": {key: label for key, label in _labels().items() if key in metrics},
		"open_sessions_action": _("View Open Cash Sessions") if "open_sessions" in metrics else None,
		"capacity": capacity,
		"reconciliation_clear": (
			pending_items == 0 and metrics.get("impaired_reserves") == ZERO
			and not frappe.get_all(ITEM, filters={"enablement_cycle": cycle.name}, or_filters=pending_filters, limit=1)
			and sum(row.entry_count for row in balances) == frappe.db.count(LEDGER, {"enablement_cycle": cycle.name})
		),
		"reconciliation_pending": bool(pending_items or metrics.get("impaired_reserves")),
		"metrics": {
			field: str(value.quantize(quantum)) if isinstance(value, Decimal) else value
			for field, value in metrics.items()
		},
	}


def _cash_origin_capacity(containers, outstanding, advance_counts, quantum):
	rows = []
	for kind, title_field in ((POINT, "point_name"), (ACCOUNT, "account_name")):
		names = [name for name, account_type in containers[kind].items() if account_type != "Bank"]
		if not names:
			continue
		policies = read_rows(
			kind, ["name", title_field, "enabled", "allow_fund_advances", "fund_advance_limit"],
			{"name": ["in", names]}, order_by=f"{title_field} asc, name asc",
		)
		# A partial record scope would suggest more capacity than is available.
		# Compare counts for readable origins without returning restricted balances.
		origin_counts = {
			row.origin_name: row.advance_count
			for row in frappe.get_all(
				ADVANCE, fields=["origin_name", {"COUNT": "name", "as": "advance_count"}],
				filters={
					"origin_type": kind, "origin_name": ["in", names],
					"docstatus": 1, "pending_amount": [">", 0],
				},
				group_by="origin_name",
			)
		}
		for origin in policies:
			pending = outstanding[kind, origin.name]
			if not cint(origin.allow_fund_advances) and not pending:
				continue
			limit, pending, remaining, utilization = calculate_fund_advance_capacity(
				origin.fund_advance_limit, pending, quantum,
			)
			complete = advance_counts[kind, origin.name] == origin_counts.get(origin.name, 0)
			rows.append({
				"doctype": kind, "name": origin.name, "label": origin[title_field],
				"enabled": bool(cint(origin.enabled) and cint(origin.allow_fund_advances)),
				"limit": str(limit),
				"outstanding": str(pending) if complete else None,
				"remaining": str(remaining) if complete else None,
				"utilization": str(utilization) if complete and utilization is not None else None,
				"over_limit": complete and pending > limit, "no_capacity": complete and not remaining,
			})
	return rows


def _pending_verifications(cycle, containers, quantum):
	verifications = read_rows(
		_VERIFICATION,
		[
			"name",
			"collection_point",
			"cash_session",
			"treasury_account",
			"non_cash_amount",
			"non_cash_breakdown_json",
		],
		{"status": "Pending", "cash_session": ["is", "set"]},
	)
	names = {row.cash_session for row in verifications if row.get("cash_session")}
	if not names:
		return 0, ZERO

	# Session headers identify the cycle of the authorized verification. The
	# query reads only its immutable context and returns no session data.
	sessions = {
		row.name: row.collection_point
		for row in frappe.get_all(
			SESSION,
			fields=["name", "collection_point"],
			filters={"name": ["in", list(names)], "enablement_cycle": cycle},
		)
	}
	count, amount = 0, ZERO
	for row in verifications:
		point = sessions.get(row.cash_session)
		if not point or point != row.collection_point:
			continue
		point_visible = point in containers[POINT]
		visible_amount = _visible_verification_amount(row, containers[ACCOUNT], point_visible, quantum)
		if visible_amount > ZERO:
			amount += visible_amount
			count += 1
	return count, amount


def _visible_verification_amount(row, accounts, point_visible, quantum):
	try:
		lines = json.loads(row.non_cash_breakdown_json or "[]")
	except (TypeError, ValueError):
		return ZERO
	if not isinstance(lines, list):
		return ZERO
	if not lines:
		if row.treasury_account in accounts or (point_visible and not row.treasury_account):
			return to_decimal(row.non_cash_amount, quantum)
		return ZERO

	total = ZERO
	for line in lines:
		if not isinstance(line, dict):
			continue
		destination = line.get("destination_account")
		if destination in accounts or (point_visible and not destination):
			total += to_decimal(line.get("amount"), quantum)
	return total

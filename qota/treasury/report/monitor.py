# Copyright (c) 2026, Edwin Carrillo and Contributors
# For license information, please see license.txt

"""Server data for the native Treasury Desk workspace."""

import json
from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import getdate

from qota.common.dates import local_today
from qota.common.money import to_decimal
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
		"available_collection_points": _("Available in Collection Points"),
		"available_main_cash": _("Available in Main Cash"),
		"available_bank_accounts": _("Available in Bank Accounts"),
		"reserved_for_transfers": _("Reserved for Transfers"),
		"pending_advances": _("Advances Pending Settlement"),
		"reserved_cash": _("Reserved Cash and Custodial Holds"),
		"pending_shortages": _("Pending Cash Shortages"),
		"pending_surpluses": _("Pending Cash Surpluses"),
		"pending_transfers": _("Pending Treasury Transfers"),
		"open_sessions": _("Open Cash Sessions"),
		"pending_verifications": _("Pending Payment Verifications"),
		"overdue_advances": _("Overdue Fund Advances"),
		"impaired_reserves": _("Impaired Reserves"),
		"pending_verification_amount": _("Pending Verification Amount"),
		"overdue_advance_count": _("Overdue Advances"),
	}


@frappe.whitelist(methods=["GET"])
def get_treasury_monitor():
	frappe.has_permission(CYCLE, "read", throw=True)
	cycle = get_report_cycle()
	if not cycle:
		return {
			"enablement_cycle": None,
			"title": _("Treasury Monitor"),
			"message": _("No active Treasury Enablement Cycle."),
			"metrics": {},
		}

	containers = visible_containers()
	quantum = cycle_quantum(cycle)
	metrics = {}
	if frappe.has_permission(LEDGER, "read"):
		balances = read_container_balances(cycle.name, containers)
		for field, account_type in (
			("available_collection_points", POINT),
			("available_main_cash", "Main Cash"),
			("available_bank_accounts", "Bank"),
		):
			metrics[field] = sum(
				(row.available_balance for row in balances if row.account_type == account_type), ZERO
			)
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
		metrics["pending_advances"] = sum((to_decimal(row.pending_amount, quantum) for row in advances), ZERO)
		overdue = [row for row in advances if row.due_date and getdate(row.due_date) < today]
		metrics["overdue_advances"] = sum((to_decimal(row.pending_amount, quantum) for row in overdue), ZERO)
		metrics["overdue_advance_count"] = len(overdue)

	if frappe.has_permission(ITEM, "read"):
		items = container_rows(
			read_rows(
				ITEM,
				["container_type", "container_name", "item_type", "pending_amount"],
				{"enablement_cycle": cycle.name, "pending_amount": [">", 0]},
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
		"title": _("Treasury Monitor"),
		"currency": cycle.currency,
		"currency_precision": cycle.currency_precision,
		"labels": {key: label for key, label in _labels().items() if key in metrics},
		"open_sessions_action": _("View Open Cash Sessions") if "open_sessions" in metrics else None,
		"metrics": {
			field: str(value.quantize(quantum)) if isinstance(value, Decimal) else value
			for field, value in metrics.items()
		},
	}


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

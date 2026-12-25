# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Advances and Surpluses detailed ledger across credits, applications, transfers, refunds, and renunciations."""

from __future__ import annotations

from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate

from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import (
	AVAILABLE_CREDIT,
	MONTHLY_ADVANCE,
	get_ledger_balance_type,
)
from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.common.money import to_decimal


def execute(filters=None):
	filters = filters or {}
	columns = get_columns()
	data = get_data(filters)
	summary = get_report_summary(data)
	return columns, data, None, None, summary


def get_columns():
	return [
		{"label": _("Date"), "fieldname": "posting_date", "fieldtype": "Date", "width": 105},
		{"label": _("Movement Type"), "fieldname": "movement_type", "fieldtype": "Data", "width": 150},
		{"label": _("Entry Kind"), "fieldname": "entry_kind", "fieldtype": "Data", "width": 95},
		{
			"label": _("Reference"),
			"fieldname": "reference_name",
			"fieldtype": "Dynamic Link",
			"options": "reference_doctype",
			"width": 140,
		},
		{"fieldname": "reference_doctype", "fieldtype": "Data", "hidden": 1},
		{
			"label": _("Contract"),
			"fieldname": "service_contract",
			"fieldtype": "Link",
			"options": "Service Contract",
			"width": 115,
		},
		{"label": _("Subscriber"), "fieldname": "subscriber_name", "fieldtype": "Data", "width": 175},
		{"label": _("Authorized Destination"), "fieldname": "authorized_destination", "fieldtype": "Data", "width": 155},
		{"label": _("Balance Type"), "fieldname": "balance_type", "fieldtype": "Data", "width": 160},
		{"label": _("Amount"), "fieldname": "amount", "fieldtype": "Currency", "width": 120},
		{"label": _("Available Balance"), "fieldname": "balance", "fieldtype": "Currency", "width": 130},
	]


def get_data(filters):
	"""Return Advance Ledger Entry movements plus unmigrated historical Payment Receipt Item balances."""
	quantum, _prec = get_currency_quantum()
	sc_filter = filters.get("service_contract")
	movement_filter = filters.get("movement_type")
	movement_filter = {
		"Receipt Adjustment Overpayment": "Receipt Overpayment Adjustment",
		"Auto Application": "Automatic Application",
	}.get(movement_filter, movement_filter)
	balance_filter = filters.get("balance_type")
	only_available = bool(cint(filters.get("only_available")))

	rows: list[dict] = []
	contract_ids: set[str] = set()

	# 1. Advance Ledger Entry movements
	if frappe.db.exists("DocType", "Advance Ledger Entry"):
		ale_filters = {}
		if sc_filter:
			ale_filters["service_contract"] = sc_filter
		if movement_filter:
			ale_filters["movement_type"] = movement_filter
		if only_available:
			ale_filters["entry_kind"] = "Credit"
			ale_filters["remaining_amount"] = [">", 0]
			ale_filters["is_reversed"] = 0

		ales = frappe.get_all(
			"Advance Ledger Entry",
			filters=ale_filters,
			fields=[
				"name",
				"posting_datetime",
				"service_contract",
				"entry_kind",
				"movement_type",
				"balance_type",
				"reference_doctype",
				"reference_name",
				"authorized_destination",
				"amount",
				"remaining_amount",
			],
			order_by="posting_datetime asc, name asc",
		)
		for a in ales:
			balance_type = get_ledger_balance_type(a)
			raw_balance_type = balance_type or "Unclassified Historical Balance"
			if balance_filter and balance_filter != raw_balance_type:
				continue
			contract_ids.add(a.service_contract)
			rows.append(
				{
					"posting_date": getdate(a.posting_datetime),
					"movement_type": _(a.movement_type),
					"entry_kind": _(a.entry_kind),
					"raw_kind": a.entry_kind,
					"raw_balance_type": raw_balance_type,
					"balance_type": _(raw_balance_type),
					"reference_doctype": a.reference_doctype or "Advance Ledger Entry",
					"reference_name": a.reference_name or a.name,
					"service_contract": a.service_contract,
					"authorized_destination": _(a.authorized_destination or "Monthly Fee Only"),
					"amount": float(to_decimal(a.amount, quantum)),
					"balance": float(to_decimal(a.remaining_amount, quantum)) if a.entry_kind == "Credit" else 0.0,
				}
			)

	# 2. Pre-migration historical Payment Receipt Items with remaining balance > 0
	if (not movement_filter or movement_filter == "Receipt Deposit") and balance_filter not in (MONTHLY_ADVANCE, AVAILABLE_CREDIT):
		where_sc = " AND pr.service_contract = %s" if sc_filter else ""
		params = (sc_filter,) if sc_filter else ()
		legacy = frappe.db.sql(
			f"""
			SELECT pr.name AS receipt, pr.payment_date, pr.service_contract,
			       pri.payment_concept, pri.billing_period, pri.amount, pri.balance
			FROM `tabPayment Receipt Item` pri
			INNER JOIN `tabPayment Receipt` pr ON pr.name = pri.parent
			WHERE pr.docstatus = 1
			  AND pri.balance > 0
			  {where_sc}
			ORDER BY pr.payment_date ASC, pr.name ASC
			""",
			params,
			as_dict=True,
		)
		for item in legacy:
			contract_ids.add(item.service_contract)
			rows.append(
				{
					"posting_date": getdate(item.payment_date),
					"movement_type": _("Receipt Deposit"),
					"entry_kind": _("Credit"),
					"raw_kind": "Credit",
					"raw_balance_type": "Unclassified Historical Balance",
					"balance_type": _("Unclassified Historical Balance"),
					"reference_doctype": "Payment Receipt",
					"reference_name": item.receipt,
					"service_contract": item.service_contract,
					"authorized_destination": _("Monthly Fee Only"),
					"amount": float(to_decimal(item.amount, quantum)),
					"balance": float(to_decimal(item.balance, quantum)),
				}
			)

	if not rows:
		return []

	contract_map = {
		c.name: c.full_name
		for c in frappe.get_all(
			"Service Contract",
			filters={"name": ["in", list(contract_ids)]},
			fields=["name", "full_name"],
		)
	}
	for r in rows:
		r["subscriber_name"] = contract_map.get(r["service_contract"], "")

	rows.sort(key=lambda r: (r["posting_date"], r["service_contract"], r["reference_name"]))
	return rows


def get_report_summary(data):
	if not data:
		return []
	return [
		{
			"value": sum(flt(r["balance"]) for r in data if r["raw_balance_type"] == balance_type),
			"label": label, "datatype": "Currency", "indicator": indicator,
		}
		for balance_type, label, indicator in (
			(MONTHLY_ADVANCE, _("Available Monthly Advance"), "Green"),
			(AVAILABLE_CREDIT, _("Available Credit"), "Blue"),
			("Unclassified Historical Balance", _("Unclassified Historical Balance"), "Orange"),
		)
	]

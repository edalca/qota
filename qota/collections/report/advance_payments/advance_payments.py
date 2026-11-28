# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Advance Payments summary per contract from Advance Ledger Entry and unmigrated historical receipt balances."""

from __future__ import annotations

from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import flt

from qota.common.money import get_currency_quantum, to_decimal


def execute(filters=None):
	filters = filters or {}
	columns = get_columns()
	data = get_data(filters)
	chart = get_chart(data)
	summary = get_report_summary(data)
	return columns, data, None, chart, summary


def get_columns():
	return [
		{"label": _("Subscriber"), "fieldname": "subscriber", "fieldtype": "Data", "width": 185},
		{
			"label": _("Service Contract"),
			"fieldname": "contract",
			"fieldtype": "Link",
			"options": "Service Contract",
			"width": 125,
		},
		{"label": _("Block"), "fieldname": "block", "fieldtype": "Data", "width": 85},
		{"label": _("House Number"), "fieldname": "house_number", "fieldtype": "Data", "width": 95},
		{"label": _("Total Deposited"), "fieldname": "advance_amount", "fieldtype": "Currency", "width": 130},
		{"label": _("Consumed / Transferred"), "fieldname": "consumed_amount", "fieldtype": "Currency", "width": 150},
		{"label": _("Available Balance"), "fieldname": "available_balance", "fieldtype": "Currency", "width": 140},
		{"label": _("Active Lots"), "fieldname": "active_lots", "fieldtype": "Int", "width": 95},
	]


def get_data(filters):
	"""Return real advance balances per contract without inflating from legacy header unallocated_amount."""
	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)

	sc_filter = filters.get("service_contract")
	grouped: dict[str, dict] = {}

	def _ensure(cid: str):
		if cid not in grouped:
			grouped[cid] = {
				"contract": cid,
				"deposited": zero,
				"consumed": zero,
				"available": zero,
				"active_lots": 0,
			}
		return grouped[cid]

	# 1. Authoritative source: Advance Ledger Entry
	if frappe.db.exists("DocType", "Advance Ledger Entry"):
		ale_filters = {}
		if sc_filter:
			ale_filters["service_contract"] = sc_filter
		ale_rows = frappe.get_all(
			"Advance Ledger Entry",
			filters=ale_filters,
			fields=["service_contract", "entry_kind", "amount", "remaining_amount"],
		)
		for row in ale_rows:
			rec = _ensure(row.service_contract)
			amt = to_decimal(row.amount, quantum)
			if row.entry_kind == "Credit":
				rem = to_decimal(row.remaining_amount, quantum)
				rec["deposited"] = (rec["deposited"] + amt).quantize(quantum)
				rec["available"] = (rec["available"] + rem).quantize(quantum)
				if rem >= quantum:
					rec["active_lots"] += 1
			else:
				rec["consumed"] = (rec["consumed"] + amt).quantize(quantum)

	# 2. Historical pre-migration Payment Receipt Items with balance > 0 on submitted receipts
	where_sc = " AND pr.service_contract = %s" if sc_filter else ""
	params = (sc_filter,) if sc_filter else ()
	legacy_items = frappe.db.sql(
		f"""
		SELECT pr.service_contract, pri.amount, pri.balance
		FROM `tabPayment Receipt Item` pri
		INNER JOIN `tabPayment Receipt` pr ON pr.name = pri.parent
		WHERE pr.docstatus = 1
		  AND pri.balance > 0
		  {where_sc}
		""",
		params,
		as_dict=True,
	)
	for item in legacy_items:
		rec = _ensure(item.service_contract)
		amt = to_decimal(item.amount, quantum)
		bal = to_decimal(item.balance, quantum)
		rec["deposited"] = (rec["deposited"] + amt).quantize(quantum)
		rec["consumed"] = (rec["consumed"] + max(zero, amt - bal)).quantize(quantum)
		rec["available"] = (rec["available"] + bal).quantize(quantum)
		rec["active_lots"] += 1

	if not grouped:
		return []

	contracts = frappe.get_all(
		"Service Contract",
		filters={"name": ["in", list(grouped.keys())]},
		fields=["name", "full_name", "premises"],
	)
	contract_map = {c.name: c for c in contracts}

	premises_names = list({c.premises for c in contracts if c.premises})
	premises_map = {}
	if premises_names:
		for p in frappe.get_all(
			"Premises",
			filters={"name": ["in", premises_names]},
			fields=["name", "block", "house_number"],
		):
			premises_map[p.name] = p

	rows = []
	for cid, rec in grouped.items():
		if rec["available"] < quantum and not filters.get("include_exhausted"):
			continue
		contract = contract_map.get(cid, frappe._dict())
		p = premises_map.get(contract.get("premises"), frappe._dict())
		if filters.get("block") and str(p.get("block") or "") != str(filters.get("block")):
			continue
		if filters.get("house_number") and str(p.get("house_number") or "") != str(filters.get("house_number")):
			continue
		rows.append(
			{
				"subscriber": contract.get("full_name") or "",
				"contract": cid,
				"block": p.get("block") or "",
				"house_number": p.get("house_number") or "",
				"advance_amount": float(rec["deposited"]),
				"consumed_amount": float(rec["consumed"]),
				"available_balance": float(rec["available"]),
				"active_lots": rec["active_lots"],
			}
		)

	rows.sort(key=lambda r: (str(r.get("block") or ""), str(r.get("house_number") or ""), r["contract"]))
	return rows


def get_chart(data):
	if not data:
		return None

	block_summary: dict[str, float] = {}
	for row in data:
		block = str(row.get("block") or _("Unknown"))
		block_summary[block] = block_summary.get(block, 0.0) + flt(row.get("available_balance"))

	labels = sorted(block_summary.keys())
	values = [block_summary[k] for k in labels]
	return {
		"data": {
			"labels": labels,
			"datasets": [{"name": _("Available Balance"), "values": values}],
		},
		"type": "bar",
		"colors": ["#48C9B0"],
		"barOptions": {"spaceRatio": 0.5},
	}


def get_report_summary(data):
	if not data:
		return []
	return [
		{
			"value": len(data),
			"label": _("Contracts with Advances"),
			"datatype": "Int",
			"indicator": "Blue",
		},
		{
			"value": sum(flt(r["available_balance"]) for r in data),
			"label": _("Total Available Advance Balance"),
			"datatype": "Currency",
			"indicator": "Green",
		},
	]

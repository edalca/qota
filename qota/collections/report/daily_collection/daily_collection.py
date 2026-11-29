# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Daily collections with separate cash, available-credit and advance totals."""

from __future__ import annotations

from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import add_days, flt, format_datetime

from qota.common.money import get_currency_quantum, to_decimal


def execute(filters=None):
	filters = filters or {}
	columns = get_columns()
	data = get_data(filters)
	chart = get_chart_data(data)
	report_summary = get_report_summary(data)
	return columns, data, None, chart, report_summary


def get_columns():
	return [
		{"label": _("Date"), "fieldname": "payment_date", "fieldtype": "Data", "width": 150},
		{
			"label": _("Receipt"),
			"fieldname": "name",
			"fieldtype": "Link",
			"options": "Payment Receipt",
			"width": 130,
		},
		{
			"label": _("Contract"),
			"fieldname": "service_contract",
			"fieldtype": "Link",
			"options": "Service Contract",
			"width": 115,
		},
		{"label": _("Subscriber"), "fieldname": "full_name", "fieldtype": "Data", "width": 175},
		{"label": _("Mode of Payment"), "fieldname": "mode_of_payment", "fieldtype": "Data", "width": 125},
		{"label": _("Reference No."), "fieldname": "reference_no", "fieldtype": "Data", "width": 115},
		{"label": _("Net Cash Received"), "fieldname": "net_cash_received", "fieldtype": "Currency", "width": 135},
		{"label": _("Prior Advances Applied"), "fieldname": "advance_applied_total", "fieldtype": "Currency", "width": 145},
		{"label": _("Available Credit Applied"), "fieldname": "available_credit_applied", "fieldtype": "Currency", "width": 145},
		{"label": _("New Advances / Surplus"), "fieldname": "new_advances_received", "fieldtype": "Currency", "width": 150},
		{"label": _("Refinancing Operations"), "fieldname": "refinancing_operation_amount", "fieldtype": "Currency", "width": 145},
		{"label": _("Total Economic Settled"), "fieldname": "total_settled", "fieldtype": "Currency", "width": 145},
	]


def get_data(filters):
	"""Return submitted Payment Receipts separating real cash inflows from non-cash prior advance applications."""
	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)

	query_filters = [["docstatus", "=", 1]]
	if filters.get("from_date"):
		query_filters.append(["payment_date", ">=", filters.get("from_date")])
	if filters.get("to_date"):
		query_filters.append(["payment_date", "<", add_days(filters.get("to_date"), 1)])
	mode_filter = filters.get("mode_of_payment")
	if mode_filter == "Available Credit":
		query_filters += [["available_credit_applied", ">", 0], ["net_cash_retained", "=", 0]]
	elif mode_filter:
		query_filters.append(["mode_of_payment", "=", filters.get("mode_of_payment")])

	rows = frappe.get_all(
		"Payment Receipt",
		filters=query_filters,
		fields=[
			"payment_date",
			"name",
			"service_contract",
			"full_name",
			"mode_of_payment",
			"reference_no",
			"total_to_pay",
			"total_settled",
			"settlement_snapshot",
			"net_cash_retained",
			"advance_applied_total",
			"available_credit_applied",
			"advance_deposit_amount",
			"surplus_retained_amount",
			"refinancing_operation_amount",
		],
		order_by="payment_date asc, name asc",
	)
	mode_labels = {
		"Cash": _("Cash"),
		"Bank Transfer": _("Bank Transfer"),
		"Check": _("Check"),
		"Credit Card": _("Credit Card"),
	}

	result = []
	for row in rows:
		total_dec = to_decimal(row.total_to_pay, quantum)
		adv_applied = to_decimal(row.advance_applied_total, quantum)
		credit_applied = to_decimal(row.available_credit_applied, quantum)
		new_adv = (
			to_decimal(row.advance_deposit_amount, quantum)
			+ to_decimal(row.surplus_retained_amount, quantum)
		).quantize(quantum)
		ref_amt = to_decimal(row.refinancing_operation_amount, quantum)

		# Backward-compatible net cash for historical receipts where net_cash_retained was not populated
		net_cash_stored = to_decimal(row.net_cash_retained, quantum)
		if not row.settlement_snapshot and not any((net_cash_stored, adv_applied, credit_applied)) and total_dec > zero:
			net_cash = total_dec
		else:
			net_cash = net_cash_stored

		credit_only = credit_applied and not net_cash
		if credit_only and mode_filter and mode_filter != "Available Credit":
			continue
		result.append(
			{
				"payment_date": format_datetime(row.payment_date) if row.payment_date else "",
				"name": row.name,
				"service_contract": row.service_contract,
				"full_name": row.full_name,
				"mode_of_payment": _("Available Credit") if credit_only else mode_labels.get(row.mode_of_payment, row.mode_of_payment),
				"reference_no": row.reference_no,
				"net_cash_received": float(net_cash),
				"advance_applied_total": float(adv_applied),
				"available_credit_applied": float(credit_applied),
				"new_advances_received": float(new_adv),
				"refinancing_operation_amount": float(ref_amt),
				"total_to_pay": float(total_dec),
				"total_settled": float(to_decimal(row.total_settled, quantum) if row.settlement_snapshot else total_dec),
			}
		)

	return result


def get_chart_data(data):
	"""Return a percentage chart showing net cash received distribution by payment mode."""
	if not data:
		return None

	mode_totals: dict[str, float] = {}
	for d in data:
		amount = flt(d.get("net_cash_received"))
		if not amount:
			continue
		mode = d.get("mode_of_payment") or _("Other")
		mode_totals[mode] = mode_totals.get(mode, 0.0) + amount

	if not mode_totals:
		return None

	return {
		"data": {"labels": list(mode_totals.keys()), "datasets": [{"values": list(mode_totals.values())}]},
		"type": "percentage",
	}


def get_report_summary(data):
	if not data:
		return None

	return [
		{
			"value": sum(flt(d.get("net_cash_received")) for d in data),
			"indicator": "Green",
			"label": _("Net Cash Received"),
			"datatype": "Currency",
		},
		{
			"value": sum(flt(d.get("advance_applied_total")) for d in data),
			"indicator": "Blue",
			"label": _("Prior Advances Applied"),
			"datatype": "Currency",
		},
		{
			"value": sum(flt(d.get("available_credit_applied")) for d in data),
			"indicator": "Blue",
			"label": _("Available Credit Applied"),
			"datatype": "Currency",
		},
		{
			"value": sum(flt(d.get("new_advances_received")) for d in data),
			"indicator": "Purple",
			"label": _("New Advances / Retained Surplus"),
			"datatype": "Currency",
		},
		{
			"value": sum(flt(d.get("refinancing_operation_amount")) for d in data),
			"indicator": "Orange",
			"label": _("Refinancing Collections"),
			"datatype": "Currency",
		},
	]

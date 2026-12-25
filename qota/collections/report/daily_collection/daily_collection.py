# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Daily collection and credit applications by funding source for authorized records."""

from __future__ import annotations

from decimal import Decimal

import frappe
from frappe import _
from frappe.desk.query_report import get_filtered_data
from frappe.utils import add_days, flt, format_datetime

from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.collections.doctype.payment_receipt.payment_receipt import get_tender_breakdown
from qota.common.money import to_decimal


def execute(filters=None):
	filters = filters or {}
	columns = get_columns()
	data = get_filtered_data("Payment Receipt", columns, get_data(filters), frappe.session.user)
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
		{"label": _("Operation Type"), "fieldname": "receipt_operation_type", "fieldtype": "Data", "width": 130},
		{"label": _("Mode of Payment"), "fieldname": "mode_of_payment", "fieldtype": "Data", "width": 145},
		{"label": _("Reference No."), "fieldname": "reference_no", "fieldtype": "Data", "width": 125},
		{"label": _("Net Cash Received"), "fieldname": "net_cash_received", "fieldtype": "Currency", "width": 135},
		{"label": _("Bank Deposit Applied"), "fieldname": "bank_deposit_received", "fieldtype": "Currency", "width": 140},
		{"label": _("Card (POS)"), "fieldname": "card_received", "fieldtype": "Currency", "width": 125},
		{"label": _("External Collection"), "fieldname": "external_collection", "fieldtype": "Currency", "width": 140},
		{"label": _("Change Returned"), "fieldname": "change_returned", "fieldtype": "Currency", "width": 115},
		{"label": _("Prior Advances Applied"), "fieldname": "advance_applied_total", "fieldtype": "Currency", "width": 145},
		{"label": _("Available Credit Applied"), "fieldname": "available_credit_applied", "fieldtype": "Currency", "width": 145},
		{"label": _("New Advances / Surplus"), "fieldname": "new_advances_received", "fieldtype": "Currency", "width": 150},
		{"label": _("Refinancing Operations"), "fieldname": "refinancing_operation_amount", "fieldtype": "Currency", "width": 145},
		{"label": _("Total Economic Settled"), "fieldname": "total_settled", "fieldtype": "Currency", "width": 145},
	]


def get_data(filters):
	"""Build all report representations from the native permission-filtered receipt query."""
	quantum, _prec = get_currency_quantum()

	query_filters = [["docstatus", "=", 1], ["status", "=", "Paid"]]
	if filters.get("from_date"):
		query_filters.append(["payment_date", ">=", filters.get("from_date")])
	if filters.get("to_date"):
		query_filters.append(["payment_date", "<", add_days(filters.get("to_date"), 1)])
	mode_filter = filters.get("mode_of_payment")
	if mode_filter == "Credit Application":
		query_filters.append(["receipt_operation_type", "=", "Credit Application"])
	elif mode_filter == "Available Credit":
		query_filters.append(["available_credit_applied", ">", 0])
	elif mode_filter:
		query_filters.append(["mode_of_payment", "=", mode_filter])

	rows = frappe.get_list(
		"Payment Receipt",
		filters=query_filters,
		fields=[
			"payment_date",
			"name",
			"service_contract",
			"full_name",
			"receipt_operation_type",
			"mode_of_payment",
			"legacy_mode_of_payment",
			"is_historical_migrated",
			"bank_deposit",
			"pos_reference",
			"reference_no",
			"total_to_pay",
			"total_settled",
			"settlement_snapshot",
			"net_cash_retained",
			"cash_portion_total",
			"non_cash_portion_total",
			"bank_deposit_amount",
			"card_amount",
			"change_returned_amount",
			"advance_applied_total",
			"available_credit_applied",
			"advance_deposit_amount",
			"surplus_retained_amount",
			"refinancing_operation_amount",
		],
		order_by="payment_date asc, name asc",
		limit_page_length=0,
	)
	mode_labels = {
		"Cash": _("Cash"),
		"Bank Deposit": _("Bank Deposit"),
		"Card": _("Card"),
		"Cash and Bank Deposit": _("Cash and Bank Deposit"),
		"Cash and Card": _("Cash and Card"),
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

		parts = get_tender_breakdown(row, quantum)
		is_credit_app = parts["operation_type"] == "Credit Application"
		if mode_filter == "Available Credit" and not is_credit_app:
			continue

		net_cash = parts["cash"]
		bd_amt = (parts["bank_deposit"] + parts["legacy_non_cash"]).quantize(quantum)
		card_amt = parts["card"]
		external_total = parts["external_total"]
		ref_display = row.bank_deposit or row.pos_reference or row.reference_no or ""

		result.append(
			{
				"payment_date": format_datetime(row.payment_date) if row.payment_date else "",
				"name": row.name,
				"service_contract": row.service_contract,
				"full_name": row.full_name,
				"receipt_operation_type": _("Credit Application") if is_credit_app else _("Collection"),
				"mode_of_payment": (
					_("Credit Application")
					if is_credit_app
					else mode_labels.get(row.mode_of_payment or row.legacy_mode_of_payment, row.mode_of_payment or "")
				),
				"reference_no": ref_display,
				"net_cash_received": float(net_cash),
				"bank_deposit_received": float(bd_amt),
				"card_received": float(card_amt),
				"non_cash_received": float(parts["non_cash"]),
				"external_collection": float(external_total),
				"change_returned": flt(row.change_returned_amount),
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
	"""Show the composition of funding represented in the report rows."""
	totals = {
		label: float(sum(Decimal(str(row[field])) for row in data))
		for field, label in (
			("net_cash_received", _("Net Cash Received")),
			("bank_deposit_received", _("Bank Deposit Applied")),
			("card_received", _("Card (POS)")),
			("advance_applied_total", _("Prior Advances Applied")),
			("available_credit_applied", _("Available Credit Applied")),
		)
	}
	totals = {label: value for label, value in totals.items() if value}
	if not totals:
		return None
	return {
		"data": {"labels": list(totals), "datasets": [{"values": list(totals.values())}]},
		"type": "percentage",
	}


def get_report_summary(data):
	if not data:
		return None
	return [
		{
			"value": float(sum(Decimal(str(row[field])) for row in data)),
			"indicator": color,
			"label": label,
			"datatype": "Currency",
		}
		for field, label, color in (
			("external_collection", _("External Collection"), "Green"),
			("net_cash_received", _("Net Cash Received"), "Green"),
			("bank_deposit_received", _("Bank Deposit Applied"), "Blue"),
			("card_received", _("Card (POS)"), "Blue"),
			("available_credit_applied", _("Available Credit Applied"), "Purple"),
			("change_returned", _("Change Returned"), "Orange"),
			("advance_applied_total", _("Prior Advances Applied"), "Blue"),
			("new_advances_received", _("New Advances / Retained Surplus"), "Purple"),
			("refinancing_operation_amount", _("Refinancing Operations"), "Orange"),
			("total_settled", _("Total Economic Settled"), "Green"),
		)
	]

# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Reconciled Customer Statement across charges, cash, advances, refinancings, adjustments, and surcharges."""

from __future__ import annotations

from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime, getdate

from qota.billing.doctype.service_charge.service_charge import project_monthly_bill_late_surcharges
from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import get_contract_advance_balance
from qota.collections.doctype.debt_refinancing.debt_refinancing import (
	compute_proportional_accrued_interest,
)
from qota.common.dates import format_period_mm_yyyy, local_now, local_today
from qota.common.money import get_currency_quantum, to_decimal


def execute(filters=None):
	filters = filters or {}
	if not filters.get("service_contract"):
		return get_columns(), []

	columns = get_columns()
	data, summary = get_data_and_summary(filters)
	return columns, data, None, None, summary


def get_columns():
	return [
		{"label": _("Date"), "fieldname": "posting_date", "fieldtype": "Date", "width": 105},
		{"label": _("Document Type"), "fieldname": "document_type", "fieldtype": "Data", "width": 175},
		{
			"label": _("Reference"),
			"fieldname": "reference",
			"fieldtype": "Dynamic Link",
			"options": "reference_doctype",
			"width": 145,
		},
		{"fieldname": "reference_doctype", "fieldtype": "Data", "hidden": 1},
		{"label": _("Period"), "fieldname": "billing_period", "fieldtype": "Data", "width": 95},
		{"label": _("Description"), "fieldname": "description", "fieldtype": "Data", "width": 265},
		{"label": _("Debit (Charges)"), "fieldname": "debit", "fieldtype": "Currency", "width": 125},
		{"label": _("Credit (Settlements)"), "fieldname": "credit", "fieldtype": "Currency", "width": 135},
		{"label": _("Balance"), "fieldname": "balance", "fieldtype": "Currency", "width": 125},
	]


def get_data_and_summary(filters):
	"""Build a reconciled non-duplicating statement plus summary metrics for one Service Contract."""
	contract = filters.get("service_contract")
	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)
	as_of = getdate(filters.get("to_date") or local_today())

	# 1. Emitted charges from Debt Ledger Entry
	dles = frappe.get_all(
		"Debt Ledger Entry",
		filters={"service_contract": contract, "docstatus": ["!=", 2]},
		fields=[
			"name",
			"creation",
			"entry_type",
			"description",
			"billing_period",
			"due_date",
			"amount",
			"paid_amount",
			"advance_applied_amount",
			"refinanced_amount",
			"waived_amount",
			"adjustment_credit_amount",
			"outstanding_amount",
			"is_reserved",
			"reserved_by_refinancing",
			"reference_doctype",
			"reference_name",
		],
		order_by="creation asc, name asc",
	)

	rows: list[dict] = []
	emitted_outstanding = zero
	projected_surcharges = zero

	for entry in dles:
		amt = to_decimal(entry.amount, quantum)
		out = to_decimal(entry.outstanding_amount, quantum)
		emitted_outstanding = (emitted_outstanding + out).quantize(quantum)

		desc = entry.description or _(entry.entry_type)
		if cint(entry.is_reserved):
			desc = _("{0} [Reserved: {1}]").format(desc, entry.reserved_by_refinancing or "")

		rows.append(
			{
				"sort_dt": get_datetime(entry.creation),
				"posting_date": getdate(entry.creation),
				"reference_doctype": "Debt Ledger Entry",
				"document_type": _(entry.entry_type),
				"reference": entry.name,
				"description": desc,
				"billing_period": entry.billing_period,
				"debit": amt,
				"credit": zero,
			}
		)

		# Record non-receipt ledger settlements (waivers / adjustment credits) without duplicating receipts
		waived = to_decimal(entry.waived_amount, quantum)
		adj_credit = to_decimal(entry.adjustment_credit_amount, quantum)
		if waived >= quantum:
			rows.append(
				{
					"sort_dt": get_datetime(entry.creation),
					"posting_date": getdate(entry.creation),
					"reference_doctype": "Debt Ledger Entry",
					"document_type": _("Waiver"),
					"reference": entry.name,
					"description": _("Waiver on {0}").format(entry.name),
					"billing_period": entry.billing_period,
					"debit": zero,
					"credit": waived,
				}
			)
		if adj_credit >= quantum:
			rows.append(
				{
					"sort_dt": get_datetime(entry.creation),
					"posting_date": getdate(entry.creation),
					"reference_doctype": "Debt Ledger Entry",
					"document_type": _("Adjustment Credit"),
					"reference": entry.name,
					"description": _("Adjustment credit on {0}").format(entry.name),
					"billing_period": entry.billing_period,
					"debit": zero,
					"credit": adj_credit,
				}
			)

		# Project late payment surcharges for overdue Monthly Fee obligations (informational, not added to emitted ledger)
		if entry.entry_type == "Monthly Fee" and out >= quantum:
			for proj in project_monthly_bill_late_surcharges(entry.name, as_of):
				projected_surcharges = (
					projected_surcharges + to_decimal(proj["amount"], quantum)
				).quantize(quantum)

	# 2. Submitted Payment Receipts (cash applied + advance applied + refinancing down payments/operations)
	receipts = frappe.get_all(
		"Payment Receipt",
		filters={"service_contract": contract, "docstatus": 1},
		fields=[
			"name",
			"creation",
			"payment_date",
			"refinancing_operation_type",
			"debt_refinancing",
			"refinancing_operation_amount",
		],
		order_by="payment_date asc, creation asc",
	)
	receipt_map = {r.name: r for r in receipts}
	if receipt_map:
		items = frappe.get_all(
			"Payment Receipt Item",
			filters={"parent": ["in", list(receipt_map)]},
			fields=[
				"parent",
				"debt_ledger_entry",
				"description",
				"billing_period",
				"amount",
				"cash_portion",
				"advance_portion",
				"balance",
			],
		)
		for item in items:
			pr = receipt_map[item.parent]
			# Only count settled obligation portions (avoid double-counting unused advance deposits as debt credits)
			if not item.debt_ledger_entry:
				continue
			adv_part = to_decimal(item.advance_portion, quantum)
			settled = to_decimal(item.cash_portion, quantum) + adv_part
			if settled == zero:
				settled = to_decimal(item.amount, quantum) - to_decimal(item.balance, quantum)
			if settled < quantum:
				continue
			doc_label = (
				_("Payment Receipt (Mixed)")
				if adv_part >= quantum and settled > adv_part
				else (_("Advance Applied via Receipt") if adv_part >= quantum else _("Payment Receipt"))
			)
			rows.append(
				{
					"sort_dt": get_datetime(pr.payment_date or pr.creation),
					"posting_date": getdate(pr.payment_date or pr.creation),
					"reference_doctype": "Payment Receipt",
					"document_type": doc_label,
					"reference": pr.name,
					"description": item.description or _("Payment on {0}").format(item.debt_ledger_entry or pr.name),
					"billing_period": item.billing_period,
					"debit": zero,
					"credit": settled,
				}
			)

		# Refinancing operations settled via Payment Receipt (Capital Payment, Early Settlement, Early Installment)
		for pr in receipts:
			op_type = pr.refinancing_operation_type or "None"
			op_amt = to_decimal(pr.refinancing_operation_amount, quantum)
			if op_type == "Down Payment Formalization" and op_amt >= quantum:
				# Down payment settles part of the original DLEs (shown together with refinancing credit below)
				rows.append(
					{
						"sort_dt": get_datetime(pr.payment_date or pr.creation),
						"posting_date": getdate(pr.payment_date or pr.creation),
						"reference_doctype": "Payment Receipt",
						"document_type": _("Down Payment"),
						"reference": pr.name,
						"description": _("Refinancing down payment for {0}").format(pr.debt_refinancing or ""),
						"billing_period": format_period_mm_yyyy(getdate(pr.payment_date or pr.creation)),
						"debit": zero,
						"credit": op_amt,
					}
				)
			elif op_type in ("Capital Payment", "Early Full Settlement", "Early Installment Payment") and op_amt >= quantum:
				rows.append(
					{
						"sort_dt": get_datetime(pr.payment_date or pr.creation),
						"posting_date": getdate(pr.payment_date or pr.creation),
						"reference_doctype": "Payment Receipt",
						"document_type": _(op_type),
						"reference": pr.name,
						"description": _("{0} on {1}").format(_(op_type), pr.debt_refinancing or ""),
						"billing_period": format_period_mm_yyyy(getdate(pr.payment_date or pr.creation)),
						"debit": zero,
						"credit": op_amt,
					}
				)

	# 3. Standalone Advance Applications (Advance Operation + Auto-Applied Advance Ledger Entries)
	if frappe.db.exists("DocType", "Advance Ledger Entry"):
		adv_apps = frappe.get_all(
			"Advance Ledger Entry",
			filters={
				"service_contract": contract,
				"entry_kind": "Debit",
				"movement_type": ["in", ["Automatic Application", "Manual Application"]],
				"is_reversed": 0,
				"reference_doctype": ["!=", "Payment Receipt"],
			},
			fields=["name", "posting_datetime", "amount", "reference_doctype", "reference_name", "debt_ledger_entry", "reason"],
		)
		for a in adv_apps:
			amt = to_decimal(a.amount, quantum)
			if amt < quantum:
				continue
			dt_val = get_datetime(a.posting_datetime)
			rows.append(
				{
					"sort_dt": dt_val,
					"posting_date": getdate(dt_val),
					"reference_doctype": a.reference_doctype or "Advance Ledger Entry",
					"document_type": _("Advance Application"),
					"reference": a.reference_name or a.name,
					"description": a.reason or _("Advance applied to {0}").format(a.debt_ledger_entry or ""),
					"billing_period": format_period_mm_yyyy(getdate(dt_val)),
					"debit": zero,
					"credit": amt,
				}
			)

	# 4. Formalized Debt Refinancing credits (only formalized/active/completed/restructured, NEVER Pending Down Payment!)
	refs = frappe.get_all(
		"Debt Refinancing",
		filters={"service_contract": contract, "docstatus": 1},
		fields=[
			"name",
			"creation",
			"posting_date",
			"status",
			"current_total_debt",
			"down_payment",
			"down_payment_expires_at",
			"new_financed_debt",
			"unissued_principal",
			"unissued_non_capitalized_interest",
			"is_restructuring",
			"previous_refinancing",
		],
	)
	unissued_principal_total = zero
	accrued_interest_total = zero
	future_interest_total = zero
	pending_down_payment_total = zero
	now = local_now()

	for ref in refs:
		if ref.status == "Pending Down Payment":
			if ref.down_payment_expires_at and get_datetime(ref.down_payment_expires_at) >= now:
				pending_down_payment_total += to_decimal(ref.down_payment, quantum)
			continue
		if ref.status in ("Expired", "Cancelled"):
			continue
		# Credit only the financed portion (down payment is already credited by the Payment Receipt above)
		# For legacy records without down_payment_receipt, credit current_total_debt directly
		dp_receipt = frappe.db.get_value("Debt Refinancing", ref.name, "down_payment_receipt")
		credit_amt = (
			to_decimal(ref.new_financed_debt, quantum)
			if dp_receipt
			else to_decimal(ref.current_total_debt, quantum)
		)
		if credit_amt >= quantum:
			tx_dt = getdate(ref.posting_date or ref.creation)
			desc = (
				_("Debt restructured from {0}").format(ref.previous_refinancing)
				if cint(ref.is_restructuring) and ref.previous_refinancing
				else _("Previous debt refinanced into {0}").format(ref.name)
			)
			rows.append(
				{
					"sort_dt": get_datetime(ref.creation),
					"posting_date": tx_dt,
					"reference_doctype": "Debt Refinancing",
					"document_type": _("Debt Refinancing"),
					"reference": ref.name,
					"description": desc,
					"billing_period": format_period_mm_yyyy(tx_dt),
					"debit": zero,
					"credit": credit_amt,
				}
			)

		if ref.status == "Active":
			ref_doc = frappe.get_doc("Debt Refinancing", ref.name)
			unissued_principal_total = (
				unissued_principal_total + to_decimal(ref_doc.unissued_principal, quantum)
			).quantize(quantum)
			accrued_now = compute_proportional_accrued_interest(ref_doc, as_of, quantum)
			accrued_interest_total = (
				accrued_interest_total
				+ accrued_now
				+ to_decimal(ref_doc.unissued_non_capitalized_interest, quantum)
			).quantize(quantum)
			sched_future_int = sum(
				(
					to_decimal(r.interest_amount, quantum)
					for r in (ref_doc.amortization_schedule or [])
					if r.status == "Pending Generation"
				),
				zero,
			).quantize(quantum)
			future_interest_total = (future_interest_total + max(zero, sched_future_int - accrued_now)).quantize(quantum)

	rows.sort(key=lambda r: (r["sort_dt"], 0 if r["debit"] > zero else 1, r["reference"] or ""))

	running = zero
	for r in rows:
		running = (running + r["debit"] - r["credit"]).quantize(quantum)
		r["debit"] = float(r["debit"])
		r["credit"] = float(r["credit"])
		r["balance"] = float(running)
		r.pop("sort_dt", None)

	visible = _apply_date_filter(rows, filters)

	# Available contract advance balance (Advance Ledger Entry + unmigrated Payment Receipt Item.balance)
	avail_adv = get_contract_advance_balance(contract, lock=False)
	legacy_adv = frappe.db.sql(
		"""
		SELECT COALESCE(SUM(pri.balance), 0)
		FROM `tabPayment Receipt Item` pri
		INNER JOIN `tabPayment Receipt` pr ON pr.name = pri.parent
		WHERE pr.service_contract = %s AND pr.docstatus = 1 AND pri.balance > 0
		""",
		(contract,),
	)[0][0]
	total_adv = (avail_adv + to_decimal(legacy_adv, quantum)).quantize(quantum)

	summary = [
		{
			"value": float(emitted_outstanding),
			"label": _("Emitted Debt Balance"),
			"datatype": "Currency",
			"indicator": "Red" if emitted_outstanding > zero else "Green",
		},
		{
			"value": float(pending_down_payment_total),
			"label": _("Pending Down Payment"),
			"datatype": "Currency",
			"indicator": "Orange",
		},
		{
			"value": float(unissued_principal_total),
			"label": _("Unissued Refinancing Principal"),
			"datatype": "Currency",
			"indicator": "Orange" if unissued_principal_total > zero else "Green",
		},
		{
			"value": float(accrued_interest_total),
			"label": _("Accrued Refinancing Interest"),
			"datatype": "Currency",
			"indicator": "Orange",
		},
		{
			"value": float(future_interest_total),
			"label": _("Projected Future Interest"),
			"datatype": "Currency",
			"indicator": "Gray",
		},
		{
			"value": float(projected_surcharges),
			"label": _("Projected Late Surcharges"),
			"datatype": "Currency",
			"indicator": "Orange",
		},
		{
			"value": float(total_adv),
			"label": _("Available Advance Balance"),
			"datatype": "Currency",
			"indicator": "Blue",
		},
	]
	return visible, summary


def _apply_date_filter(rows, filters):
	from_date = filters.get("from_date")
	to_date = filters.get("to_date")
	if not from_date and not to_date:
		return rows

	visible = []
	opening = 0.0
	for row in rows:
		row_date = getdate(row["posting_date"])
		if from_date and row_date < getdate(from_date):
			opening = row["balance"]
			continue
		if to_date and row_date > getdate(to_date):
			continue
		visible.append(row)

	if from_date:
		visible.insert(
			0,
			{
				"posting_date": getdate(from_date),
				"reference_doctype": "Debt Ledger Entry",
				"document_type": _("Opening Balance"),
				"reference": "",
				"description": _("Opening Balance"),
				"billing_period": None,
				"debit": 0.0,
				"credit": 0.0,
				"balance": opening,
			},
		)
	return visible

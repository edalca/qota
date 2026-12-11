# Copyright (c) 2026, Edwin Carrillo and Contributors
# For license information, please see license.txt

"""Read-only Collections Home. Sources follow Daily Collection and Aging Report."""

from decimal import Decimal

import frappe
from frappe.query_builder import Case
from frappe.query_builder.functions import Coalesce, Count, Sum
from frappe.utils import add_days

from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import (
	AVAILABLE_CREDIT,
	MONTHLY_ADVANCE,
	get_ledger_balance_type,
)
from qota.collections.doctype.payment_receipt.payment_receipt import get_receipt_tender_breakdown
from qota.collections.doctype.payment_receipt.payment_receipt_list import _TENDER_BREAKDOWN_FIELDS
from qota.common.dates import local_today
from qota.common.home import available_reports, can_read_fields, read_rows
from qota.common.money import get_currency_quantum, get_institutional_currency, to_decimal


@frappe.whitelist(methods=["GET"])
@frappe.read_only()
def get_home():
	today = local_today()
	month_start = today.replace(day=1)
	currency = get_institutional_currency()
	quantum, precision = get_currency_quantum(currency)
	metrics = {}
	receipts = "Payment Receipt"
	if can_read_fields(receipts, ("status", "docstatus", "payment_date", *_TENDER_BREAKDOWN_FIELDS)):
		metrics.update(today=Decimal(0), month=Decimal(0))
		rows = frappe.get_list(
			receipts, filters={"docstatus": 1, "status": "Paid",
				"payment_date": ["between", [f"{month_start} 00:00:00", f"{today} 23:59:59.999999"]]},
			fields=["payment_date", *_TENDER_BREAKDOWN_FIELDS], order_by=None,
		)
		for row in rows:
			cash, non_cash, _custody = get_receipt_tender_breakdown(row, quantum)
			amount = cash + non_cash
			metrics["month"] += amount
			if row.payment_date.date() == today:
				metrics["today"] += amount

	if can_read_fields(receipts, ("status", "docstatus")):
		fields = ["name"]
		has_amount = can_read_fields(receipts, ("non_cash_portion_total",))
		if has_amount:
			fields.append("non_cash_portion_total")
		scope = frappe.get_list(receipts, fields=fields, order_by=None, run=False,
			filters={"docstatus": 1, "status": "Pending Verification"}).as_("pending")
		query = frappe.qb.from_(scope).select(Count(scope.name).as_("pending_receipts"))
		if has_amount:
			query = query.select(Coalesce(Sum(scope.non_cash_portion_total), 0).as_("pending_receipt_amount"))
		metrics.update(query.run(as_dict=True)[0])

	debt = "Debt Ledger Entry"
	if can_read_fields(debt, ("docstatus", "due_date", "outstanding_amount")):
		has_installments = can_read_fields(debt, ("entry_type",))
		fields = ["outstanding_amount", "due_date"] + (["entry_type"] if has_installments else [])
		scope = frappe.get_list(debt, fields=fields, filters={"docstatus": ["!=", 2], "outstanding_amount": [">", 0]},
			run=False, order_by=None).as_("issued")
		overdue = scope.due_date < today
		query = frappe.qb.from_(scope).select(
			Coalesce(Sum(scope.outstanding_amount), 0).as_("receivable"),
			Coalesce(Sum(Case().when(overdue, 0).else_(scope.outstanding_amount)), 0).as_("current_debt"),
			Coalesce(Sum(Case().when(overdue, scope.outstanding_amount)), 0).as_("overdue_debt"),
		)
		if has_installments:
			installment = overdue & (scope.entry_type == "Refinancing Installment")
			query = query.select(
				Count(Case().when(installment, 1)).as_("overdue_installments"),
				Coalesce(Sum(Case().when(installment, scope.outstanding_amount)), 0).as_("overdue_installment_amount"),
			)
		metrics.update(query.run(as_dict=True)[0])

	refinancing = "Debt Refinancing"
	if can_read_fields(refinancing, ("docstatus", "status")):
		has_principal = can_read_fields(refinancing, ("unissued_principal", "issued_principal_pending"))
		fields = ["name"] + (["unissued_principal", "issued_principal_pending"] if has_principal else [])
		scope = frappe.get_list(refinancing, fields=fields, filters={"docstatus": 1, "status": "Active"},
			order_by=None, run=False).as_("active")
		query = frappe.qb.from_(scope).select(Count(scope.name).as_("active_refinancings"))
		if has_principal:
			query = query.select((
				Coalesce(Sum(scope.unissued_principal), 0) + Coalesce(Sum(scope.issued_principal_pending), 0)
			).as_("refinanced_principal"))
		metrics.update(query.run(as_dict=True)[0])

	lots = read_rows("Advance Ledger Entry", ["balance_type", "movement_type", "remaining_amount"], {
		"entry_kind": "Credit", "movement_type": ["!=", "Reversal"], "is_reversed": 0, "remaining_amount": [">", 0],
	})
	if lots is not None:
		advance_totals = {MONTHLY_ADVANCE: Decimal(0), AVAILABLE_CREDIT: Decimal(0)}
		for lot in lots:
			balance_type = get_ledger_balance_type(lot)
			if balance_type in advance_totals:
				advance_totals[balance_type] += to_decimal(lot.remaining_amount, quantum)
		metrics.update(monthly_advances=advance_totals[MONTHLY_ADVANCE], available_credit=advance_totals[AVAILABLE_CREDIT])

	return {
		"today": today, "month_start": month_start, "tomorrow": add_days(today, 1),
		"currency": currency, "currency_precision": precision, "metrics": metrics,
		"reports": available_reports("Daily Collection", "Aging Report", "Advance Payments", "Advances and Surpluses"),
	}

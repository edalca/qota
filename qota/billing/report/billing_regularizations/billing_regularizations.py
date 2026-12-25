# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import frappe
from frappe import _

from qota.billing.doctype.billing_regularization.billing_regularization import (
	get_regularization_report_rows,
)


def execute(filters=None):
	filters = frappe._dict(filters or {})
	columns = [
		_column("regularization", _("Billing Regularization"), "Link", 170, "Billing Regularization"),
		_column("mode", _("Regularization Mode"), "Data", 145),
		_column("result", _("Execution Result"), "Data", 155),
		_column("service_contract", _("Service Contract"), "Link", 125, "Service Contract"),
		_column("subscriber", _("Subscriber"), "Link", 125, "Subscriber"),
		_column("monthly_bill", _("Original Monthly Bill"), "Link", 155, "Monthly Bill"),
		_column("replacement_bill", _("Replacement Monthly Bill"), "Link", 155, "Monthly Bill"),
		_column("billing_period", _("Period"), "Data", 90),
		_column("source_debt", _("Original Obligation"), "Link", 160, "Debt Ledger Entry"),
		_column("adjustment_debt", _("Adjustment Obligation"), "Link", 160, "Debt Ledger Entry"),
		_column("original_amount", _("Original Net Amount"), "Currency", 125),
		_column("current_amount", _("Current Economic Amount"), "Currency", 125),
		_column("target_amount", _("Corrected Net Amount"), "Currency", 125),
		_column("delta", _("Economic Difference"), "Currency", 125),
		_column("debt_reduction", _("Debt Reduction"), "Currency", 120),
		_column("waived_amount", _("Waived Amount"), "Currency", 120),
		_column("available_credit", _("Available Credit"), "Currency", 120),
		_column("late_fee_credit", _("Late Payment Surcharge Credit"), "Currency", 120),
		_column("due_date", _("Due Date"), "Date", 100),
		_column("authorized_by", _("Authorized By"), "Link", 145, "User"),
		_column("executed_at", _("Executed At"), "Datetime", 150),
		_column("reversed_at", _("Reversed At"), "Datetime", 150),
		_column("result_message", _("Result Explanation"), "Data", 300),
	]
	child_fields = [
		column["fieldname"]
		for column in columns
		if column["fieldname"] not in {"regularization", "mode", "authorized_by", "reversed_at"}
	]
	return columns, get_regularization_report_rows(filters, child_fields)


def _column(fieldname, label, fieldtype, width, options=None):
	return dict(fieldname=fieldname, label=label, fieldtype=fieldtype, width=width, options=options)

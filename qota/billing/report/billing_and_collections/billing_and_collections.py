# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Billing and Collections reconciliation by billing period without double counting."""

from __future__ import annotations

from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import flt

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
		{"label": _("Period"), "fieldname": "period", "fieldtype": "Data", "width": 105},
		{"label": _("Billed Amount"), "fieldname": "billed", "fieldtype": "Currency", "width": 125},
		{"label": _("Regularization Adjustment"), "fieldname": "adjustments", "fieldtype": "Currency", "width": 130},
		{"label": _("Adjustment Credit"), "fieldname": "reductions", "fieldtype": "Currency", "width": 130},
		{"label": _("Waiver"), "fieldname": "waived", "fieldtype": "Currency", "width": 115},
		{"label": _("Available Credit Applied"), "fieldname": "credit_paid", "fieldtype": "Currency", "width": 130},
		{"label": _("Surcharges"), "fieldname": "surcharges", "fieldtype": "Currency", "width": 115},
		{"label": _("Direct Payments"), "fieldname": "regular_paid", "fieldtype": "Currency", "width": 130},
		{"label": _("Applied Advances"), "fieldname": "advances_paid", "fieldtype": "Currency", "width": 130},
		{"label": _("Refinanced"), "fieldname": "refinanced", "fieldtype": "Currency", "width": 120},
		{"label": _("Total Settled"), "fieldname": "total_collected", "fieldtype": "Currency", "width": 130},
		{"label": _("Pending Balance"), "fieldname": "pending", "fieldtype": "Currency", "width": 130},
		{"label": _("Efficiency %"), "fieldname": "efficiency", "fieldtype": "Percent", "width": 105},
	]


def _parse_year(fiscal_year: str | None) -> str | None:
	if not fiscal_year:
		return None
	yr = frappe.db.get_value("Billing Year", fiscal_year, "year_name") or fiscal_year
	yr = str(yr).strip()
	return yr if len(yr) == 4 and yr.isdigit() else None


def get_data(filters):
	"""Reconcile emitted monthly billing and surcharges against real ledger settlements by MM-YYYY period."""
	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)
	year_str = _parse_year(filters.get("fiscal_year"))

	where_parts = ["docstatus != 2", "entry_type IN ('Monthly Fee', 'Regularization Adjustment', 'Surcharge')", "billing_period IS NOT NULL", "billing_period != ''"]
	params = []
	if year_str:
		where_parts.append("billing_period LIKE %s")
		params.append(f"%-{year_str}")

	ledgers = frappe.db.sql(
		f"""
		SELECT name, billing_period, entry_type, amount, paid_amount,
		       advance_applied_amount, refinanced_amount, waived_amount,
		       adjustment_credit_amount, outstanding_amount
		FROM `tabDebt Ledger Entry`
		WHERE {' AND '.join(where_parts)}
		""",
		tuple(params),
		as_dict=True,
	)

	credit_by_debt = dict(frappe.db.sql(
		"""
		SELECT entry.debt_ledger_entry, SUM(entry.amount)
		FROM `tabAdvance Ledger Entry` entry
		WHERE entry.entry_kind = 'Debit' AND entry.movement_type = 'Credit Application' AND entry.is_reversed = 0
		  AND entry.debt_ledger_entry IS NOT NULL
		GROUP BY entry.debt_ledger_entry
		"""
	))
	report_map: dict[str, dict] = {}
	for dle in ledgers:
		period = (dle.billing_period or "").strip()
		if "-" not in period:
			continue
		parts = period.split("-")
		if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()) or (year_str and parts[1] != year_str):
			continue

		if period not in report_map:
			report_map[period] = {
				"period": period,
				"billed": zero,
				"surcharges": zero,
				"regular_paid": zero,
				"advances_paid": zero,
				"refinanced": zero,
				"credit_paid": zero, "waived": zero, "reductions": zero, "adjustments": zero,
				"total_collected": zero,
				"pending": zero,
				"efficiency": 0.0,
			}

		row = report_map[period]
		amt = to_decimal(dle.amount, quantum)
		paid = to_decimal(dle.paid_amount, quantum)
		adv = to_decimal(dle.advance_applied_amount, quantum)
		ref = to_decimal(dle.refinanced_amount, quantum)
		waived = to_decimal(dle.waived_amount, quantum)
		adj = to_decimal(dle.adjustment_credit_amount, quantum)
		out = to_decimal(dle.outstanding_amount, quantum)

		if dle.entry_type == "Monthly Fee":
			row["billed"] = (row["billed"] + amt).quantize(quantum)
		elif dle.entry_type == "Regularization Adjustment":
			row["adjustments"] += amt
		else:
			row["surcharges"] = (row["surcharges"] + amt).quantize(quantum)

		credit = to_decimal(credit_by_debt.get(dle.name), quantum)
		row["regular_paid"] += paid - credit
		row["credit_paid"] += credit
		row["waived"] += waived
		row["reductions"] += adj
		row["advances_paid"] = (row["advances_paid"] + adv).quantize(quantum)
		row["refinanced"] = (row["refinanced"] + ref).quantize(quantum)
		row["total_collected"] = (row["total_collected"] + paid + adv + ref + waived + adj).quantize(quantum)
		row["pending"] = (row["pending"] + out).quantize(quantum)

	sorted_periods = sorted(report_map.keys(), key=lambda x: (x.split("-")[1], x.split("-")[0]))

	final_data = []
	for p in sorted_periods:
		row = report_map[p]
		total_emitted = (row["billed"] + row["surcharges"] + row["adjustments"]).quantize(quantum)
		eff = float((row["total_collected"] / total_emitted) * Decimal("100")) if total_emitted > zero else 0.0
		mm, yyyy = p.split("-")
		final_data.append(
			{
				"period": f"{yyyy}-{mm}",
				"billed": float(row["billed"]),
				"surcharges": float(row["surcharges"]),
				"adjustments": float(row["adjustments"]),
				"credit_paid": float(row["credit_paid"]),
				"waived": float(row["waived"]),
				"reductions": float(row["reductions"]),
				"regular_paid": float(row["regular_paid"]),
				"advances_paid": float(row["advances_paid"]),
				"refinanced": float(row["refinanced"]),
				"total_collected": float(row["total_collected"]),
				"pending": float(row["pending"]),
				"efficiency": round(eff, 2),
			}
		)

	return final_data


def get_report_summary(data):
	if not data:
		return []
	billed = sum(flt(r["billed"]) + flt(r["surcharges"]) + flt(r["adjustments"]) for r in data)
	settled = sum(flt(r["total_collected"]) for r in data)
	pending = sum(flt(r["pending"]) for r in data)
	return [
		{"value": billed, "label": _("Total Billed"), "datatype": "Currency", "indicator": "Blue"},
		{"value": settled, "label": _("Total Settled"), "datatype": "Currency", "indicator": "Green"},
		{"value": pending, "label": _("Pending Balance"), "datatype": "Currency", "indicator": "Orange"},
	]

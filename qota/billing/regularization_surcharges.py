"""Value paid late charges at the days and rates recorded on the original charge."""

import json
from decimal import Decimal

import frappe
from frappe import _

from qota.billing.regularization_history import get_effective_bill_adjustments
from qota.common.money import reconcile_largest_remainder, to_decimal


def get_paid_surcharge_credit(monthly_bill, corrected_service_nets, quantum):
	"""Return the additional credit for overpaid charges, after previous restitutions."""
	charges = frappe.db.sql(
		"""
		SELECT sc.name, sc.contract_service, sc.calculation_breakdown_json, sc.amount,
		       dle.name AS obligation, dle.amount AS ledger_amount, dle.paid_amount,
		       dle.advance_applied_amount
		FROM `tabService Charge` sc
		LEFT JOIN `tabDebt Ledger Entry` dle ON dle.reference_doctype = 'Service Charge'
		 AND dle.reference_name = sc.name AND dle.docstatus != 2
		WHERE sc.source_monthly_bill = %s AND sc.docstatus = 1 AND sc.is_automatic_late_surcharge = 1
		ORDER BY sc.name
		""",
		(monthly_bill,), as_dict=True,
	)
	zero = Decimal(0).quantize(quantum)
	if not charges:
		return zero
	original_total = to_decimal(frappe.db.get_value("Monthly Bill", monthly_bill, "grand_total"), quantum)
	net = {k: to_decimal(v, quantum) for k, v in corrected_service_nets.items()}
	target_total = sum(net.values(), zero)
	history = get_effective_bill_adjustments(monthly_bill)
	credited = sum((to_decimal(json.loads(row.details).get("late_fee_credit", 0), quantum) for row in history), zero)
	excess = zero
	seen = set()
	for charge in charges:
		if charge.name in seen or not charge.obligation or charge.amount != charge.ledger_amount:
			frappe.throw(_("Cannot reconcile the obligation of surcharge {0}.").format(charge.name))
		seen.add(charge.name)
		paid = to_decimal(charge.paid_amount, quantum) + to_decimal(charge.advance_applied_amount, quantum)
		if paid <= zero:
			continue
		try:
			slices = json.loads(charge.calculation_breakdown_json)
			corrected = Decimal(0)
			recorded = Decimal(0)
			for interval in slices:
				# Older charges predate any billing regularization and used the original bill total.
				old_total = to_decimal(interval.get("economic_total", original_total), quantum)
				settled = old_total - to_decimal(interval["bill_balance"], quantum)
				balance = max(zero, target_total - settled)
				basis = reconcile_largest_remainder(balance, net, quantum).get(charge.contract_service, zero) if balance else zero
				days = int(interval["days"])
				value = Decimal(str(interval["rate_value"])) * days
				method = interval["calculation_mode"]
				if method == "Daily Percentage":
					value *= basis / 100
				elif method != "Daily Fixed Amount":
					raise ValueError
				if basis > zero:
					corrected += value
				recorded += Decimal(str(interval["raw_surcharge"]))
			if to_decimal(recorded, quantum) != to_decimal(charge.amount, quantum):
				raise ValueError
		except (KeyError, TypeError, ValueError, ArithmeticError):
			frappe.throw(_("Cannot reconstruct the historical calculation of surcharge {0}.").format(charge.name))
		excess += max(zero, paid - to_decimal(corrected, quantum))
	return max(zero, excess - credited)

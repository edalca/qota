"""Read accounted billing adjustments in their execution order."""

import frappe


def get_effective_bill_adjustments(monthly_bill, *, for_update=False):
	return frappe.db.sql(
		"""
		SELECT i.*, i.parent AS regularization, r.service_rate AS regularization_service_rate
		FROM `tabBilling Regularization Item` i
		JOIN `tabBilling Regularization` r ON r.name = i.parent
		WHERE i.monthly_bill = %s AND i.parenttype = 'Billing Regularization'
		  AND i.docstatus = 1 AND r.docstatus = 1 AND i.result = 'Processed' AND i.delta != 0
		  AND COALESCE(i.replacement_bill, '') = ''
		ORDER BY i.executed_at, i.parent, i.name
		""" + (" FOR UPDATE" if for_update else ""),
		(monthly_bill,),
		as_dict=True,
	)

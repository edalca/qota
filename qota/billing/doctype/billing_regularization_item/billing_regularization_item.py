# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt


from qota.common.transactions import (
	ProtectedChild,
	block_child_row_trash,
	block_direct_child_write,
	block_document_rename,
)


class BillingRegularizationItem(ProtectedChild):
	def validate(self):
		block_direct_child_write(self)

	def on_trash(self):
		block_child_row_trash(self)

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def before_update_after_submit(self):
		block_direct_child_write(self)


def get_processed_period_exclusions(contract, *, lock=False):
	"""Project only effective exclusion rows of submitted regularizations."""
	import frappe

	if not frappe.db.exists("DocType", "Billing Regularization"):
		return []
	return frappe.db.sql(
		"""
		SELECT regularization.name, item.billing_cycle, item.billing_year AS fiscal_year, item.fiscal_month
		FROM `tabBilling Regularization Item` item
		INNER JOIN `tabBilling Regularization` regularization ON regularization.name = item.parent
		WHERE item.service_contract = %s AND regularization.docstatus = 1
		  AND regularization.mode = 'Period Exclusion'
		  AND item.result = 'Processed'
		""" + (" FOR UPDATE" if lock else ""),
		(contract,), as_dict=True,
	)

# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt


from qota.common.transactions import (
	ProtectedChild,
	block_child_row_trash,
	block_direct_child_write,
	block_document_rename,
)


class PaymentReceiptItem(ProtectedChild):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		advance_portion: DF.Currency
		amount: DF.Currency
		balance: DF.Currency
		billing_details: DF.SmallText | None
		billing_period: DF.Data | None
		cash_portion: DF.Currency
		debt_ledger_entry: DF.Link | None
		description: DF.Data | None
		due_date: DF.Date | None
		is_partial_payment: DF.Check
		original_outstanding: DF.Currency
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		payment_concept: DF.Literal[
			"Connection Fee",
			"Monthly Fee",
			"Late Fee",
			"Reconnection Fee",
			"Other Fee",
			"Service Fine",
			"Surcharge",
			"Refinancing Down Payment",
			"Refinancing Installment",
			"Refinancing Capital Payment",
			"Refinancing Early Settlement",
			"Payment Difference",
			"Regularization Adjustment",
		]
	# end: auto-generated types

	def validate(self):
		block_direct_child_write(self)

	def on_trash(self):
		block_child_row_trash(self)

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def before_update_after_submit(self):
		block_direct_child_write(self)

# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class PaymentReceiptItem(Document):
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

	pass

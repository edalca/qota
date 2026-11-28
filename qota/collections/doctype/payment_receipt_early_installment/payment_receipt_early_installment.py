# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class PaymentReceiptEarlyInstallment(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		early_payable_amount: DF.Currency
		installment_number: DF.Int
		non_capitalized_interest_amount: DF.Currency
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		principal_amount: DF.Currency
		scheduled_generation_date: DF.Date | None
	# end: auto-generated types

	pass

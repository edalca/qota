# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class PaymentReceiptAdvancePeriod(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		estimated_amount: DF.Currency
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		period: DF.Data
	# end: auto-generated types

	pass

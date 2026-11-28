# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class PaymentReceiptAdvanceConcept(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		entry_type: DF.Literal[
			"Monthly Fee",
			"Connection Fee",
			"Reconnection Fee",
			"Service Fine",
			"Surcharge",
			"Refinancing Installment",
			"Payment Difference",
		]
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
	# end: auto-generated types

	pass

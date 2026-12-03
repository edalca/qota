# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Child row recording each payment method line on a Payment Receipt."""

from __future__ import annotations

from frappe.model.document import Document


class PaymentReceiptPayment(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		amount: DF.Currency
		check_bank: DF.Data | None
		check_date: DF.Date | None
		custodial_source_receipt: DF.Link | None
		destination_account: DF.Link | None
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		payment_method: DF.Literal[
			"Cash",
			"Bank Transfer",
			"Bank Deposit",
			"Card",
			"Check",
			"Custodial Reapplication",
		]
		reference_no: DF.Data | None
		supporting_attachment: DF.Attach | None
	# end: auto-generated types

	def get_invalid_links(self, is_submittable=False):
		invalid_links, cancelled_links = super().get_invalid_links(is_submittable=is_submittable)
		# Custodial Reapplication intentionally references a cancelled (docstatus == 2)
		# Payment Receipt whose funds were retained in custody ("Retain in Custody").
		cancelled_links = [
			entry for entry in cancelled_links if entry[0] != "custodial_source_receipt"
		]
		return invalid_links, cancelled_links

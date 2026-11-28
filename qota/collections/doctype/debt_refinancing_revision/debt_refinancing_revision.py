# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class DebtRefinancingRevision(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		accrued_interest_delta: DF.Currency
		actor_user: DF.Link
		effective_date: DF.Date
		future_interest_reduced: DF.Currency
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		previous_schedule_json: DF.LongText | None
		principal_settled_delta: DF.Currency
		reason: DF.SmallText | None
		resulting_schedule_json: DF.LongText | None
		revision_number: DF.Int
		revision_type: DF.Literal[
			"Initial",
			"Early Installment",
			"Capital Payment - Reduce Term",
			"Capital Payment - Reduce Installment",
			"Early Full Settlement",
			"Restructuring",
			"Proposal Revalidation",
		]
		trigger_payment_receipt: DF.Link | None
	# end: auto-generated types

	pass

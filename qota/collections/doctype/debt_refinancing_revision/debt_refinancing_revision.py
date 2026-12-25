# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt


from qota.common.transactions import (
	ProtectedChild,
	block_child_row_trash,
	block_direct_child_write,
	block_document_rename,
)


class DebtRefinancingRevision(ProtectedChild):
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

	def validate(self):
		block_direct_child_write(self)

	def on_trash(self):
		block_child_row_trash(self)

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def before_update_after_submit(self):
		block_direct_child_write(self)

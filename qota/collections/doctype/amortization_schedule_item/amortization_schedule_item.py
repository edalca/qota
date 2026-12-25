# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt


from qota.common.transactions import (
	ProtectedChild,
	block_child_row_trash,
	block_direct_child_write,
	block_document_rename,
)


class AmortizationScheduleItem(ProtectedChild):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		amount: DF.Currency
		closing_principal: DF.Currency
		debt_ledger_entry: DF.Link | None
		due_date: DF.Date
		effective_generation_date: DF.Date | None
		installment_amount: DF.Currency
		installment_number: DF.Int
		interest_amount: DF.Currency
		is_early_generated: DF.Check
		non_capitalized_interest_amount: DF.Currency
		opening_principal: DF.Currency
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		period_start_date: DF.Date | None
		principal_amount: DF.Currency
		scheduled_generation_date: DF.Date | None
		status: DF.Literal[
			"Pending Generation",
			"Pending Payment",
			"Partially Paid",
			"Paid",
			"Refinanced",
			"Replaced",
			"Pending",
			"Billed",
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

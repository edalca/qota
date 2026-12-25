# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt


from qota.common.transactions import (
	ProtectedChild,
	block_child_row_trash,
	block_direct_child_write,
	block_document_rename,
)


class AdvanceOperationAllocation(ProtectedChild):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		applied_amount: DF.Currency
		billing_period: DF.Data | None
		debt_ledger_entry: DF.Link
		entry_type: DF.Data | None
		outstanding_after: DF.Currency
		outstanding_before: DF.Currency
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
	# end: auto-generated types

	def validate(self):
		block_direct_child_write(self)

	def on_trash(self):
		block_child_row_trash(self)

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def before_update_after_submit(self):
		block_direct_child_write(self)

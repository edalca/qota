# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt


from qota.common.transactions import (
	ProtectedChild,
	block_child_row_trash,
	block_direct_child_write,
	block_document_rename,
)


class RefinancingProjectedSurcharge(ProtectedChild):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		contract_service: DF.Link
		materialized_dle: DF.Link | None
		materialized_service_charge: DF.Link | None
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		projected_amount: DF.Currency
		service_charge_type: DF.Link
		source_dle: DF.Link
		source_monthly_bill: DF.Link | None
		surcharge_days: DF.Int
	# end: auto-generated types

	def validate(self):
		block_direct_child_write(self)

	def on_trash(self):
		block_child_row_trash(self)

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def before_update_after_submit(self):
		block_direct_child_write(self)

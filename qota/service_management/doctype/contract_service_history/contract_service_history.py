# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt


from qota.common.transactions import (
	ProtectedChild,
	block_child_row_trash,
	block_direct_child_write,
	block_document_rename,
)


class ContractServiceHistory(ProtectedChild):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		actor: DF.Link | None
		billing_basis: DF.Literal["", "Flat Rate", "Metered"]
		effective_from: DF.Date | None
		effective_to: DF.Date | None
		event_type: DF.Literal[
			"Registration",
			"Activation",
			"Suspension",
			"Reconnection",
			"Category Change",
			"Modality Change",
			"Meter Change",
			"Plan Change",
			"Termination",
			"Historical Ambiguity",
		]
		is_accredited: DF.Check
		meter_id: DF.Data | None
		meter_reading: DF.Float
		notes: DF.SmallText | None
		operational_status: DF.Literal[
			"Pending Activation",
			"Active",
			"Suspended",
			"Terminated",
			"Unknown",
		]
		recorded_at: DF.Datetime | None
		reference_doctype: DF.Link | None
		reference_name: DF.DynamicLink | None
		sequence_no: DF.Int
		service_category: DF.Link | None
	# end: auto-generated types

	def validate(self):
		block_direct_child_write(self)

	def on_trash(self):
		block_child_row_trash(self)

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def before_update_after_submit(self):
		block_direct_child_write(self)

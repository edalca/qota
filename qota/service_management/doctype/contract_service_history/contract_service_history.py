# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class ContractServiceHistory(Document):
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

	pass

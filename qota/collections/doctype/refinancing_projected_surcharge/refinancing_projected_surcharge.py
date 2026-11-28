# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class RefinancingProjectedSurcharge(Document):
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

	pass

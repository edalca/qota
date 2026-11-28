# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class AmortizationScheduleItem(Document):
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

	pass

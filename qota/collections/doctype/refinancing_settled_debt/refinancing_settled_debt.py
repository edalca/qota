# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class RefinancingSettledDebt(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		billing_period: DF.Data | None
		captured_outstanding_amount: DF.Currency
		debt_ledger_entry: DF.Link
		down_payment_applied: DF.Currency
		due_date: DF.Date | None
		entry_type: DF.Data | None
		interest_portion: DF.Currency
		original_amount: DF.Currency
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		principal_portion: DF.Currency
		reference_doctype: DF.Data | None
		reference_name: DF.Data | None
		refinanced_portion: DF.Currency
		settled_amount: DF.Currency
		source_refinancing: DF.Link | None
	# end: auto-generated types

	pass

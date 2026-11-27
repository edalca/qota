# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import getdate


class BillingYear(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		end_date: DF.Date
		is_closed: DF.Check
		start_date: DF.Date
		year_name: DF.Int
	# end: auto-generated types

	def validate(self):
		if getdate(self.end_date) < getdate(self.start_date):
			frappe.throw(_("End Date cannot be earlier than Start Date."))

		overlap = frappe.db.sql(
			"""
			SELECT name
			FROM `tabBilling Year`
			WHERE name != %s
			  AND start_date <= %s
			  AND end_date >= %s
			LIMIT 1
			""",
			(self.name or "", self.end_date, self.start_date),
		)
		if overlap:
			frappe.throw(
				_("Billing Year validity period overlaps with existing Billing Year {0}.").format(
					overlap[0][0]
				)
			)

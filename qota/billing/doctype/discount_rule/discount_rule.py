# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt


class DiscountRule(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		application_scope: DF.Literal["General", "Service"]
		condition_type: DF.Literal["Age", "Manual Tag", "All Subscribers"]
		description: DF.SmallText | None
		discount_name: DF.Data
		discount_percentage: DF.Percent
		discount_type: DF.Literal["Fixed Amount", "Percentage"]
		fixed_amount: DF.Currency
		is_active: DF.Check
		maximum_age: DF.Int
		minimum_age: DF.Int
		requires_cistern: DF.Literal["Irrelevant", "Yes", "No"]
		service_category: DF.Link | None
		service_type: DF.Link | None
	# end: auto-generated types

	def validate(self):
		self.application_scope = self.application_scope or "General"
		self.requires_cistern = "Irrelevant"
		self.validate_scope()
		self.validate_discount_value()
		if self.condition_type == "Age":
			self.validate_age_range()

	def validate_scope(self):
		"""Ensure General rules carry no service filter and Service rules target a valid type/category."""
		if self.application_scope == "General":
			self.service_type = None
			self.service_category = None
			return

		if not self.service_type and not self.service_category:
			frappe.throw(_("Service-scoped Discount Rules require at least a Service Type or Service Category."))

		if self.service_category:
			cat_type = frappe.db.get_value("Service Category", self.service_category, "service_type")
			if not cat_type:
				frappe.throw(_("Service Category {0} does not exist.").format(self.service_category))
			if self.service_type and self.service_type != cat_type:
				frappe.throw(
					_("Service Category '{0}' belongs to Service Type '{1}', not '{2}'.").format(
						self.service_category, cat_type, self.service_type
					)
				)
			if not self.service_type:
				self.service_type = cat_type

	def validate_discount_value(self):
		"""Ensure the selected discount type has a valid positive value."""
		if self.discount_type == "Percentage":
			if flt(self.discount_percentage) <= 0 or flt(self.discount_percentage) > 100:
				frappe.throw(_("Discount percentage must be greater than 0 and at most 100."))
			self.fixed_amount = 0

		elif self.discount_type == "Fixed Amount":
			if flt(self.fixed_amount) <= 0:
				frappe.throw(_("Fixed Amount must be greater than 0."))
			self.discount_percentage = 0

	def validate_age_range(self):
		"""Validate age boundaries when condition type is Age."""
		if flt(self.minimum_age) < 0:
			frappe.throw(_("Minimum Age cannot be negative."))
		if self.minimum_age and self.maximum_age:
			if int(self.minimum_age) >= int(self.maximum_age):
				frappe.throw(_("Minimum Age must be less than Maximum Age."))

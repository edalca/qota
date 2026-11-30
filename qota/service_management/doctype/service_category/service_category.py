# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Reusable tariff classification categories belonging to a Service Type."""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, today

from qota.service_management.doctype.service_type.service_type import get_effective_policy_revision


class ServiceCategory(Document):
	"""Service tariff category linked to a configurable Service Type."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		allow_discounts: DF.Check
		description: DF.SmallText | None
		is_active: DF.Check
		service_name: DF.Data
		service_type: DF.Link
	# end: auto-generated types

	def validate(self):
		self.service_name = " ".join((self.service_name or "").split())
		if not self.service_name:
			frappe.throw(_("Category Name is required."))

		existing = frappe.db.sql(
			"""
			SELECT name
			FROM `tabService Category`
			WHERE LOWER(TRIM(service_name)) = LOWER(%s)
			  AND name != %s
			LIMIT 1
			""",
			(self.service_name, self.name or ""),
		)
		if existing:
			frappe.throw(
				_("A Service Category with name '{0}' already exists ({1}).").format(
					self.service_name, existing[0][0]
				)
			)

		if not self.service_type:
			frappe.throw(_("Service Type is required for Service Category."))

		st = frappe.db.get_value(
			"Service Type",
			self.service_type,
			["is_active"],
			as_dict=True,
		)
		if not st:
			frappe.throw(_("Service Type {0} does not exist.").format(self.service_type))

		if not self.is_new():
			prev_type = frappe.db.get_value("Service Category", self.name, "service_type")
			if prev_type and prev_type != self.service_type:
				if frappe.db.exists("Contract Service", {"service_category": self.name}) or frappe.db.exists(
					"Service Rate", {"service_category": self.name}
				):
					frappe.throw(
						_(
							"Cannot change Service Type on category '{0}' because Contract Service or "
							"Service Rate records already reference it."
						).format(self.service_name)
					)
				if not cint(st.is_active):
					frappe.throw(_("Target Service Type '{0}' must be active.").format(self.service_type))
		elif not cint(st.is_active):
			frappe.throw(_("Service Type '{0}' must be active to create a category.").format(self.service_type))

		# Keep the legacy mirror aligned with the current Service Type policy.
		self.allow_discounts = cint(get_effective_policy_revision(self.service_type, today())["allow_discounts"])

	def on_trash(self):
		for doctype in (
			"Contract Service",
			"Service Rate",
			"Service Charge Rate",
			"Service Charge",
			"Service Contract",
			"Connection Bill",
			"Service Fine",
		):
			if frappe.db.exists(doctype, {"service_category": self.name}):
				frappe.throw(
					_("Cannot delete Service Category '{0}' because {1} records reference it.").format(
						self.service_name, _(doctype)
					)
				)

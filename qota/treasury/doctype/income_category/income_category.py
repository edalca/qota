# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Catalog of non-contractual institutional income categories."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document


class IncomeCategory(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		category_name: DF.Data
		description: DF.SmallText | None
		is_active: DF.Check
	# end: auto-generated types

	def validate(self) -> None:
		self.category_name = (self.category_name or "").strip()
		if not self.category_name:
			frappe.throw(_("Category Name is required."))

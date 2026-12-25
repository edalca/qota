# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import re

from frappe import _
from frappe.utils.formatters import format_value

from qota.common.transactions import (
	ProtectedChild,
	block_child_row_trash,
	block_direct_child_write,
	block_document_rename,
)

INSTALLMENT_DESCRIPTION = "Refinancing Installment #{0} — {1}"


class MonthlyBillItem(ProtectedChild):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
	# end: auto-generated types

	def get_display_description(self):
		if self.installment_debt and self.description:
			# Existing installments may contain the English or Spanish issuance label.
			for label in (INSTALLMENT_DESCRIPTION, _("Refinancing Installment #{0} — {1}", lang="es")):
				pattern = re.escape(label).replace(r"\{0\}", r"([0-9]+)").replace(r"\{1\}", r"(.+)")
				if match := re.fullmatch(pattern, self.description):
					return _("Refinancing Installment #{0} — {1}").format(*match.groups())
		return self.description

	def get_formatted(self, fieldname, *args, **kwargs):
		if fieldname == "description" and self.installment_debt:
			return format_value(self.get_display_description(), self.meta.get_field(fieldname))
		return super().get_formatted(fieldname, *args, **kwargs)

	def is_print_hide(self, fieldname, df=None, for_print=True):
		if self.flags.hide_service_breakdown and fieldname in ("gross_amount", "service_discount_amount"):
			return True
		return super().is_print_hide(fieldname, df, for_print)

	def validate(self):
		block_direct_child_write(self)

	def on_trash(self):
		block_child_row_trash(self)

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def before_update_after_submit(self):
		block_direct_child_write(self)

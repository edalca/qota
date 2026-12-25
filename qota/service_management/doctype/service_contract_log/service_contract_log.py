# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from qota.common.transactions import block_document_rename


class ServiceContractLog(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		change_type: DF.Literal[
			"Contract Activation",
			"Contract Closure",
			"Contract Cancellation",
			"Service Added",
			"Cistern Update",
			"Billing Basis Change",
			"Status Change",
		]
		description: DF.SmallText | None
		field_changed: DF.Data | None
		operation_date: DF.Date
		reference_doctype: DF.Link | None
		reference_name: DF.DynamicLink | None
		service_contract: DF.Link
		user: DF.Link | None
	# end: auto-generated types

	def validate(self):
		if not self.is_new():
			frappe.throw(_("Audit logs cannot be modified once they are created."))

	def db_update(self):
		frappe.throw(_("Audit logs cannot be modified once they are created."))

	def on_trash(self):
		if "System Manager" not in frappe.get_roles():
			frappe.throw(_("Only System Managers can delete audit logs."))

	def before_insert(self):
		self.user = frappe.session.user

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

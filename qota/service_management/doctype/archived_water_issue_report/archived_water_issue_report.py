"""Protect archived legacy reports from operational writes."""

import frappe
from frappe.model.document import Document


class ArchivedWaterIssueReport(Document):
	def _reject_write(self, *args, **kwargs):
		raise frappe.PermissionError

	db_insert = db_update = before_rename = on_trash = _reject_write

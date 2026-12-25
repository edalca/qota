"""Institutional administrative reasons for suspending a service."""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from qota.common.transactions import block_document_rename


class SuspensionReason(Document):
	def before_insert(self):
		self.reason_name = " ".join((self.reason_name or "").split())

	def validate(self):
		if not self.reason_name or self.reason_name.casefold() in {"arrears", _("Arrears").casefold()}:
			frappe.throw(_("Enter an administrative reason distinct from arrears."))
		if not self.is_new():
			old = self.get_doc_before_save()
			if old.reason_name != self.reason_name or cint(old.requires_unpaid_fine) != cint(self.requires_unpaid_fine):
				frappe.throw(_("The reason name and fine requirement cannot be changed."))

	def before_rename(self, old, new, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def on_trash(self):
		for doctype in ("Service Policy Reason", "Service Status Cycle", "Service Charge Rate"):
			if frappe.db.exists(doctype, {"administrative_reason": self.name}):
				frappe.throw(_("This suspension reason is in use. Disable it instead."))


def available_reason(name, *, lock=False):
	"""Return enabled reason details for a new suspension, including required evidence."""
	if not name:
		return None
	row = frappe.db.get_value(
		"Suspension Reason", name, ["name", "enabled", "requires_unpaid_fine"],
		as_dict=True, for_update=lock,
	)
	return row if row and row.enabled else None

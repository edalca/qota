# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt

from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	make_debt_ledger_entry,
	void_unsettled_debt_for_source,
)
from qota.common.transactions import block_document_rename, block_finalized_document_trash


_LEGACY_MSG = _(
	"Service Fine has been operationally replaced by Service Charge. Record new fines and surcharges in Service Charge."
)


class ServiceFine(Document):
	def validate(self):
		if not (frappe.flags.get("in_patch") or self.flags.get("_allow_legacy_migration")):
			frappe.throw(_LEGACY_MSG)
		if flt(self.amount) <= 0:
			frappe.throw(_("The fine amount must be greater than zero."))

	def before_submit(self):
		if not (frappe.flags.get("in_patch") or self.flags.get("_allow_legacy_migration")):
			frappe.throw(_LEGACY_MSG)

	def before_cancel(self):
		if not (frappe.flags.get("in_patch") or self.flags.get("_allow_legacy_migration")):
			frappe.throw(_LEGACY_MSG)

	def on_submit(self):
		self.db_set("status", "Unpaid")
		make_debt_ledger_entry(
			contract_name=self.service_contract,
			entry_type="Service Fine",
			amount=flt(self.amount),
			ref_dt=self.doctype,
			ref_dn=self.name,
			description=self.description or _("Service fine {0}: misuse of water.").format(self.name),
			reference_date=str(self.posting_date),
			skip_duplicate_check=True,
		)

	def on_cancel(self):
		linked = frappe.db.get_value(
			"Service Suspension",
			{"service_fine": self.name, "docstatus": ["<", 2]},
			"name",
		)
		if linked:
			frappe.throw(
				_("Cancel Service Suspension {0} before cancelling this fine.").format(linked)
			)
		void_unsettled_debt_for_source(self.doctype, self.name)
		self.db_set("status", "Cancelled")

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def on_trash(self):
		block_finalized_document_trash(self)


def on_debt_effect(doc, method=None) -> None:
	if doc.reference_doctype != "Service Fine" or not doc.reference_name or doc.docstatus == 2:
		return
	source = frappe.db.get_value(
		"Service Fine", doc.reference_name, ["docstatus", "status"], as_dict=True, for_update=True,
	)
	if source and source.docstatus == 1:
		status = "Paid" if doc.status == "Paid" else "Unpaid"
		if source.status != status:
			frappe.db.set_value("Service Fine", doc.reference_name, "status", status, update_modified=False)

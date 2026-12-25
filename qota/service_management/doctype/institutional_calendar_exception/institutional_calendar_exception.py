# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import frappe
from frappe import _

from qota.common.transactions import ProtectedChild, block_direct_child_write, block_document_rename


class InstitutionalCalendarException(ProtectedChild):
	def validate(self):
		# Parent saves validate the whole calendar and write children via db_update.
		frappe.throw(_("Save calendar exceptions through Institutional Settings."))

	def on_trash(self):
		frappe.throw(_("Save calendar exceptions through Institutional Settings."))

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def before_update_after_submit(self):
		block_direct_child_write(self)

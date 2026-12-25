# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Child table storing denomination counts for opening balances, cash sessions and reconciliations."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint

from qota.common.transactions import (
	ProtectedChild,
	block_child_row_trash,
	block_direct_child_write,
	block_document_rename,
)

CASH_COUNT_WRITE_AUTH = object()


class CashCountDenomination(ProtectedChild):
	def _assert_parent_mutable(self) -> None:
		parenttype = (self.parenttype or "").strip()
		parent = (self.parent or "").strip()
		if self.name and frappe.db.exists("Cash Count Denomination", self.name):
			persisted = frappe.db.get_value(
				"Cash Count Denomination", self.name, ["parenttype", "parent", "parentfield"], as_dict=True
			)
			if persisted and (
				persisted.parenttype != parenttype
				or persisted.parent != parent
				or persisted.parentfield != (self.parentfield or "")
			):
				frappe.throw(
					_("Cash Count Denomination row provenance cannot be reassigned."),
					frappe.PermissionError,
				)
			if persisted:
				parenttype = persisted.parenttype or parenttype
				parent = persisted.parent or parent
		if not parenttype or not parent:
			return
		if parenttype == "Treasury Opening Balance":
			status = frappe.db.get_value("Treasury Opening Balance", parent, "status")
			if status == "Confirmed":
				frappe.throw(
					_("Confirmed Treasury Opening Balance denomination rows are immutable."),
					frappe.PermissionError,
				)
		elif parenttype == "Cash Session":
			status = frappe.db.get_value("Cash Session", parent, "status")
			if status == "Closed":
				frappe.throw(
					_("Closed Cash Session denomination rows are immutable."),
					frappe.PermissionError,
				)
			if status == "Open":
				if self.flags.get("cash_count_write_auth") is not CASH_COUNT_WRITE_AUTH:
					frappe.throw(
						_("Open Cash Session denomination rows can only be recorded through session closure."),
						frappe.PermissionError,
					)
		elif parenttype == "Cash Session Exceptional Closure":
			docstatus = frappe.db.get_value("Cash Session Exceptional Closure", parent, "docstatus")
			if cint(docstatus) == 1 and self.flags.get("cash_count_write_auth") is not CASH_COUNT_WRITE_AUTH:
				frappe.throw(
					_("Submitted Cash Session Exceptional Closure denomination rows are immutable."),
					frappe.PermissionError,
				)
		elif parenttype == "Treasury Account Reconciliation":
			row = frappe.db.get_value(
				"Treasury Account Reconciliation", parent, ["docstatus", "status"], as_dict=True
			)
			if row and (cint(row.docstatus) or row.status in ("Reconciled", "Cancelled")):
				# The protected parent scope is reset even when Frappe fails mid-write.
				owner = self._require_parent_write()
				previous = owner.get_doc_before_save()
				if (
					previous
					and self.parentfield == "denominations"
					and self.docstatus == owner.docstatus == row.docstatus
					and owner.status == row.status
					and (owner._action, previous.docstatus, row.docstatus, row.status)
					in (("submit", 0, 1, "Reconciled"), ("cancel", 1, 2, "Cancelled"))
				):
					return
				frappe.throw(
					_("Finalized Treasury Account Reconciliation denomination rows are immutable."),
					frappe.PermissionError,
				)

	def before_rename(self, *args, **kwargs):
		block_document_rename(self)

	def db_insert(self, *args, **kwargs):
		self._assert_parent_mutable()
		return super().db_insert(*args, **kwargs)

	def db_update(self):
		self._assert_parent_mutable()
		return super().db_update()

	def on_trash(self):
		block_child_row_trash(self)

	def validate(self):
		block_direct_child_write(self)

	def before_update_after_submit(self):
		block_direct_child_write(self)

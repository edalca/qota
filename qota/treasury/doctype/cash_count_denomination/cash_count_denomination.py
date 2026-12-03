# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Child table storing denomination counts for opening balances and cash sessions."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document

CASH_COUNT_WRITE_AUTH = object()


class CashCountDenomination(Document):
	def _assert_parent_mutable(self) -> None:
		parenttype = (self.parenttype or "").strip()
		parent = (self.parent or "").strip()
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
			if docstatus == 1 and self.flags.get("cash_count_write_auth") is not CASH_COUNT_WRITE_AUTH:
				frappe.throw(
					_("Submitted Cash Session Exceptional Closure denomination rows are immutable."),
					frappe.PermissionError,
				)

	def db_insert(self, *args, **kwargs):
		self._assert_parent_mutable()
		return super().db_insert(*args, **kwargs)

	def db_update(self):
		self._assert_parent_mutable()
		return super().db_update()

	def on_trash(self):
		self._assert_parent_mutable()
		return super().on_trash()

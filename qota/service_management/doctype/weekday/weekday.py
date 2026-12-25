# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Fixed Monday–Sunday catalog governing service policy weekday selections."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document

WEEKDAY_NAMES: tuple[str, ...] = (
	"Monday",
	"Tuesday",
	"Wednesday",
	"Thursday",
	"Friday",
	"Saturday",
	"Sunday",
)

# Private in-memory authorization set bound by Python object identity (never flags/client).
_SEEDING_DOC_IDS: set[int] = set()


def ensure_weekdays() -> None:
	"""Idempotently seed the fixed Monday–Sunday catalog."""
	for weekday in WEEKDAY_NAMES:
		if not frappe.db.exists("Weekday", weekday):
			doc = frappe.get_doc({"doctype": "Weekday", "weekday_name": weekday})
			doc_id = id(doc)
			_SEEDING_DOC_IDS.add(doc_id)
			try:
				doc.insert(ignore_permissions=True)
			finally:
				_SEEDING_DOC_IDS.discard(doc_id)


class Weekday(Document):
	def before_insert(self):
		if id(self) not in _SEEDING_DOC_IDS or self.weekday_name not in WEEKDAY_NAMES:
			self.reject_change()
		self.day_order = WEEKDAY_NAMES.index(self.weekday_name) + 1

	def validate(self):
		if not self.is_new():
			self.reject_change()

	def on_trash(self):
		self.reject_change()

	def before_rename(self, olddn, newdn, merge=False):
		self.reject_change()

	@staticmethod
	def reject_change():
		frappe.throw(_("The weekday catalog is fixed and cannot be changed."), frappe.PermissionError)

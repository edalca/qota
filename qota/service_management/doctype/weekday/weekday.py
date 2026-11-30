# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from qota.service_management.service_policy_weekdays import WEEKDAY_NAMES


class Weekday(Document):
	def before_insert(self):
		if not self.flags.seeding_weekday or self.weekday_name not in WEEKDAY_NAMES:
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

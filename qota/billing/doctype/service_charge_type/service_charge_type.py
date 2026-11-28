# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Configurable catalog of non-recurring charge concepts."""

import re

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint


CHARGE_CATEGORIES = ("Connection", "Reconnection", "Fine", "Surcharge")
SURCHARGE_MODES = ("Manual", "Automatic Late Payment")
NATIVE_CHARGE_CATEGORIES = ("Connection", "Reconnection")
NATIVE_CONCEPT_DEFAULTS = {
	"Connection": {
		"charge_code": "CONNECTION",
		"charge_name": "Connection Charge",
		"charge_category": "Connection",
		"surcharge_mode": "",
		"is_native_concept": 1,
		"allows_infraction_suspension": 0,
		"is_active": 1,
		"description": "Native concept for initial service connection charges.",
	},
	"Reconnection": {
		"charge_code": "RECONNECTION",
		"charge_name": "Reconnection Charge",
		"charge_category": "Reconnection",
		"surcharge_mode": "",
		"is_native_concept": 1,
		"allows_infraction_suspension": 0,
		"is_active": 1,
		"description": "Native concept for service reconnection charges.",
	},
}

NATIVE_LATE_PAYMENT_SURCHARGE_DEFAULTS = {
	"charge_code": "LATE_PAYMENT_SURCHARGE",
	"charge_name": "Late Payment Surcharge",
	"charge_category": "Surcharge",
	"surcharge_mode": "Automatic Late Payment",
	"is_native_concept": 1,
	"allows_infraction_suspension": 0,
	"is_active": 1,
	"description": "Native automatic late payment surcharge concept for overdue monthly bills.",
}


def _normalize_code(raw: str | None) -> str:
	text = " ".join((raw or "").split()).upper()
	text = re.sub(r"[^A-Z0-9]+", "_", text).strip("_")
	return text[:60]


class ServiceChargeType(Document):
	"""Catalog entry for non-recurring Connection, Reconnection, Fine, and Surcharge concepts."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		allows_infraction_suspension: DF.Check
		charge_category: DF.Literal["Connection", "Reconnection", "Fine", "Surcharge"]
		charge_code: DF.Data
		charge_name: DF.Data
		description: DF.SmallText | None
		is_active: DF.Check
		is_native_concept: DF.Check
	# end: auto-generated types

	def before_validate(self) -> None:
		self.charge_name = " ".join((self.charge_name or "").split())
		if not self.charge_code and self.charge_name:
			self.charge_code = _normalize_code(self.charge_name)
		else:
			self.charge_code = _normalize_code(self.charge_code)

	def validate(self) -> None:
		if not self.charge_name:
			frappe.throw(_("Charge Name is required."))
		if not self.charge_code:
			frappe.throw(_("Charge Code is required."))
		if self.charge_category not in CHARGE_CATEGORIES:
			frappe.throw(
				_("Charge Category must be one of: {0}.").format(", ".join(CHARGE_CATEGORIES))
			)

		self._validate_uniqueness()
		self._validate_native_invariants()
		self._validate_category_rules()

	def _validate_uniqueness(self) -> None:
		dup_name = frappe.db.sql(
			"""
			SELECT name FROM `tabService Charge Type`
			WHERE LOWER(TRIM(charge_name)) = LOWER(%s) AND name != %s
			LIMIT 1
			""",
			(self.charge_name, self.name or ""),
		)
		if dup_name:
			frappe.throw(
				_("A Service Charge Type named '{0}' already exists ({1}).").format(
					self.charge_name, dup_name[0][0]
				)
			)

		dup_code = frappe.db.sql(
			"""
			SELECT name FROM `tabService Charge Type`
			WHERE LOWER(TRIM(charge_code)) = LOWER(%s) AND name != %s
			LIMIT 1
			""",
			(self.charge_code, self.name or ""),
		)
		if dup_code:
			frappe.throw(
				_("Charge Code '{0}' is already used by Service Charge Type {1}.").format(
					self.charge_code, dup_code[0][0]
				)
			)

	def _validate_native_invariants(self) -> None:
		previous = None
		if not self.is_new():
			previous = frappe.db.get_value(
				"Service Charge Type",
				self.name,
				["charge_category", "surcharge_mode", "is_native_concept", "is_active"],
				as_dict=True,
			)
			if previous and previous.charge_category != self.charge_category:
				if cint(previous.is_native_concept):
					frappe.throw(_("Cannot change Charge Category of a native Service Charge Type."))
				if self._has_dependents():
					frappe.throw(
						_("Cannot change Charge Category after rates or charges already reference this concept.")
					)
			if previous and previous.charge_category == "Surcharge" and previous.surcharge_mode != self.surcharge_mode:
				if cint(previous.is_native_concept):
					frappe.throw(_("Cannot change Surcharge Mode of a native Service Charge Type."))
				if self._has_dependents():
					frappe.throw(
						_("Cannot change Surcharge Mode after rates or charges already reference this concept.")
					)

		if self.charge_category in NATIVE_CHARGE_CATEGORIES:
			existing_same = frappe.db.get_value(
				"Service Charge Type",
				{"charge_category": self.charge_category, "name": ["!=", self.name or ""]},
				"name",
			)
			if existing_same:
				frappe.throw(
					_("Only one Service Charge Type is allowed for native category '{0}' ({1}).").format(
						_(self.charge_category), existing_same
					)
				)
			self.is_native_concept = 1
			if not cint(self.is_active):
				frappe.throw(
					_("Native Service Charge Type '{0}' cannot be deactivated.").format(self.charge_name)
				)
		elif (
			self.charge_category == "Surcharge"
			and self.surcharge_mode == "Automatic Late Payment"
			and (
				self.flags.get("_ensuring_native_charge_type")
				or (previous and cint(previous.is_native_concept))
			)
		):
			self.is_native_concept = 1
			if not cint(self.is_active):
				frappe.throw(
					_("Native Service Charge Type '{0}' cannot be deactivated.").format(self.charge_name)
				)
		else:
			if previous and cint(previous.is_native_concept):
				frappe.throw(_("Native concepts cannot be reclassified as non-native."))
			self.is_native_concept = 0

	def _validate_category_rules(self) -> None:
		if self.charge_category != "Fine":
			if cint(self.allows_infraction_suspension):
				frappe.throw(
					_("Allows Infraction Suspension is only permitted for Service Charge Types in category 'Fine'.")
				)
			self.allows_infraction_suspension = 0

		if self.charge_category == "Surcharge":
			if not self.surcharge_mode:
				self.surcharge_mode = "Manual"
			if self.surcharge_mode not in SURCHARGE_MODES:
				frappe.throw(
					_("Surcharge Mode must be one of: {0}.").format(", ".join(SURCHARGE_MODES))
				)
		else:
			self.surcharge_mode = ""

	def _has_dependents(self) -> bool:
		return bool(
			frappe.db.exists("Service Charge Rate", {"charge_type": self.name})
			or frappe.db.exists("Service Charge", {"charge_type": self.name})
			or frappe.db.exists("Connection Bill", {"charge_type": self.name})
			or frappe.db.exists("Service Status Cycle", {"reconnection_charge_type": self.name})
		)

	def on_trash(self) -> None:
		if cint(self.is_native_concept) or self.charge_category in NATIVE_CHARGE_CATEGORIES:
			frappe.throw(_("Native Service Charge Type '{0}' cannot be deleted.").format(self.charge_name))
		if self._has_dependents():
			frappe.throw(
				_("Cannot delete Service Charge Type '{0}' because rates or charges reference it.").format(
					self.charge_name
				)
			)

	def before_rename(self, olddn, newdn, merge=False) -> None:
		if cint(self.is_native_concept):
			frappe.throw(_("Native Service Charge Types cannot be renamed."))


def ensure_native_charge_types() -> dict[str, str]:
	"""Idempotently ensure the unique native Connection and Reconnection charge types exist."""
	if not frappe.db.exists("DocType", "Service Charge Type"):
		return {}

	names: dict[str, str] = {}
	for category, defaults in NATIVE_CONCEPT_DEFAULTS.items():
		existing = frappe.db.get_value(
			"Service Charge Type",
			{"charge_category": category},
			["name", "is_active", "is_native_concept"],
			as_dict=True,
		)
		if existing:
			updates = {}
			if not cint(existing.is_active):
				updates["is_active"] = 1
			if not cint(existing.is_native_concept):
				updates["is_native_concept"] = 1
			if updates:
				frappe.db.set_value("Service Charge Type", existing.name, updates, update_modified=False)
			names[category] = existing.name
			continue

		doc = frappe.get_doc({"doctype": "Service Charge Type", **defaults})
		doc.insert(ignore_permissions=True)
		names[category] = doc.name

	existing_late = frappe.db.get_value(
		"Service Charge Type",
		{
			"charge_category": "Surcharge",
			"surcharge_mode": "Automatic Late Payment",
			"charge_code": NATIVE_LATE_PAYMENT_SURCHARGE_DEFAULTS["charge_code"],
		},
		["name", "is_active", "is_native_concept"],
		as_dict=True,
	)
	if existing_late:
		updates = {}
		if not cint(existing_late.is_active):
			updates["is_active"] = 1
		if not cint(existing_late.is_native_concept):
			updates["is_native_concept"] = 1
		if updates:
			frappe.db.set_value("Service Charge Type", existing_late.name, updates, update_modified=False)
		names["Late Payment Surcharge"] = existing_late.name
	else:
		doc = frappe.get_doc({"doctype": "Service Charge Type", **NATIVE_LATE_PAYMENT_SURCHARGE_DEFAULTS})
		doc.flags._ensuring_native_charge_type = True
		doc.insert(ignore_permissions=True)
		names["Late Payment Surcharge"] = doc.name

	return names


def get_native_charge_type(category: str) -> str:
	"""Return the unique active native Service Charge Type name for Connection or Reconnection."""
	if category not in NATIVE_CHARGE_CATEGORIES:
		frappe.throw(_("Category '{0}' is not a native charge category.").format(category))
	name = frappe.db.get_value(
		"Service Charge Type",
		{"charge_category": category, "is_native_concept": 1, "is_active": 1},
		"name",
	)
	if not name:
		ensured = ensure_native_charge_types()
		name = ensured.get(category)
	if not name:
		frappe.throw(_("Native Service Charge Type for '{0}' is missing.").format(_(category)))
	return str(name)

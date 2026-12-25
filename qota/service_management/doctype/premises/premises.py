# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Premises master enforcing normalized (sector, block, house_number) uniqueness."""

import re

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from qota.common.transactions import block_document_rename


_LOCATION_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9\-\/]*$")


def normalize_location_component(value: str | int | None, label: str) -> str:
	"""Normalize and validate a location identifier (integer or clean alphanumeric code)."""
	cleaned = " ".join(str(value or "").strip().split()).upper()
	if not cleaned:
		frappe.throw(_("{0} is required.").format(_(label)))

	if cleaned.isdigit():
		return str(int(cleaned))

	if not _LOCATION_PATTERN.fullmatch(cleaned):
		frappe.throw(
			_("{0} must contain only alphanumeric characters, hyphens, or slashes.").format(_(label))
		)
	return cleaned


class Premises(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		address_reference: DF.SmallText | None
		block: DF.Data
		house_number: DF.Data
		sector: DF.Data
		status: DF.Literal["Active", "Inactive"]
	# end: auto-generated types

	def validate(self):
		self.normalize_location_fields()
		self.validate_unique_location()

		if not self.is_new():
			self.check_immutable_fields()
			self.validate_status_change()

	def normalize_location_fields(self):
		for fieldname, label in (
			("sector", "Sector"),
			("block", "Block"),
			("house_number", "House Number"),
		):
			self.set(fieldname, normalize_location_component(self.get(fieldname), label))

	def validate_unique_location(self):
		"""Prevent duplicate physical locations across normalized (sector, block, house_number)."""
		existing = frappe.db.sql(
			"""
			SELECT name
			FROM `tabPremises`
			WHERE LOWER(TRIM(sector)) = LOWER(%s)
			  AND LOWER(TRIM(block)) = LOWER(%s)
			  AND LOWER(TRIM(house_number)) = LOWER(%s)
			  AND name != %s
			LIMIT 1
			""",
			(self.sector, self.block, self.house_number, self.name or ""),
		)
		if existing:
			frappe.throw(
				_("Location (Sector {0}, Block {1}, House {2}) is already registered under ID {3}.").format(
					self.sector, self.block, self.house_number, existing[0][0]
				)
			)

	def check_immutable_fields(self):
		"""Block changes to permanent location fields after the initial save."""
		db_doc = frappe.get_doc("Premises", self.name)
		for field in ("sector", "block", "house_number"):
			old_norm = normalize_location_component(db_doc.get(field), self.meta.get_label(field))
			if self.get(field) != old_norm:
				frappe.throw(
					_("Field '{0}' is permanent and cannot be changed.").format(
						self.meta.get_label(field)
					)
				)

	def validate_status_change(self):
		if self.status == "Inactive":
			occupied_by = frappe.db.get_value(
				"Service Contract",
				{
					"premises": self.name,
					"docstatus": 1,
					"status": ["not in", ["Closed", "Cancelled"]],
				},
				"name",
			)
			if occupied_by:
				frappe.throw(
					_("Cannot deactivate Premises {0} while active contract {1} exists.").format(
						self.name, occupied_by
					)
				)

	def before_rename(self, old, new, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def on_trash(self):
		if frappe.db.exists("Service Contract", {"premises": self.name}):
			frappe.throw(
				_("Cannot delete Premises {0} because Service Contract records reference it.").format(
					self.name
				)
			)


@frappe.whitelist(methods=["GET", "POST"])
@frappe.validate_and_sanitize_search_inputs
def premises_search(doctype, txt, searchfield, start, page_len, filters):
	"""Return permitted Premises matching search text using parameterized SQL."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	frappe.has_permission("Premises", "read", throw=True)

	if isinstance(filters, str):
		filters = frappe.parse_json(filters)
	filters = filters or {}

	params = {
		"docstatus": cint(filters.get("docstatus", 0)),
		"status": str(filters.get("status", "Active")),
		"search": f"%{txt or ''}%",
		"start": cint(start),
		"page_len": max(1, min(cint(page_len or 20), 100)),
	}

	availability_clause = ""
	if cint(filters.get("available_for_contract")):
		availability_clause = """
			AND NOT EXISTS (
				SELECT 1
				FROM `tabService Contract` sc
				WHERE sc.premises = p.name
				  AND sc.docstatus = 1
				  AND sc.status NOT IN ('Closed', 'Cancelled')
			)
		"""

	query = f"""
		SELECT
			p.name,
			CONCAT('S: ', COALESCE(p.sector, ''), ' | B: ', COALESCE(p.block, ''), ' | C: ', COALESCE(p.house_number, '')) AS location
		FROM `tabPremises` p
		WHERE p.docstatus = %(docstatus)s
		  AND p.status = %(status)s
		  {availability_clause}
		  AND (
			p.name LIKE %(search)s
			OR p.sector LIKE %(search)s
			OR p.block LIKE %(search)s
			OR p.house_number LIKE %(search)s
			OR CONCAT(COALESCE(p.sector, ''), ' ', COALESCE(p.block, ''), ' ', COALESCE(p.house_number, '')) LIKE %(search)s
		  )
		ORDER BY p.name ASC
		LIMIT %(start)s, %(page_len)s
	"""
	return frappe.db.sql(query, params)

# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Operational enrollment of native Frappe Users as cash collection operators."""

from __future__ import annotations

from collections.abc import Iterable

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from qota.common.transactions import block_document_rename

_OPEN_POINT_WRITE_AUTH = object()


def lock_collection_users(names: Iterable[str] | None = None) -> list[str]:
	"""Lock Collection User header rows in ascending name order (`L9`)."""
	if names is None:
		return list(
			frappe.db.get_values(
				"Collection User",
				filters={},
				fieldname="name",
				order_by="name asc",
				for_update=True,
				pluck=True,
			)
			or ()
		)
	unique_names = sorted({str(name).strip() for name in names if name and str(name).strip()})
	if not unique_names:
		return []
	return list(
		frappe.db.get_values(
			"Collection User",
			filters={"name": ("in", unique_names)},
			fieldname="name",
			order_by="name asc",
			for_update=True,
			pluck=True,
		)
		or ()
	)


class CollectionUser(Document):
	def before_rename(self, *args, **kwargs):
		block_document_rename(self)

	def db_set(self, fieldname, value=None, *args, **kwargs):
		values = fieldname if isinstance(fieldname, dict) else {fieldname: value}
		if "open_collection_point" in values and self.flags.get("_open_point_auth") is not _OPEN_POINT_WRITE_AUTH:
			frappe.throw(
				_("Open Collection Point is maintained exclusively by Cash Session lifecycle operations."),
				frappe.PermissionError,
			)
		return super().db_set(fieldname, value, *args, **kwargs)

	def load_from_db(self):
		if self.flags.for_update and self.name:
			lock_collection_users([self.name])
		return super().load_from_db()

	def check_if_latest(self):
		if not self.is_new():
			lock_collection_users([self.name])
		return super().check_if_latest()

	def validate(self) -> None:
		self.user = (self.user or "").strip()
		if not self.user or self.user == "Guest":
			frappe.throw(_("A valid authenticated User is required."))

		user_row = frappe.db.get_value("User", self.user, ["name", "enabled"], as_dict=True)
		if not user_row:
			frappe.throw(_("User {0} does not exist.").format(self.user))
		if cint(self.enabled) and not cint(user_row["enabled"]):
			frappe.throw(_("Cannot enable Collection User because User {0} is disabled.").format(self.user))

		if self.is_new():
			self.open_collection_point = None
		else:
			lock_collection_users([self.name])
			previous = frappe.db.get_value(
				self.doctype, self.name, ["user", "open_collection_point"], as_dict=True, for_update=True
			)
			self.open_collection_point = previous.open_collection_point
			if previous.user != self.user:
				frappe.throw(_("User cannot be changed after Collection User creation."))
			if not cint(self.enabled):
				self.run_method("validate_disable")

	def on_trash(self) -> None:
		lock_collection_users([self.name])


def get_collection_user_for_user(
	user: str | None = None,
	require_enabled: bool = True,
	for_update: bool = False,
) -> dict:
	"""Resolve the Collection User record for a Frappe User, optionally locking under L9."""
	resolved_user = (user or getattr(frappe.session, "user", None) or "").strip()
	if not resolved_user or resolved_user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)

	cu_name = frappe.db.get_value(
		"Collection User", {"user": resolved_user}, "name", for_update=for_update
	)
	if not cu_name:
		frappe.throw(
			_("User {0} is not configured as a Collection User.").format(resolved_user),
			frappe.PermissionError,
		)
	if for_update:
		lock_collection_users([cu_name])
	row = frappe.db.get_value(
		"Collection User",
		cu_name,
		["name", "user", "enabled", "open_collection_point"],
		as_dict=True,
		for_update=for_update,
	)
	if not row:
		frappe.throw(
			_("User {0} is not configured as a Collection User.").format(resolved_user),
			frappe.PermissionError,
		)
	if require_enabled:
		if not cint(row["enabled"]):
			frappe.throw(
				_("Collection User {0} is disabled.").format(row["name"]),
				frappe.PermissionError,
			)
		if not cint(frappe.db.get_value("User", resolved_user, "enabled", for_update=for_update) or 0):
			frappe.throw(
				_("User {0} is disabled.").format(resolved_user),
				frappe.PermissionError,
			)
	return row


def set_open_collection_point(
	collection_user_name: str,
	point_name: str | None,
	*,
	expected_current: str | None = None,
) -> None:
	"""Owner operation updating Collection User.open_collection_point under L8 row lock."""
	cu_name = (collection_user_name or "").strip()
	if not cu_name:
		frappe.throw(_("Collection User is required."))
	lock_collection_users([cu_name])
	current = frappe.db.get_value("Collection User", cu_name, "open_collection_point", for_update=True)
	if expected_current is not None and (current or None) != (expected_current or None):
		frappe.throw(
			_("Collection User {0} open point state changed concurrently (expected {1}, found {2}).").format(
				cu_name, expected_current or _("None"), current or _("None")
			)
		)
	frappe.db.set_value(
		"Collection User",
		cu_name,
		"open_collection_point",
		(point_name or "").strip() or None,
		update_modified=False,
	)

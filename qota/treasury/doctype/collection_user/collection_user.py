# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Operational enrollment of native Frappe Users as cash collection operators."""

from __future__ import annotations

from collections.abc import Iterable

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint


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
				self._assert_no_open_cash_session()

	def _assert_no_open_cash_session(self) -> None:
		if not frappe.db.exists("DocType", "Cash Session"):
			return
		rows = frappe.db.sql(
			"""
			SELECT name
			FROM `tabCash Session`
			WHERE collection_user = %s
				AND docstatus = 1
				AND status = 'Open'
			LIMIT 1
			FOR UPDATE
			""",
			(self.name,),
		)
		if rows:
			frappe.throw(
				_("Cannot disable Collection User {0} while Cash Session {1} is Open.").format(
					self.name, rows[0][0]
				)
			)

	def on_trash(self) -> None:
		lock_collection_users([self.name])
		if frappe.db.exists("DocType", "Collection Point Assignment"):
			assigned = frappe.db.sql(
				"""
				SELECT parent
				FROM `tabCollection Point Assignment`
				WHERE collection_user = %s
					AND parenttype = 'Collection Point'
					AND parentfield = 'assigned_users'
				LIMIT 1 LOCK IN SHARE MODE
				""",
				(self.name,),
			)
			if assigned:
				frappe.throw(
					_("Cannot delete Collection User {0} because it is assigned to Collection Point {1}.").format(
						self.name, assigned[0][0]
					)
				)
		if frappe.db.exists("DocType", "Cash Session"):
			sessions = frappe.db.sql(
				"SELECT name FROM `tabCash Session` WHERE collection_user = %s LIMIT 1 LOCK IN SHARE MODE",
				(self.name,),
			)
			if sessions:
				frappe.throw(
					_("Cannot delete Collection User {0} because it is referenced by Cash Session {1}.").format(
						self.name, sessions[0][0]
					)
				)
		if frappe.db.exists("DocType", "Treasury Reconciliation Item"):
			items = frappe.db.sql(
				"SELECT name FROM `tabTreasury Reconciliation Item` WHERE collection_user = %s LIMIT 1 LOCK IN SHARE MODE",
				(self.name,),
			)
			if items:
				frappe.throw(
					_(
						"Cannot delete Collection User {0} because it is referenced by Treasury Reconciliation Item {1}."
					).format(self.name, items[0][0])
				)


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

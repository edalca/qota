# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Physical cash collection points with direct custody and access controls."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from qota.treasury.doctype.collection_user.collection_user import get_collection_user_for_user
from qota.treasury.locks import lock_collection_points, lock_collection_users
from qota.treasury.naming import next_treasury_document_name

ALLOWED_ACCESS_MODES: tuple[str, ...] = ("Open Access", "Restricted Access")


class CollectionPoint(Document):
	def get_valid_dict(self, *args, **kwargs):
		values = super().get_valid_dict(*args, **kwargs)
		# Only the ledger writer maintains this transactionally derived state.
		values.pop("ledger_head", None)
		return values

	def db_set(self, fieldname, *args, **kwargs):
		if "ledger_head" in (fieldname if isinstance(fieldname, dict) else (fieldname,)):
			frappe.throw(_("The Treasury ledger head is maintained by Treasury operations."), frappe.PermissionError)
		return super().db_set(fieldname, *args, **kwargs)

	def autoname(self) -> None:
		self.name = next_treasury_document_name(self)

	def check_if_latest(self):
		if not self.is_new():
			previous = frappe.db.get_values(
				"Collection Point Assignment",
				{"parent": self.name, "parenttype": self.doctype, "parentfield": "assigned_users"},
				"collection_user",
				pluck=True,
			)
			assigned = [row.collection_user for row in self.assigned_users]
			lock_collection_users([*previous, *assigned])
			lock_collection_points([self.name])
		return super().check_if_latest()

	def validate(self) -> None:
		self.point_name = (self.point_name or "").strip()
		if not self.point_name:
			frappe.throw(_("Point Name is required."))
		if self.access_mode not in ALLOWED_ACCESS_MODES:
			frappe.throw(_("Access Mode must be Open Access or Restricted Access."))

		new_assigned: list[str] = []
		seen: set[str] = set()
		for row in self.assigned_users or []:
			cu = (row.collection_user or "").strip()
			if not cu:
				frappe.throw(_("Assigned Collection User is required."))
			if cu in seen:
				frappe.throw(_("Duplicate Collection User {0} in Assigned Users.").format(cu))
			seen.add(cu)
			new_assigned.append(cu)

		if self.access_mode == "Open Access" and new_assigned:
			frappe.throw(
				_("Assigned Users cannot be configured on an Open Access Collection Point. Clear Assigned Users first.")
			)

		if self.is_new():
			lock_collection_users(new_assigned)
		for cu in new_assigned:
			if not frappe.db.get_value("Collection User", cu, "name", for_update=True):
				frappe.throw(_("Collection User {0} does not exist.").format(cu))

		if self.access_mode == "Restricted Access" and new_assigned:
			self._validate_single_restricted_point_per_operator(new_assigned)

		if not self.is_new():
			self._validate_against_open_session(new_assigned)

	def _validate_single_restricted_point_per_operator(self, assigned_users: list[str]) -> None:
		placeholders = ", ".join(["%s"] * len(assigned_users))
		params: list[str] = list(assigned_users)
		exclude_clause = ""
		if not self.is_new() and self.name:
			exclude_clause = "AND cpa.parent != %s"
			params.append(self.name)
		conflicts = frappe.db.sql(
			f"""
			SELECT cpa.collection_user, cpa.parent AS collection_point
			FROM `tabCollection Point Assignment` cpa
			WHERE cpa.parenttype = 'Collection Point'
				AND cpa.parentfield = 'assigned_users'
				AND cpa.collection_user IN ({placeholders})
				{exclude_clause}
			ORDER BY cpa.collection_user ASC, cpa.parent ASC
			LIMIT 1 LOCK IN SHARE MODE
			""",
			tuple(params),
			as_dict=True,
		)
		if conflicts:
			conflict = conflicts[0]
			frappe.throw(
				_(
					"Collection User {0} is already assigned to Restricted Access Collection Point {1}."
				).format(conflict["collection_user"], conflict["collection_point"])
			)

	def _validate_against_open_session(self, new_assigned: list[str]) -> None:
		if not frappe.db.exists("DocType", "Cash Session"):
			return
		open_sessions = frappe.db.sql(
			"""
			SELECT name, collection_user
			FROM `tabCash Session`
			WHERE collection_point = %s
				AND docstatus = 1
				AND status = 'Open'
			LIMIT 1
			FOR UPDATE
			""",
			(self.name,),
			as_dict=True,
		)
		if not open_sessions:
			return
		session = open_sessions[0]
		if not cint(self.enabled):
			frappe.throw(
				_("Cannot disable Collection Point {0} while Cash Session {1} is Open.").format(
					self.name, session["name"]
				)
			)
		if self.access_mode == "Restricted Access" and session["collection_user"] not in new_assigned:
			frappe.throw(
				_(
					"Cannot remove access for Collection User {0} while Cash Session {1} is Open on Collection Point {2}."
				).format(session["collection_user"], session["name"], self.name)
			)

	def on_trash(self) -> None:
		lock_collection_points([self.name])
		if frappe.db.exists("DocType", "Treasury Opening Balance"):
			rows = frappe.db.sql(
				"""
				SELECT name
				FROM `tabTreasury Opening Balance`
				WHERE target_type = 'Collection Point' AND target_name = %s
				LIMIT 1 LOCK IN SHARE MODE
				""",
				(self.name,),
			)
			if rows:
				frappe.throw(
					_(
						"Cannot delete Collection Point {0} because it is referenced by Treasury Opening Balance {1}."
					).format(self.name, rows[0][0])
				)
		if frappe.db.exists("DocType", "Treasury Ledger Entry"):
			rows = frappe.db.sql(
				"""
				SELECT name
				FROM `tabTreasury Ledger Entry`
				WHERE container_type = 'Collection Point' AND container_name = %s
				LIMIT 1 LOCK IN SHARE MODE
				""",
				(self.name,),
			)
			if rows:
				frappe.throw(
					_(
						"Cannot delete Collection Point {0} because it is referenced by Treasury Ledger Entry {1}."
					).format(self.name, rows[0][0])
				)
		if frappe.db.exists("DocType", "Cash Session"):
			rows = frappe.db.sql(
				"SELECT name FROM `tabCash Session` WHERE collection_point = %s LIMIT 1 LOCK IN SHARE MODE",
				(self.name,),
			)
			if rows:
				frappe.throw(
					_(
						"Cannot delete Collection Point {0} because it is referenced by Cash Session {1}."
					).format(self.name, rows[0][0])
				)
		if frappe.db.exists("DocType", "Treasury Reconciliation Item"):
			rows = frappe.db.sql(
				"""
				SELECT name
				FROM `tabTreasury Reconciliation Item`
				WHERE container_type = 'Collection Point' AND container_name = %s
				LIMIT 1 LOCK IN SHARE MODE
				""",
				(self.name,),
			) or frappe.db.sql(
				"SELECT name FROM `tabTreasury Reconciliation Item` WHERE collection_point = %s LIMIT 1 LOCK IN SHARE MODE",
				(self.name,),
			)
			if rows:
				frappe.throw(
					_(
						"Cannot delete Collection Point {0} because it is referenced by Treasury Reconciliation Item {1}."
					).format(self.name, rows[0][0])
				)


def lock_and_validate_point_access(
	point_name: str,
	user: str | None = None,
	expected_collection_user: str | None = None,
) -> tuple[dict, dict]:
	"""Lock Collection User and Collection Point in canonical order and verify operational access."""
	point_name = (point_name or "").strip()
	if not point_name:
		frappe.throw(_("Collection Point is required."))

	cu_row = get_collection_user_for_user(user=user, require_enabled=True, for_update=True)
	if expected_collection_user and cu_row["name"] != expected_collection_user:
		frappe.throw(
			_("Collection User {0} does not match the authenticated operator ({1}).").format(
				expected_collection_user, cu_row["name"]
			),
			frappe.PermissionError,
		)

	lock_collection_points([point_name])
	cp_row = frappe.db.get_value(
		"Collection Point",
		point_name,
		["name", "point_name", "enabled", "access_mode"],
		as_dict=True,
		for_update=True,
	)
	if not cp_row:
		frappe.throw(_("Collection Point {0} does not exist.").format(point_name))
	if not cint(cp_row["enabled"]):
		frappe.throw(_("Collection Point {0} is disabled.").format(point_name))

	if cp_row["access_mode"] == "Restricted Access":
		assigned = frappe.db.sql(
			"""
			SELECT name
			FROM `tabCollection Point Assignment`
			WHERE parent = %s
				AND parenttype = 'Collection Point'
				AND parentfield = 'assigned_users'
				AND collection_user = %s
			LIMIT 1 LOCK IN SHARE MODE
			""",
			(point_name, cu_row["name"]),
		)
		if not assigned:
			frappe.throw(
				_(
					"Collection User {0} is not assigned to Restricted Access Collection Point {1}."
				).format(cu_row["name"], point_name),
				frappe.PermissionError,
			)

	return cu_row, cp_row

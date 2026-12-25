# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Physical cash collection points with direct custody, immutable identity, and access controls."""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import cint

from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.collections.doctype.collection_user.collection_user import (
	get_collection_user_for_user,
	lock_collection_users,
)
from qota.common.money import to_decimal
from qota.common.transactions import DocumentWithProtectedChildren, block_document_rename, validate_child_row_provenance

ALLOWED_ACCESS_MODES: tuple[str, ...] = ("Open Access", "Restricted Access")
_LEDGER_HEAD_AUTH = object()


def lock_collection_points(names: Iterable[str] | None = None) -> list[str]:
	"""Lock Collection Point header rows in ascending name order (`L10`)."""
	if names is None:
		return list(
			frappe.db.get_values(
				"Collection Point",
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
			"Collection Point",
			filters={"name": ("in", unique_names)},
			fieldname="name",
			order_by="name asc",
			for_update=True,
			pluck=True,
		)
		or ()
	)


def _normalize_location(value: str | None) -> str | None:
	cleaned = (value or "").strip()
	return cleaned or None


class CollectionPoint(DocumentWithProtectedChildren):
	def get_valid_dict(self, *args, **kwargs):
		values = super().get_valid_dict(*args, **kwargs)
		# Only the ledger writer maintains this transactionally derived state.
		values.pop("ledger_head", None)
		return values

	def db_update(self):
		self._validate_identity_immutability(self.point_name, self.location)
		return super().db_update()

	def db_set(self, fieldname, value=None, *args, **kwargs):
		values = fieldname if isinstance(fieldname, dict) else {fieldname: value}
		if "ledger_head" in values and self.flags.get("_ledger_head_auth") is not _LEDGER_HEAD_AUTH:
			frappe.throw(
				_("The Treasury ledger head is maintained by Treasury operations."),
				frappe.PermissionError,
			)
		if "point_name" in values or "location" in values:
			self._validate_identity_immutability(
				values.get("point_name", self.point_name),
				values.get("location", self.location),
			)
		return super().db_set(fieldname, value, *args, **kwargs)

	def before_rename(self, *args, **kwargs):
		block_document_rename(self)

	def before_insert(self):
		lock_collection_users([row.collection_user for row in self.assigned_users if row.collection_user])

	def _stored_assignment_users(self):
		return frappe.db.get_values(
			"Collection Point Assignment",
			{"parent": self.name, "parenttype": self.doctype, "parentfield": "assigned_users"},
			"collection_user",
			pluck=True,
		)

	def load_from_db(self):
		if self.flags.for_update:
			# Native REST locks the current row before applying its request values.
			request = getattr(frappe.local, "request", None)
			requested = (frappe.form_dict or {}).get("assigned_users", []) if request else []
			requested = frappe.parse_json(requested) if isinstance(requested, str) else requested
			users = [row.get("collection_user") for row in (requested or []) if isinstance(row, dict)]
			lock_collection_users([*self._stored_assignment_users(), *users])
		return super().load_from_db()

	def check_if_latest(self):
		if not self.is_new():
			previous = self._stored_assignment_users()
			assigned = [row.collection_user for row in self.assigned_users]
			lock_collection_users([*previous, *assigned])
			lock_collection_points([self.name])
			current = frappe.db.get_values(
				"Collection Point Assignment", {"parent": self.name, "parenttype": self.doctype, "parentfield": "assigned_users"},
				"collection_user", pluck=True, for_update=True,
			)
			if set(current) != set(previous):
				frappe.throw(_("Execution capability source state has changed."))
		return super().check_if_latest()

	def validate(self) -> None:
		self.point_name = (self.point_name or "").strip()
		self.location = _normalize_location(self.location)
		if not self.point_name:
			frappe.throw(_("Point Name is required."))
		if self.access_mode not in ALLOWED_ACCESS_MODES:
			frappe.throw(_("Access Mode must be Open Access or Restricted Access."))

		self._validate_fund_advance_policy()
		validate_child_row_provenance(self, "assigned_users", "Collection Point Assignment", frozen=False)

		if not self.is_new():
			self._validate_identity_immutability(self.point_name, self.location)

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
			self.run_method("validate_point_state", new_assigned=new_assigned)

	def _validate_fund_advance_policy(self) -> None:
		limit = Decimal(str(self.fund_advance_limit or 0))
		if not limit.is_finite() or limit < 0:
			frappe.throw(_("The outstanding fund advance limit must be zero or greater."))
		quantum, _prec = get_currency_quantum(current=True)
		self.fund_advance_limit = float(to_decimal(limit, quantum))
		if cint(self.allow_fund_advances) and Decimal(str(self.fund_advance_limit)) <= 0:
			frappe.throw(_("Set a positive outstanding limit to allow fund advances."))

	def _validate_identity_immutability(self, requested_name: str | None, requested_location: str | None) -> None:
		previous = frappe.db.get_value(
			"Collection Point",
			self.name,
			["point_name", "location"],
			as_dict=True,
			for_update=True,
		)
		if not previous:
			frappe.throw(_("Collection Point {0} does not exist.").format(self.name))
		if (requested_name or "").strip() != (previous.point_name or "").strip():
			frappe.throw(_("Point Name cannot be modified after the Collection Point is saved."))
		if _normalize_location(requested_location) != _normalize_location(previous.location):
			frappe.throw(_("Location cannot be modified after the Collection Point is saved."))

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

	def on_trash(self) -> None:
		lock_collection_points([self.name])


def get_operator_accessible_points(collection_user_name: str, *, user: str) -> list[dict]:
	"""Return enabled Collection Points readable and assigned (when Restricted Access) to the operator."""
	points = frappe.db.get_all(
		"Collection Point",
		filters={"enabled": 1},
		fields=["name", "point_name", "location", "access_mode"],
		order_by="name asc",
	)
	accessible: list[dict] = []
	for pt in points:
		if not frappe.has_permission("Collection Point", "read", doc=pt["name"], user=user):
			continue
		if pt["access_mode"] == "Restricted Access":
			assigned = frappe.db.exists(
				"Collection Point Assignment",
				{
					"parent": pt["name"],
					"parenttype": "Collection Point",
					"parentfield": "assigned_users",
					"collection_user": collection_user_name,
				},
			)
			if not assigned:
				continue
		accessible.append(pt)
	return accessible


def on_collection_user_trash(doc, method=None) -> None:
	"""Veto deleting a Collection User assigned to any Collection Point."""
	assigned = frappe.db.sql(
		"""
		SELECT parent
		FROM `tabCollection Point Assignment`
		WHERE collection_user = %s
			AND parenttype = 'Collection Point'
			AND parentfield = 'assigned_users'
		LIMIT 1 LOCK IN SHARE MODE
		""",
		(doc.name,),
	)
	if assigned:
		frappe.throw(
			_("Cannot delete Collection User {0} because it is assigned to Collection Point {1}.").format(
				doc.name, assigned[0][0]
			)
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

	resolved_user = (user or getattr(frappe.session, "user", None) or "").strip()
	frappe.has_permission("Collection Point", "read", doc=point_name, user=resolved_user or None, throw=True)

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
		["name", "point_name", "location", "enabled", "access_mode"],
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


def advance_ledger_head(
	point_name: str,
	expected_prev_head: str | None,
	new_head: str,
) -> None:
	"""Owner CAS operation advancing Collection Point.ledger_head under L9 row lock."""
	clean_point = (point_name or "").strip()
	clean_entry = (new_head or "").strip()
	clean_prev = (expected_prev_head or "").strip()
	if not clean_point or not clean_entry:
		frappe.throw(_("Collection Point and Treasury Ledger Entry are required."))
	lock_collection_points([clean_point])
	current = (frappe.db.get_value("Collection Point", clean_point, "ledger_head", for_update=True) or "").strip()
	if current == clean_entry:
		return
	frappe.db.sql(
		"""
		UPDATE `tabCollection Point`
		SET ledger_head = %s
		WHERE name = %s
		  AND COALESCE(ledger_head, '') = %s
		""",
		(clean_entry, clean_point, clean_prev),
	)
	if cint(frappe.db.sql("SELECT ROW_COUNT()")[0][0]) != 1:
		frappe.throw(
			_("Collection Point {0} ledger head changed concurrently (expected '{1}', found '{2}').").format(
				clean_point, clean_prev or _("None"), current or _("None")
			)
		)


@frappe.whitelist(methods=["POST"])
def update_collection_point_access_and_assignments(
	point_name: str,
	*,
	access_mode: str | None = None,
	assigned_users: list[str] | str | None = None,
	enabled: int | None = None,
) -> dict:
	"""Controlled owner operation updating Collection Point access mode, assignments, and enabled status
	under canonical L8 (Collection User) -> L9 (Collection Point) -> L10 (Cash Session) lock order.
	"""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	clean_point = (point_name or "").strip()
	if not clean_point:
		frappe.throw(_("Collection Point is required."))
	frappe.has_permission("Collection Point", "write", doc=clean_point, throw=True)

	parsed_users: list[str] | None = None
	if assigned_users is not None:
		if isinstance(assigned_users, str):
			parsed_users = frappe.parse_json(assigned_users) or []
		else:
			parsed_users = list(assigned_users)
		parsed_users = [str(u).strip() for u in parsed_users if str(u).strip()]

	prev_users = list(
		frappe.db.get_values(
			"Collection Point Assignment",
			{"parent": clean_point, "parenttype": "Collection Point", "parentfield": "assigned_users"},
			"collection_user",
			pluck=True,
		)
		or ()
	)
	lock_collection_users([*prev_users, *(parsed_users or [])])
	lock_collection_points([clean_point])
	doc = frappe.get_doc("Collection Point", clean_point, for_update=True)
	doc.check_permission("write")

	if access_mode is not None:
		doc.access_mode = access_mode
	if enabled is not None:
		doc.enabled = cint(enabled)
	if parsed_users is not None:
		doc.set("assigned_users", [{"collection_user": cu} for cu in parsed_users])
	elif doc.access_mode == "Open Access":
		doc.set("assigned_users", [])

	doc.save()
	return doc.as_dict()


def has_operational_collection_point_ready() -> bool:
	"""Return True if at least one enabled Collection Point has an enabled Collection User ready."""
	ready_open_point = frappe.db.sql(
		"""
		SELECT cp.name
		FROM `tabCollection Point` cp
		WHERE cp.enabled = 1
			AND cp.access_mode = 'Open Access'
			AND EXISTS (
				SELECT 1
				FROM `tabCollection User` cu
				INNER JOIN `tabUser` u ON u.name = cu.user
				WHERE cu.enabled = 1 AND u.enabled = 1
				LOCK IN SHARE MODE
			)
		LIMIT 1 LOCK IN SHARE MODE
		"""
	)
	if ready_open_point:
		return True

	ready_restricted_point = frappe.db.sql(
		"""
		SELECT cp.name
		FROM `tabCollection Point` cp
		INNER JOIN `tabCollection Point Assignment` cpa
			ON cpa.parent = cp.name
			AND cpa.parenttype = 'Collection Point'
			AND cpa.parentfield = 'assigned_users'
		INNER JOIN `tabCollection User` cu ON cu.name = cpa.collection_user
		INNER JOIN `tabUser` u ON u.name = cu.user
		WHERE cp.enabled = 1
			AND cp.access_mode = 'Restricted Access'
			AND cu.enabled = 1
			AND u.enabled = 1
		LIMIT 1 LOCK IN SHARE MODE
		"""
	)
	return bool(ready_restricted_point)

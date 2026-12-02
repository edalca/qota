# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Role predicates, per-account capability checks, and document permission hooks for Treasury."""

from __future__ import annotations

import frappe
from frappe import _

ALL_ACCOUNT_CAPABILITIES: tuple[str, ...] = (
	"can_view",
	"can_initialize_balance",
	"can_register_income",
	"can_register_expense",
	"can_approve_expense",
	"can_send_transfer",
	"can_receive_transfer",
	"can_issue_advance",
	"can_settle_advance",
	"can_process_refund",
	"can_verify_payment",
	"can_reconcile",
)

ACTIVE_ACCOUNT_CAPABILITIES: tuple[str, ...] = (
	"can_view",
	"can_initialize_balance",
)

_ACTIVE_CAPABILITY_COLUMNS: dict[str, str] = {
	"can_view": "can_view",
	"can_initialize_balance": "can_initialize_balance",
}

TREASURY_SUPERVISOR_ROLES: frozenset[str] = frozenset({"System Manager", "Treasury Manager"})
SESSION_READ_ROLES: frozenset[str] = frozenset(
	{"System Manager", "Treasury Manager", "Treasury User", "Collections Manager", "Auditor"}
)
READ_PTYPES: frozenset[str] = frozenset({"read", "select", "print", "report", "export"})


def _resolve_user(user: str | None = None) -> str:
	resolved = (user or getattr(frappe.session, "user", None) or "Guest").strip()
	return resolved or "Guest"


def _is_guest(user: str | None) -> bool:
	return not user or user == "Guest"


def _get_user_roles(user: str | None = None) -> set[str]:
	resolved = _resolve_user(user)
	if _is_guest(resolved):
		return set()
	return set(frappe.get_roles(resolved))


def _resolve_doc_target(doctype: str, doc, fields: tuple[str, ...]):
	"""Normalize doc argument into (is_doctype_level, resolved_doc_or_none)."""
	if doc is None:
		return True, None
	if isinstance(doc, str):
		name = doc.strip()
		if not name:
			return False, None
		row = frappe.db.get_value(doctype, name, list(fields), as_dict=True)
		if not row:
			return False, None
		row.setdefault("name", name)
		return False, row
	return False, doc


def _doc_name(doc) -> str:
	if doc is None:
		return ""
	if isinstance(doc, str):
		return doc.strip()
	if hasattr(doc, "name") and doc.name:
		return str(doc.name).strip()
	if isinstance(doc, dict) and doc.get("name"):
		return str(doc.get("name")).strip()
	return ""


def _doc_str(doc, fieldname: str) -> str:
	if doc is None or isinstance(doc, str):
		return ""
	value = doc.get(fieldname) if hasattr(doc, "get") else getattr(doc, fieldname, None)
	return str(value).strip() if value else ""


def _doc_int(doc, fieldname: str) -> int:
	if doc is None or isinstance(doc, str):
		return 0
	value = doc.get(fieldname) if hasattr(doc, "get") else getattr(doc, fieldname, 0)
	return int(value or 0)


def is_treasury_supervisor(user: str | None = None) -> bool:
	"""Return True when the user holds a Treasury supervisory role."""
	resolved = _resolve_user(user)
	if _is_guest(resolved):
		return False
	if resolved == "Administrator":
		return True
	return bool(_get_user_roles(resolved) & TREASURY_SUPERVISOR_ROLES)


def is_auditor(user: str | None = None) -> bool:
	"""Return True when the user holds the Auditor role."""
	resolved = _resolve_user(user)
	if _is_guest(resolved):
		return False
	return "Auditor" in _get_user_roles(resolved)


def _has_account_capability_row(
	account: str,
	capability: str,
	user: str,
	for_update: bool = False,
) -> bool:
	col = _ACTIVE_CAPABILITY_COLUMNS.get(capability)
	if not col or not account or _is_guest(user):
		return False
	lock_clause = " FOR UPDATE" if for_update else ""
	rows = frappe.db.sql(
		f"""
		SELECT name
		FROM `tabTreasury Account Permission`
		WHERE parent = %s
			AND parenttype = 'Treasury Account'
			AND parentfield = 'account_permissions'
			AND user = %s
			AND `{col}` = 1
		LIMIT 1{lock_clause}
		""",
		(account, user),
	)
	return bool(rows)


def has_account_capability(account: str, capability: str, user: str | None = None) -> bool:
	"""Return True if the user holds the specified active capability on the Treasury Account."""
	resolved = _resolve_user(user)
	if _is_guest(resolved) or not account:
		return False
	if capability not in ALL_ACCOUNT_CAPABILITIES:
		return False
	if capability not in ACTIVE_ACCOUNT_CAPABILITIES:
		return False
	return _has_account_capability_row(account, capability, resolved, for_update=False)


def assert_account_capability(
	account: str,
	capability: str,
	user: str | None = None,
	for_update: bool = False,
) -> None:
	"""Require that the user holds the specified active capability on the Treasury Account."""
	resolved = _resolve_user(user)
	if capability not in ALL_ACCOUNT_CAPABILITIES:
		frappe.throw(
			_("Unknown treasury account capability: {0}.").format(capability),
			frappe.ValidationError,
		)
	if capability not in ACTIVE_ACCOUNT_CAPABILITIES:
		frappe.throw(
			_("Treasury account capability {0} is not active.").format(capability),
			frappe.PermissionError,
		)
	if _is_guest(resolved) or not account or not _has_account_capability_row(
		account, capability, resolved, for_update=for_update
	):
		frappe.throw(
			_("User {0} does not have permission ({1}) on Treasury Account {2}.").format(
				resolved,
				capability,
				account or "",
			),
			frappe.PermissionError,
		)


def _account_view_exists_sql(parent_column_expr: str, escaped_user: str) -> str:
	return (
		"EXISTS (SELECT 1 FROM `tabTreasury Account Permission` tap "
		f"WHERE tap.parent = {parent_column_expr} "
		"AND tap.parenttype = 'Treasury Account' "
		"AND tap.parentfield = 'account_permissions' "
		f"AND tap.user = {escaped_user} "
		"AND tap.can_view = 1)"
	)


def _is_own_collection_user(collection_user: str, user: str) -> bool:
	if not collection_user or _is_guest(user):
		return False
	rows = frappe.db.sql(
		"SELECT name FROM `tabCollection User` WHERE name = %s AND user = %s LIMIT 1",
		(collection_user, user),
	)
	return bool(rows)


def _user_can_access_restricted_or_historical_point(
	point_name: str,
	access_mode: str,
	user: str,
) -> bool:
	if not point_name or _is_guest(user):
		return False
	if access_mode == "Restricted Access":
		assigned = frappe.db.sql(
			"""
			SELECT cpa.name
			FROM `tabCollection Point Assignment` cpa
			INNER JOIN `tabCollection User` cu ON cu.name = cpa.collection_user
			WHERE cpa.parent = %s
				AND cpa.parenttype = 'Collection Point'
				AND cpa.parentfield = 'assigned_users'
				AND cu.user = %s
			LIMIT 1
			""",
			(point_name, user),
		)
		if assigned:
			return True
	if not frappe.db.exists("DocType", "Cash Session"):
		return False
	historical = frappe.db.sql(
		"""
		SELECT cs.name
		FROM `tabCash Session` cs
		INNER JOIN `tabCollection User` cu ON cu.name = cs.collection_user
		WHERE cs.collection_point = %s
			AND cu.user = %s
		LIMIT 1
		""",
		(point_name, user),
	)
	return bool(historical)


def get_permission_query_conditions_treasury_account(user: str | None = None) -> str:
	"""Filter Treasury Account records by supervisory/auditor role or per-account can_view."""
	resolved = _resolve_user(user)
	if _is_guest(resolved):
		return "1=0"
	if is_treasury_supervisor(resolved) or is_auditor(resolved):
		return ""
	return _account_view_exists_sql("`tabTreasury Account`.name", frappe.db.escape(resolved))


def has_permission_treasury_account(doc=None, ptype: str = "read", user: str | None = None) -> bool:
	"""Enforce Treasury Account document permissions."""
	resolved = _resolve_user(user)
	if _is_guest(resolved):
		return False
	roles = _get_user_roles(resolved)
	is_dt_level, target = _resolve_doc_target("Treasury Account", doc, ("name",))
	if is_dt_level:
		if ptype in READ_PTYPES:
			return is_treasury_supervisor(resolved) or is_auditor(resolved) or ("Treasury User" in roles)
		return is_treasury_supervisor(resolved)
	if target is None:
		return False
	if is_treasury_supervisor(resolved):
		return True
	if is_auditor(resolved):
		return ptype in READ_PTYPES
	if ptype in READ_PTYPES:
		account_name = _doc_name(target)
		return bool(account_name) and has_account_capability(account_name, "can_view", user=resolved)
	return False


def get_permission_query_conditions_treasury_opening_balance(user: str | None = None) -> str:
	"""Filter Treasury Opening Balance records by container permissions."""
	resolved = _resolve_user(user)
	if _is_guest(resolved):
		return "1=0"
	if is_auditor(resolved):
		return ""
	account_clause = (
		"(`tabTreasury Opening Balance`.target_type = 'Treasury Account' AND "
		+ _account_view_exists_sql(
			"`tabTreasury Opening Balance`.target_name",
			frappe.db.escape(resolved),
		)
		+ ")"
	)
	if is_treasury_supervisor(resolved):
		return f"(`tabTreasury Opening Balance`.target_type = 'Collection Point' OR {account_clause})"
	return account_clause


def has_permission_treasury_opening_balance(doc=None, ptype: str = "read", user: str | None = None) -> bool:
	"""Enforce Treasury Opening Balance document permissions."""
	resolved = _resolve_user(user)
	if _is_guest(resolved):
		return False
	if ptype in ("cancel", "amend"):
		return False
	roles = _get_user_roles(resolved)
	is_dt_level, target = _resolve_doc_target(
		"Treasury Opening Balance", doc, ("name", "target_type", "target_name", "docstatus", "status")
	)
	if is_dt_level:
		if ptype in READ_PTYPES:
			return is_treasury_supervisor(resolved) or is_auditor(resolved) or ("Treasury User" in roles)
		if ptype in ("create", "write", "submit", "delete"):
			return is_treasury_supervisor(resolved) or ("Treasury User" in roles)
		return False
	if target is None:
		return False
	status = _doc_str(target, "status")
	persisted_confirmed = False
	ob_name = _doc_name(target)
	if ob_name:
		persisted = frappe.db.get_value(
			"Treasury Opening Balance", ob_name, ["docstatus", "status"], as_dict=True
		)
		if persisted:
			persisted_confirmed = (
				int(persisted.get("docstatus") or 0) == 1 or (persisted.get("status") or "") == "Confirmed"
			)
	is_confirmed = persisted_confirmed or status == "Confirmed"
	if ptype in READ_PTYPES:
		if is_auditor(resolved):
			return True
		target_type = _doc_str(target, "target_type")
		target_name = _doc_str(target, "target_name")
		if target_type == "Treasury Account":
			return bool(target_name) and has_account_capability(target_name, "can_view", user=resolved)
		if target_type == "Collection Point":
			return is_treasury_supervisor(resolved)
		return False
	if ptype in ("create", "write", "submit", "delete"):
		if is_confirmed:
			return False
		if not (is_treasury_supervisor(resolved) or "Treasury User" in roles):
			return False
		target_type = _doc_str(target, "target_type")
		target_name = _doc_str(target, "target_name")
		if target_type == "Treasury Account":
			if target_name:
				return has_account_capability(target_name, "can_initialize_balance", user=resolved)
			return ptype == "create"
		if target_type == "Collection Point":
			return is_treasury_supervisor(resolved)
		if not target_type and ptype == "create":
			return True
		return False
	return False


def get_permission_query_conditions_treasury_ledger_entry(user: str | None = None) -> str:
	"""Filter Treasury Ledger Entry records strictly by container read authorization."""
	resolved = _resolve_user(user)
	if _is_guest(resolved):
		return "1=0"
	if is_auditor(resolved):
		return ""
	account_clause = (
		"(`tabTreasury Ledger Entry`.container_type = 'Treasury Account' AND "
		+ _account_view_exists_sql(
			"`tabTreasury Ledger Entry`.container_name",
			frappe.db.escape(resolved),
		)
		+ ")"
	)
	if is_treasury_supervisor(resolved):
		return f"(`tabTreasury Ledger Entry`.container_type = 'Collection Point' OR {account_clause})"
	return account_clause


def has_permission_treasury_ledger_entry(doc=None, ptype: str = "read", user: str | None = None) -> bool:
	"""Enforce strict read-only permissions on Treasury Ledger Entry."""
	resolved = _resolve_user(user)
	if _is_guest(resolved):
		return False
	if ptype not in READ_PTYPES:
		return False
	roles = _get_user_roles(resolved)
	is_dt_level, target = _resolve_doc_target(
		"Treasury Ledger Entry", doc, ("name", "container_type", "container_name")
	)
	if is_dt_level:
		return is_treasury_supervisor(resolved) or is_auditor(resolved) or ("Treasury User" in roles)
	if target is None:
		return False
	if is_auditor(resolved):
		return True
	container_type = _doc_str(target, "container_type")
	container_name = _doc_str(target, "container_name")
	if container_type == "Treasury Account":
		return bool(container_name) and has_account_capability(container_name, "can_view", user=resolved)
	if container_type == "Collection Point":
		return is_treasury_supervisor(resolved)
	return False


def assert_current_cash_session_role(user: str) -> None:
	"""Confirm role membership from the database under the caller's User row lock."""
	if user == "Administrator":
		return
	roles = {row[0] for row in frappe.db.sql(
		"""SELECT role FROM `tabHas Role`
		WHERE parent = %s AND parenttype = 'User' AND parentfield = 'roles'
		LOCK IN SHARE MODE""",
		(user,),
	)}
	if not roles & (TREASURY_SUPERVISOR_ROLES | {"Collections User", "Collections Manager"}):
		frappe.throw(_("Not permitted"), frappe.PermissionError)


def get_permission_query_conditions_cash_session(user: str | None = None) -> str:
	"""Filter Cash Session records to broad readers or the operator's own sessions."""
	resolved = _resolve_user(user)
	if _is_guest(resolved):
		return "1=0"
	roles = _get_user_roles(resolved)
	if resolved == "Administrator" or (roles & SESSION_READ_ROLES):
		return ""
	if "Collections User" in roles:
		escaped_user = frappe.db.escape(resolved)
		return (
			"EXISTS (SELECT 1 FROM `tabCollection User` cu "
			"WHERE cu.name = `tabCash Session`.collection_user "
			f"AND cu.user = {escaped_user})"
		)
	return "1=0"


def has_permission_cash_session(doc=None, ptype: str = "read", user: str | None = None) -> bool:
	"""Enforce Cash Session document permissions."""
	resolved = _resolve_user(user)
	if _is_guest(resolved):
		return False
	if ptype in ("cancel", "amend"):
		return False
	roles = _get_user_roles(resolved)
	is_dt_level, target = _resolve_doc_target("Cash Session", doc, ("name", "collection_user", "docstatus"))
	if is_dt_level:
		if ptype in READ_PTYPES:
			return resolved == "Administrator" or bool(roles & SESSION_READ_ROLES) or ("Collections User" in roles)
		if ptype in ("create", "write", "submit", "delete"):
			return is_treasury_supervisor(resolved) or bool(roles & {"Collections Manager", "Collections User"})
		return False
	if target is None:
		return False
	docstatus = _doc_int(target, "docstatus")
	if ptype == "delete" and docstatus == 1:
		return False
	if ptype in READ_PTYPES:
		if resolved == "Administrator" or (roles & SESSION_READ_ROLES):
			return True
		if "Collections User" in roles:
			return _is_own_collection_user(_doc_str(target, "collection_user"), resolved)
		return False
	if ptype in ("create", "write", "submit", "delete"):
		if is_treasury_supervisor(resolved):
			return True
		if roles & {"Collections User", "Collections Manager"}:
			collection_user = _doc_str(target, "collection_user")
			if collection_user:
				return _is_own_collection_user(collection_user, resolved)
			return ptype == "create"
		return False
	return False


def get_permission_query_conditions_treasury_reconciliation_item(user: str | None = None) -> str:
	"""Filter Treasury Reconciliation Item records by role and container visibility."""
	resolved = _resolve_user(user)
	if _is_guest(resolved):
		return "1=0"
	if is_auditor(resolved):
		return ""
	roles = _get_user_roles(resolved)
	escaped_user = frappe.db.escape(resolved)
	if is_treasury_supervisor(resolved) or "Treasury User" in roles:
		account_clause = (
			"(`tabTreasury Reconciliation Item`.container_type = 'Treasury Account' AND "
			+ _account_view_exists_sql(
				"`tabTreasury Reconciliation Item`.container_name",
				escaped_user,
			)
			+ ")"
		)
		return f"(`tabTreasury Reconciliation Item`.container_type = 'Collection Point' OR {account_clause})"
	if "Collections Manager" in roles:
		return "`tabTreasury Reconciliation Item`.container_type = 'Collection Point'"
	if "Collections User" in roles:
		return (
			"EXISTS (SELECT 1 FROM `tabCollection User` cu "
			"WHERE cu.name = `tabTreasury Reconciliation Item`.collection_user "
			f"AND cu.user = {escaped_user})"
		)
	return "1=0"


def has_permission_treasury_reconciliation_item(doc=None, ptype: str = "read", user: str | None = None) -> bool:
	"""Enforce strict read-only permissions on Treasury Reconciliation Item."""
	resolved = _resolve_user(user)
	if _is_guest(resolved):
		return False
	if ptype not in READ_PTYPES:
		return False
	roles = _get_user_roles(resolved)
	is_dt_level, target = _resolve_doc_target(
		"Treasury Reconciliation Item",
		doc,
		("name", "container_type", "container_name", "collection_user"),
	)
	if is_dt_level:
		return (
			is_treasury_supervisor(resolved)
			or is_auditor(resolved)
			or bool(roles & {"Treasury User", "Collections Manager", "Collections User"})
		)
	if target is None:
		return False
	if is_auditor(resolved):
		return True
	if is_treasury_supervisor(resolved) or "Treasury User" in roles:
		container_type = _doc_str(target, "container_type")
		container_name = _doc_str(target, "container_name")
		if container_type == "Collection Point":
			return True
		if container_type == "Treasury Account":
			return bool(container_name) and has_account_capability(container_name, "can_view", user=resolved)
		return False
	if "Collections Manager" in roles:
		return _doc_str(target, "container_type") == "Collection Point"
	if "Collections User" in roles:
		return _is_own_collection_user(_doc_str(target, "collection_user"), resolved)
	return False


def get_permission_query_conditions_collection_point(user: str | None = None) -> str:
	"""Filter Collection Point records by supervisory/read roles or operator access."""
	resolved = _resolve_user(user)
	if _is_guest(resolved):
		return "1=0"
	roles = _get_user_roles(resolved)
	if resolved == "Administrator" or (roles & SESSION_READ_ROLES):
		return ""
	if "Collections User" in roles:
		escaped_user = frappe.db.escape(resolved)
		clauses = [
			"`tabCollection Point`.access_mode = 'Open Access'",
			(
				"(`tabCollection Point`.access_mode = 'Restricted Access' "
				"AND EXISTS (SELECT 1 FROM `tabCollection Point Assignment` cpa "
				"INNER JOIN `tabCollection User` cu ON cu.name = cpa.collection_user "
				"WHERE cpa.parent = `tabCollection Point`.name "
				"AND cpa.parenttype = 'Collection Point' "
				"AND cpa.parentfield = 'assigned_users' "
				f"AND cu.user = {escaped_user}))"
			),
		]
		if frappe.db.exists("DocType", "Cash Session"):
			clauses.append(
				"EXISTS (SELECT 1 FROM `tabCash Session` cs "
				"INNER JOIN `tabCollection User` cu2 ON cu2.name = cs.collection_user "
				"WHERE cs.collection_point = `tabCollection Point`.name "
				f"AND cu2.user = {escaped_user})"
			)
		return "(" + " OR ".join(clauses) + ")"
	return "1=0"


def has_permission_collection_point(doc=None, ptype: str = "read", user: str | None = None) -> bool:
	"""Enforce Collection Point document permissions."""
	resolved = _resolve_user(user)
	if _is_guest(resolved):
		return False
	roles = _get_user_roles(resolved)
	is_dt_level, target = _resolve_doc_target("Collection Point", doc, ("name", "access_mode"))
	if is_dt_level:
		if ptype in READ_PTYPES:
			return resolved == "Administrator" or bool(roles & SESSION_READ_ROLES) or ("Collections User" in roles)
		return is_treasury_supervisor(resolved)
	if target is None:
		return False
	if is_treasury_supervisor(resolved):
		return True
	if ptype not in READ_PTYPES:
		return False
	if roles & SESSION_READ_ROLES:
		return True
	if "Collections User" in roles:
		access_mode = _doc_str(target, "access_mode")
		if access_mode == "Open Access":
			return True
		point_name = _doc_name(target)
		return _user_can_access_restricted_or_historical_point(point_name, access_mode, resolved)
	return False

# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Idempotent provisioning of Qota's nine default domain roles."""

from __future__ import annotations

import frappe

DEFAULT_ROLES: tuple[str, ...] = (
	"Governance Manager",
	"Governance User",
	"Billing Manager",
	"Billing User",
	"Collections Manager",
	"Collections User",
	"Treasury Manager",
	"Treasury User",
	"Auditor",
)


def ensure_default_roles() -> None:
	"""Create missing default Qota roles without overwriting existing administrative settings."""
	for role_name in DEFAULT_ROLES:
		if not frappe.db.exists("Role", role_name):
			frappe.get_doc(
				{
					"doctype": "Role",
					"role_name": role_name,
					"desk_access": 1,
					"is_custom": 0,
					"disabled": 0,
				}
			).insert(ignore_permissions=True)


# The pre-domain single-row overrides differed only in the amend grant.
_LEGACY_MANAGER_GRANTS = {
	"Service Contract": True,
	"Service Reconnection": True,
	"Payment Receipt": False,
	"Service Suspension": False,
	"Expense Voucher": False,
}


def _legacy_manager_grant(doctype, rows):
	"""Recognize only untouched, single-row overrides predating the domain roles."""
	if doctype not in _LEGACY_MANAGER_GRANTS or len(rows) != 1:
		return False
	row = rows[0]
	if (
		row.role != "System Manager"
		or row.permlevel
		or row.idx != 1
		or row.docstatus
		or not row.creation
		or not row.modified
		or row.creation.year != 2026
		or row.modified.year != 2026
		or row.modified.month >= 11
		or not 0 <= (row.modified - row.creation).total_seconds() <= 2
		or row.owner != row.modified_by
	):
		return False
	granted = {
		df.fieldname
		for df in frappe.get_meta("Custom DocPerm").fields
		if df.fieldtype == "Check" and row.get(df.fieldname)
	}
	expected = set("read write create delete submit cancel report export share print email".split())
	if _LEGACY_MANAGER_GRANTS[doctype]:
		expected.add("amend")
	return granted == expected


def restore_legacy_role_defaults():
	"""Let native DocPerm take effect only where the complete old signature survives."""
	for doctype in _LEGACY_MANAGER_GRANTS:
		if not frappe.db.exists("DocPerm", {"parent": doctype, "role": "Auditor", "read": 1}):
			continue
		rows = frappe.db.get_values("Custom DocPerm", {"parent": doctype}, "*", as_dict=True, for_update=True)
		if _legacy_manager_grant(doctype, rows):
			frappe.db.delete("Custom DocPerm", {"parent": doctype, "name": rows[0].name})
			frappe.clear_cache(doctype=doctype)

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

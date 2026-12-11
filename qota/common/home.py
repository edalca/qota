# Copyright (c) 2026, Edwin Carrillo and Contributors
# For license information, please see license.txt

"""Native read scopes for Desk Home projections."""

import frappe
from frappe.model import get_permitted_fields
from frappe.query_builder.functions import Count


def can_read_fields(doctype, fields=(), *, parent_doctype=None):
	if not frappe.has_permission(doctype, "read", parent_doctype=parent_doctype):
		return False
	permitted = set(get_permitted_fields(
		doctype, parenttype=parent_doctype, permission_type="read", ignore_virtual=True,
	))
	masked = set(frappe.get_meta(doctype).get_masked_fields(parenttype=parent_doctype))
	return set(fields) <= permitted - masked


def read_rows(doctype, fields, filters=None, *, required=(), **kwargs):
	"""Return None when a field or the population is unavailable to the reader."""
	if not can_read_fields(doctype, (*fields, *(filters or ()), *required)):
		return None
	return frappe.get_list(doctype, fields=fields, filters=filters, **kwargs)


def count_rows(doctype, filters):
	if not can_read_fields(doctype, filters):
		return None
	scope = frappe.get_list(doctype, fields=["name"], filters=filters, run=False, order_by=None).as_("visible")
	return frappe.qb.from_(scope).select(Count(scope.name)).run()[0][0]


def available_reports(*names):
	"""Use the same report authorization as Desk, in addition to List permissions."""
	return [
		name for name in names
		if (report := frappe.get_cached_doc("Report", name))
		and not report.disabled and report.is_permitted()
		and frappe.has_permission(report.ref_doctype, "report")
	]

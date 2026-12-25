# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Install and update Qota navigation customizations."""

import frappe

from qota.roles import DEFAULT_ROLES, ensure_default_roles


# Same properties as the Operations link in service_management.json.
SERVICE_INCIDENT_REPORT_LINK = dict(
	type='Link',
	label='Service Incident Report',
	link_type='DocType',
	link_to='Service Incident Report',
	child=1,
	indent=0,
	icon='clipboard',
	hidden=0,
	open_in_new_tab=1,
)
_LINK_CHECK_FIELDS = ('child', 'indent', 'hidden', 'open_in_new_tab')

DOMAIN_ROLES = DEFAULT_ROLES


def before_install():
	"""Ensure default domain roles exist before Frappe syncs DocType permissions."""
	ensure_default_roles()


def after_install():
	"""Ensure Qota domain roles, fixed catalogs, and navigation are installed."""
	ensure_roles()
	ensure_native_charge_types()
	ensure_weekdays()
	ensure_navigation()
	sync_legacy_expense_print_format()
	sync_legacy_service_outputs()
	frappe.db.commit()


def sync_legacy_expense_print_format():
	"""Reload the relocated standard format if native sync kept the legacy module."""
	if frappe.db.get_value("Print Format", "Expense Voucher", "module") == "Expenditures":
		frappe.reload_doc("treasury", "print_format", "expense_voucher", force=True, reset_permissions=False)


def sync_legacy_service_outputs():
	"""Reload standard service reports and formats whose legacy metadata survived native sync."""
	report = frappe.db.get_value(
		"Report", "Service Suspensions", ["module", "ref_doctype", "is_standard"], as_dict=True
	)
	if report and report.is_standard == "Yes" and (
		report.module == "Governance" or report.ref_doctype == "Service Suspension"
	):
		frappe.reload_doc("service_management", "report", "service_suspensions", force=True)

	for name in ("Service Contract", "Delinquency Notice", "Service Suspension Notice", "Service Reconnection Order"):
		stored = frappe.db.get_value(
			"Print Format", {"name": name, "standard": "Yes"}, ["module", "pdf_generator"], as_dict=True,
		)
		if stored and (
			stored.module == "Governance"
			or (name == "Service Reconnection Order" and stored.module == "Service Management"
				and stored.pdf_generator != "wkhtmltopdf")
		):
			frappe.reload_doc("service_management", "print_format", frappe.scrub(name), force=True)


def ensure_native_charge_types():
	"""Ensure unique native Connection and Reconnection Service Charge Type concepts exist."""
	from qota.service_management.doctype.service_charge_type.service_charge_type import (
		ensure_native_charge_types as _ensure_native_charge_types,
	)

	_ensure_native_charge_types()


def ensure_weekdays():
	"""Seed the fixed Monday–Sunday catalog via its owning controller."""
	from qota.service_management.doctype.weekday.weekday import ensure_weekdays as _ensure_weekdays

	_ensure_weekdays()


def ensure_roles():
	"""Create the nine native Qota domain roles idempotently without altering site-specific roles."""
	ensure_default_roles()


def _is_service_incident_report_link(row):
	return row.link_type == 'DocType' and row.link_to == 'Service Incident Report'


def _operations_child_end(items):
	section = next((index for index, row in enumerate(items)
		if row.type == 'Section Break' and row.label == 'Operations'), None)
	if section is None:
		return None
	end = section + 1
	while end < len(items) and items[end].child:
		end += 1
	return section, end


def _incident_link_matches(row):
	for field, value in SERVICE_INCIDENT_REPORT_LINK.items():
		current = row.get(field)
		if field in _LINK_CHECK_FIELDS:
			current = int(current or 0)
		if current != value:
			return False
	return True


def _ensure_service_incident_report_link(doc):
	"""Keep one Service Incident Report link inside Operations. Return True when changed."""
	bounds = _operations_child_end(doc.items)
	if bounds is None:
		return False
	section, end = bounds
	links = [row for row in doc.items if _is_service_incident_report_link(row)]
	inside = [row for row in links if section < doc.items.index(row) < end]
	if len(links) == 1 and inside and _incident_link_matches(links[0]):
		return False
	for row in links:
		doc.remove(row)
	bounds = _operations_child_end(doc.items)
	if bounds is None:
		return False
	_section, end = bounds
	doc.append('items', dict(SERVICE_INCIDENT_REPORT_LINK), position=end)
	return True


def ensure_navigation():
	if frappe.db.exists('Sidebar', 'Service Management'):
		doc = frappe.get_doc('Sidebar', 'Service Management')
		changed = False
		legacy_rows = [
			r
			for r in doc.items
			if r.link_type == 'DocType' and r.link_to in ('Service Suspension', 'Service Reconnection')
		]
		for row in legacy_rows:
			doc.remove(row)
			changed = True
		bounds = _operations_child_end(doc.items)
		if bounds is not None:
			section, end = bounds
			has_cycle = any(
				r.link_type == 'DocType' and r.link_to == 'Service Status Cycle' for r in doc.items
			)
			if not has_cycle:
				insert_pos = next(
					(
						i
						for i, r in enumerate(doc.items)
						if _is_service_incident_report_link(r)
					),
					end,
				)
				doc.append(
					'items',
					{
						'type': 'Link',
						'label': 'Service Status Cycle',
						'link_type': 'DocType',
						'link_to': 'Service Status Cycle',
						'child': 1,
						'indent': 0,
						'icon': 'git-branch',
						'hidden': 0,
						'open_in_new_tab': 1,
					},
					position=insert_pos,
				)
				changed = True
		if _ensure_service_incident_report_link(doc):
			changed = True
		settings = next(
			(row for row in doc.items if row.type == 'Section Break' and row.label == 'Settings'), None
		)
		settings_links = [
			row for row in doc.items
			if row.link_type == 'DocType' and row.link_to == 'Institutional Settings'
		]
		for row in settings_links:
			if row.label == 'Governance Settings':
				row.label = 'Institutional Settings'
				changed = True
		if settings and not settings_links:
			doc.append(
				'items',
				dict(type='Link', label='Institutional Settings', link_type='DocType',
					link_to='Institutional Settings', child=1, indent=0, icon='settings', open_in_new_tab=1),
				position=doc.items.index(settings) + 1,
			)
			changed = True
		if changed:
			_save_navigation(doc)
	if frappe.db.exists('Dock', 'qota'):
		doc = frappe.get_doc('Dock', 'qota')
		changed = False
		has_treasury_sidebar = bool(frappe.db.exists('Sidebar', 'Treasury'))
		for row in doc.items:
			if row.link_type == 'Sidebar' and row.link_to == 'Service Management' and row.title == 'Subscribers':
				row.title = 'Service Management'
				changed = True
			if has_treasury_sidebar and row.link_type == 'Sidebar' and row.link_to == 'Expenditures':
				row.link_to = 'Treasury'
				row.title = 'Treasury'
				row.icon = 'treasury-safe-duotone'
				changed = True
		if changed:
			_save_navigation(doc)
		dock_points_to_treasury = any(
			row.link_type == 'Sidebar' and row.link_to == 'Treasury' for row in doc.items
		)
		if has_treasury_sidebar and dock_points_to_treasury:
			_cleanup_legacy_expenditures_navigation()


def _cleanup_legacy_expenditures_navigation():
	"""Remove the superseded sidebar while preserving legacy module preferences."""
	previous_in_import = frappe.flags.in_import
	previous_in_uninstall = frappe.flags.in_uninstall
	frappe.flags.in_import = True
	frappe.flags.in_uninstall = True
	try:
		if frappe.db.exists('Sidebar', 'Expenditures'):
			dock_refs = frappe.db.sql(
				"""
				SELECT name
				FROM `tabDock Item`
				WHERE link_type = 'Sidebar' AND link_to = 'Expenditures'
				LIMIT 1
				"""
			)
			if not dock_refs:
				frappe.delete_doc(
					'Sidebar',
					'Expenditures',
					ignore_permissions=True,
					force=True,
					ignore_missing=True,
				)
	finally:
		frappe.flags.in_import = previous_in_import
		frappe.flags.in_uninstall = previous_in_uninstall


def _save_navigation(doc):
	"""Setup updates installed navigation, never exports a site's layout to source."""
	previous = frappe.flags.in_import
	frappe.flags.in_import = True
	try:
		doc.save(ignore_permissions=True)
	finally:
		frappe.flags.in_import = previous

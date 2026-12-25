# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt


import frappe
from frappe import _

from qota.common.transactions import DocumentWithProtectedChildren, block_single_deletion
from qota.service_management.institutional import ConfigurationError, TIMEZONE, local_datetime, validate_configuration
from qota.service_management.phones import PhoneError, validate_region
from qota.common.transactions import validate_child_row_provenance


def get_default_phone_region(*, lock: bool = False) -> str:
	"""Return the configured default phone region (or empty string if unset)."""
	if lock:
		rows = frappe.db.sql(
			"SELECT value FROM `tabSingles` WHERE doctype = %s AND field = 'default_phone_region' FOR UPDATE",
			("Institutional Settings",),
		)
		return (rows[0][0] or "").strip() if rows else ""
	return (frappe.db.get_single_value("Institutional Settings", "default_phone_region") or "").strip()


def get_validated_default_phone_region(*, lock: bool = False) -> str:
	"""Return a validated default phone region or throw if unconfigured/invalid."""
	raw = get_default_phone_region(lock=lock)
	try:
		return validate_region(raw or None)
	except PhoneError:
		frappe.throw(_("Save a supported default telephone region before reviewing historical numbers."))


class InstitutionalSettings(DocumentWithProtectedChildren):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF
		from qota.service_management.doctype.institutional_calendar_exception.institutional_calendar_exception import InstitutionalCalendarException
		from qota.service_management.doctype.institutional_exception_hours.institutional_exception_hours import InstitutionalExceptionHours
		from qota.service_management.doctype.institutional_office_location.institutional_office_location import InstitutionalOfficeLocation
		from qota.service_management.doctype.institutional_weekly_hours.institutional_weekly_hours import InstitutionalWeeklyHours

		calendar_exceptions: DF.Table[InstitutionalCalendarException]
		default_phone_region: DF.Literal[None]
		exception_hours: DF.Table[InstitutionalExceptionHours]
		office_locations: DF.Table[InstitutionalOfficeLocation]
		weekly_hours: DF.Table[InstitutionalWeeklyHours]
	# end: auto-generated types

	def on_trash(self):
		block_single_deletion(self)

	def validate(self):
		validate_child_row_provenance(self, 'weekly_hours', 'Institutional Weekly Hours', frozen=False)
		validate_child_row_provenance(self, 'calendar_exceptions', 'Institutional Calendar Exception', frozen=False)
		validate_child_row_provenance(self, 'exception_hours', 'Institutional Exception Hours', frozen=False)
		validate_child_row_provenance(self, 'office_locations', 'Institutional Office Location', frozen=False)
		if frappe.session.user == "Guest" or "System Manager" not in frappe.get_roles():
			frappe.throw(_("Only System Manager can administer institutional settings."), frappe.PermissionError)
		for permission in ("read", "write"):
			if not frappe.has_permission("Institutional Settings", permission, doc=self):
				frappe.throw(_("Only System Manager can administer institutional settings."), frappe.PermissionError)
		try:
			if self.default_phone_region:
				validate_region(self.default_phone_region)
			validate_configuration(self)
		except PhoneError:
			frappe.throw(_("Choose a supported telephone region."))
		except ConfigurationError as exc:
			frappe.throw(_(str(exc)))


@frappe.whitelist(methods=["GET"])
def calendar_context():
	"""Administrative calendar date from the common institutional clock."""
	if frappe.session.user == "Guest" or "System Manager" not in frappe.get_roles():
		frappe.throw(_("Only System Manager can administer institutional settings."), frappe.PermissionError)
	frappe.get_doc("Institutional Settings").check_permission("read")
	return {"today": local_datetime().date().isoformat(), "timezone": TIMEZONE}

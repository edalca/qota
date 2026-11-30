"""Record immutable service incidents and their administrative acknowledgment."""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import get_datetime, now_datetime


_CREATION_AUTHORIZATION = object()
_CONTENT_FIELDS = ("service_contract", "contract_service", "description", "reported_at")


def _require_manager():
	if not frappe.session.user or frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	frappe.only_for("System Manager")


def create_service_incident_report(
	service_contract: str, contract_service: str, description: str
) -> "ServiceIncidentReport":
	"""Create a report from trusted server code acting as a System Manager."""
	_require_manager()
	report = frappe.new_doc("Service Incident Report")
	report.service_contract = service_contract
	report.contract_service = contract_service
	report.description = description
	report.reported_at = now_datetime()
	report.flags.incident_creation_authorization = _CREATION_AUTHORIZATION
	try:
		return report.insert(ignore_permissions=True)
	finally:
		report.flags.pop("incident_creation_authorization", None)
		report.flags.pop("ignore_permissions", None)


class ServiceIncidentReport(Document):
	def db_insert(self, *args, **kwargs):
		if self.flags.get("incident_creation_authorization") is not _CREATION_AUTHORIZATION:
			frappe.throw(
				_("Use the authorized service incident creation operation."),
				frappe.PermissionError,
			)
		_require_manager()
		if self.status != "Pending" or self.seen_by or self.seen_at:
			frappe.throw(_("A service incident must start as Pending without an acknowledgment."))
		if (
			not isinstance(self.description, str)
			or not 5 <= len(self.description.strip()) <= 4000
			or any(ord(char) < 32 and char not in "\n\r\t" for char in self.description)
		):
			frappe.throw(_("Enter an incident description between 5 and 4000 characters."))
		contract = self.service_contract and frappe.db.get_value(
			"Service Contract", self.service_contract, "name", for_update=True
		)
		if not contract or not self.contract_service or frappe.db.get_value(
			"Contract Service", self.contract_service, "service_contract", for_update=True
		) != contract:
			frappe.throw(_("The Contract Service must belong to the specified Service Contract."))
		return super().db_insert(*args, **kwargs)

	def db_update(self):
		_require_manager()
		# Read the persisted acknowledgment under lock, including on direct writes.
		previous = frappe.db.get_value(
			self.doctype, self.name, (*_CONTENT_FIELDS, "status", "seen_by", "seen_at"),
			as_dict=True, for_update=True,
		)
		if not previous or any(self.get(key) != previous[key] for key in _CONTENT_FIELDS[:-1]) or (
			not self.reported_at or get_datetime(self.reported_at) != get_datetime(previous.reported_at)
		):
			frappe.throw(_("Service incident content and references are immutable."))
		if self.status not in ("Pending", "Seen") or (previous.status == "Seen" and self.status != "Seen"):
			frappe.throw(_("A service incident can only be marked as Seen."))
		if previous.status == "Pending" and self.status == "Seen":
			self.seen_by, self.seen_at = frappe.session.user, now_datetime()
		else:
			self.seen_by, self.seen_at = previous.seen_by, previous.seen_at
		return super().db_update()

	def before_rename(self, *args, **kwargs):
		frappe.throw(_("Service incident content and references are immutable."))

	def on_trash(self):
		frappe.throw(_("Service incident reports cannot be deleted."), frappe.PermissionError)

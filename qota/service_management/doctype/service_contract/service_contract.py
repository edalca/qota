# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Service Contract controller governing subscriber-premises exclusivity and closure."""

import json

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt, getdate, today

from qota.service_management.contract_closure import evaluate_contract_closure, validate_service_termination
from qota.service_management.doctype.contract_service.contract_service import (
	complete_service_termination,
	prepare_service_termination,
)
from qota.service_management.doctype.service_status_cycle.service_status_cycle import close_cycles_by_termination


_CLOSURE_ROLES = ("System Manager", "Governance Manager")


class ServiceContract(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		amended_from: DF.Link | None
		billing_basis: DF.Literal["Flat Rate", "Metered"]
		cistern_capacity: DF.Float
		end_date: DF.Date | None
		full_name: DF.Data | None
		has_cistern: DF.Check
		meter_id: DF.Data | None
		premises: DF.Link
		reactivation_date: DF.Date | None
		service_category: DF.Link | None
		start_date: DF.Date
		status: DF.Literal["Draft", "Active", "Suspended", "Closed", "Cancelled"]
		subscriber: DF.Link
		suspended_since: DF.Date | None
		suspension_reason: DF.Data | None
	# end: auto-generated types

	def validate(self):
		self.validate_parties()
		if self.docstatus == 0:
			self.status = "Draft"
			self.end_date = None
			self.check_premises_exclusivity(lock=False)
		elif self.docstatus == 1:
			self.guard_submitted_mutations()

	def before_submit(self):
		self.validate_parties()
		self.check_premises_exclusivity(lock=True)

	def on_submit(self):
		self.db_set("status", "Active")
		self.add_log_entry(
			change_type="Contract Activation",
			field="status",
			description=_("Initial contract activation and formalization."),
			op_date=self.start_date,
			reference_doctype=self.doctype,
			reference_name=self.name,
		)

	def before_cancel(self):
		if self.status == "Closed":
			frappe.throw(_("A closed Service Contract cannot be cancelled."))

		active_services = frappe.get_all(
			"Contract Service",
			filters={
				"service_contract": self.name,
				"status": ["!=", "Pending Activation"],
			},
			pluck="name",
		)
		if active_services:
			frappe.throw(
				_(
					"Cannot cancel Service Contract {0} because it has services beyond Pending Activation: {1}."
				).format(self.name, ", ".join(active_services[:5]))
			)

		pending_services = frappe.get_all(
			"Contract Service",
			filters={"service_contract": self.name},
			pluck="name",
		)
		if pending_services:
			frappe.throw(
				_(
					"Delete or terminate pending Contract Service records ({0}) before cancelling this contract."
				).format(", ".join(pending_services[:5]))
			)

		for doctype in ("Debt Ledger Entry", "Monthly Bill", "Connection Bill", "Payment Receipt", "Debt Refinancing"):
			if frappe.db.exists(doctype, {"service_contract": self.name, "docstatus": ["<", 2]}):
				frappe.throw(
					_("Cannot cancel Service Contract {0} while {1} records exist.").format(
						self.name, _(doctype)
					)
				)

	def on_cancel(self):
		self.db_set("status", "Cancelled")
		self.add_log_entry(
			change_type="Contract Cancellation",
			field="status",
			description=_("Service Contract cancelled."),
			reference_doctype=self.doctype,
			reference_name=self.name,
		)

	def validate_parties(self):
		if not self.subscriber:
			frappe.throw(_("Subscriber is required."))
		if not self.premises:
			frappe.throw(_("Premises is required."))

		if not frappe.db.exists("Subscriber", self.subscriber):
			frappe.throw(_("Subscriber {0} does not exist.").format(self.subscriber))
		sub_status = frappe.db.get_value("Subscriber", self.subscriber, "status")
		if self.docstatus == 0 and sub_status and sub_status != "Active":
			frappe.throw(_("Subscriber {0} must be Active to formalize a contract.").format(self.subscriber))

		if not frappe.db.exists("Premises", self.premises):
			frappe.throw(_("Premises {0} does not exist.").format(self.premises))
		prem_status = frappe.db.get_value("Premises", self.premises, "status")
		if self.docstatus == 0 and prem_status and prem_status != "Active":
			frappe.throw(_("Premises {0} must be Active to formalize a contract.").format(self.premises))

	def check_premises_exclusivity(self, lock: bool = False):
		"""Ensure a Premises has at most one active non-closed, non-cancelled formalized contract."""
		if lock:
			frappe.db.sql("SELECT name FROM `tabPremises` WHERE name = %s FOR UPDATE", (self.premises,))

		for_update = " FOR UPDATE" if lock else ""
		existing = frappe.db.sql(
			f"""
			SELECT name, status
			FROM `tabService Contract`
			WHERE premises = %s
			  AND docstatus = 1
			  AND status NOT IN ('Closed', 'Cancelled')
			  AND name != %s
			ORDER BY name ASC
			LIMIT 1
			{for_update}
			""",
			(self.premises, self.name or ""),
			as_dict=True,
		)
		if existing:
			frappe.throw(
				_("Premises {0} is already occupied by active contract {1} ({2}).").format(
					self.premises, existing[0].name, _(existing[0].status)
				)
			)

	def guard_submitted_mutations(self):
		"""Prevent bypassing close_contract or altering immutable parties after submit."""
		if self.flags.get("_authorized_contract_mutation"):
			return

		previous = frappe.get_doc("Service Contract", self.name)
		if previous.subscriber != self.subscriber or previous.premises != self.premises:
			frappe.throw(_("Subscriber and Premises cannot be modified on a submitted contract."))
		if getdate(previous.start_date) != getdate(self.start_date):
			frappe.throw(_("Start Date cannot be modified on a submitted contract."))
		if previous.status != self.status:
			frappe.throw(
				_("Contract status cannot be modified directly. Use authorized lifecycle operations.")
			)
		prev_end = str(getdate(previous.end_date)) if previous.end_date else None
		curr_end = str(getdate(self.end_date)) if self.end_date else None
		if prev_end != curr_end:
			frappe.throw(_("End Date can only be set through authorized contract closure."))

	def add_log_entry(
		self,
		change_type: str,
		field: str,
		description: str,
		op_date=None,
		reference_doctype: str | None = None,
		reference_name: str | None = None,
	):
		"""Insert an immutable Service Contract Log record with server-derived actor."""
		log = frappe.new_doc("Service Contract Log")
		log.service_contract = self.name
		log.operation_date = op_date or today()
		log.change_type = change_type
		log.field_changed = field
		log.description = description
		log.reference_doctype = reference_doctype
		log.reference_name = reference_name
		log.insert(ignore_permissions=True)


@frappe.whitelist(methods=["POST"])
def terminate_service(
	contract_service: str,
	end_date: str,
	reason: str,
	final_reading: float | str | None = None,
	service_contract: str | None = None,
) -> dict:
	"""Permanently terminate a Contract Service, distinguishing definitive end from suspension."""
	contract, doc, eff_date, clean_reason = prepare_service_termination(
		contract_service,
		end_date,
		reason,
		service_contract=service_contract,
	)

	was_suspended = doc.status == "Suspended"
	validate_service_termination(contract, suspended=was_suspended, contract_service=doc.name)

	if doc.status == "Active" and doc.billing_basis == "Metered":
		if final_reading is None or str(final_reading).strip() == "":
			frappe.throw(
				_("A closing meter reading is required to terminate Active Metered Contract Service {0}.").format(
					doc.name
				)
			)
		mr = frappe.get_doc(
			{
				"doctype": "Meter Reading",
				"service_contract": doc.service_contract,
				"contract_service": doc.name,
				"reading_type": "Termination Final",
				"reading_date": str(eff_date),
				"current_reading": flt(final_reading),
				"meter_id": doc.meter_id,
				"exception_reason": clean_reason,
			}
		)
		mr.insert()
		mr.submit()

	close_cycles_by_termination(
		doc.name,
		reason=clean_reason,
		reference_doctype="Contract Service",
		reference_name=doc.name,
	)
	return complete_service_termination(doc, eff_date, clean_reason, final_reading)


@frappe.whitelist(methods=["POST"])
def close_contract(service_contract: str, closing_date: str | None = None, reason: str = "") -> dict:
	"""Close on the institutional confirmation date, including for older callers passing a date."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)

	if not any(role in frappe.get_roles() for role in _CLOSURE_ROLES):
		frappe.throw(_("Only System Manager or Governance Manager can close contracts."), frappe.PermissionError)

	doc = frappe.get_doc("Service Contract", service_contract)
	doc.check_permission("write")

	clean_reason = (reason or "").strip()
	if not clean_reason:
		frappe.throw(_("A closing reason is required."))
	closing_dt = getdate(today())
	if doc.start_date and closing_dt < getdate(doc.start_date):
		frappe.throw(_("Closing Date cannot precede the contract Start Date."))

	evaluation = evaluate_contract_closure(service_contract, closing_dt, lock=True)

	# Re-read locked contract status after lock acquisition
	doc.reload()
	if cint(doc.docstatus) != 1 or doc.status in ("Closed", "Cancelled"):
		frappe.throw(_("Only a submitted Active Service Contract can be closed."))

	if not evaluation["can_close"]:
		blocking_lines = []
		for key, cond in evaluation["conditions"].items():
			if cond["status"] != "passed":
				detail = "; ".join(cond["reasons"])
				blocking_lines.append(f"[{_(key)} ({_(cond['status'])})]: {detail}")
		frappe.throw(
			_("Contract {0} cannot be closed until all conditions are met:\n{1}").format(
				doc.name, "\n".join(blocking_lines)
			)
		)

	doc.status = "Closed"
	doc.end_date = closing_dt
	doc.flags._authorized_contract_mutation = True
	doc.save()
	doc.add_log_entry(
		change_type="Contract Closure",
		field="status",
		description=clean_reason,
		op_date=closing_dt,
		reference_doctype=doc.doctype,
		reference_name=doc.name,
	)

	return {
		"service_contract": doc.name,
		"status": doc.status,
		"end_date": str(doc.end_date),
		"evaluation": evaluation,
	}


@frappe.whitelist(methods=["GET", "POST"])
def check_contract_closure_eligibility(service_contract: str, closing_date: str | None = None) -> dict:
	"""Preview contractual closure eligibility without mutating state."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	doc = frappe.get_doc("Service Contract", service_contract)
	doc.check_permission("read")
	return evaluate_contract_closure(service_contract, closing_date or today(), lock=False)


@frappe.whitelist(methods=["GET"])
def get_contract_services_overview(service_contract: str) -> list[dict]:
	"""Return Contract Service records linked to a Service Contract after permission checks."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	doc = frappe.get_doc("Service Contract", service_contract)
	doc.check_permission("read")
	frappe.has_permission("Contract Service", "read", throw=True)

	return frappe.db.sql(
		"""
		SELECT
			cs.name,
			cs.service_type,
			st.service_name AS service_type_name,
			cs.service_category,
			cs.billing_basis,
			cs.status,
			cs.start_date,
			cs.activation_date,
			cs.end_date,
			cs.meter_id
		FROM `tabContract Service` cs
		LEFT JOIN `tabService Type` st ON st.name = cs.service_type
		WHERE cs.service_contract = %s
		ORDER BY cs.creation ASC, cs.name ASC
		""",
		(doc.name,),
		as_dict=True,
	)


@frappe.whitelist(methods=["GET", "POST"])
@frappe.validate_and_sanitize_search_inputs
def service_contract_query(doctype, txt, searchfield, start, page_len, filters):
	"""Return permitted Service Contract search results with parameterized SQL."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	frappe.has_permission("Service Contract", "read", throw=True)
	frappe.has_permission("Premises", "read", throw=True)

	if isinstance(filters, str):
		filters = frappe.parse_json(filters)
	filters = filters or {}

	params = {
		"docstatus": cint(filters.get("docstatus", 1)),
		"start": cint(start),
		"page_len": max(1, min(cint(page_len or 20), 100)),
		"sector_label": _("Sector"),
		"block_label": _("Block"),
		"house_label": _("House"),
	}
	conditions = ["sc.docstatus = %(docstatus)s"]

	status_filter = filters.get("status")
	if status_filter:
		if isinstance(status_filter, (list, tuple)) and len(status_filter) >= 2 and status_filter[0] == "in":
			status_list = tuple(str(v) for v in status_filter[1] if v is not None)
			if not status_list:
				return []
			params["statuses"] = status_list
			conditions.append("sc.status IN %(statuses)s")
		else:
			params["status"] = str(status_filter)
			conditions.append("sc.status = %(status)s")
	else:
		conditions.append("sc.status = 'Active'")

	billing_basis = filters.get("billing_basis")
	if billing_basis:
		params["billing_basis"] = str(billing_basis)
		conditions.append(
			"""
			(
				EXISTS (
					SELECT 1 FROM `tabContract Service` cs
					WHERE cs.service_contract = sc.name
					  AND cs.status != 'Terminated'
					  AND cs.billing_basis = %(billing_basis)s
				)
				OR (
					NOT EXISTS (SELECT 1 FROM `tabContract Service` cs2 WHERE cs2.service_contract = sc.name)
					AND sc.billing_basis = %(billing_basis)s
				)
			)
			"""
		)

	tokens = [t for t in (txt or "").split() if t]
	for idx, token in enumerate(tokens[:10]):
		key = f"tok_{idx}"
		params[key] = f"%{token}%"
		conditions.append(
			f"(sc.name LIKE %({key})s OR sc.full_name LIKE %({key})s "
			f"OR p.sector LIKE %({key})s OR p.block LIKE %({key})s OR p.house_number LIKE %({key})s)"
		)

	where_clause = " AND ".join(conditions)
	query = f"""
		SELECT
			sc.name,
			CONCAT(
				sc.full_name,
				' (', %(sector_label)s, ': ', COALESCE(p.sector, ''),
				' | ', %(block_label)s, ': ', COALESCE(p.block, ''),
				' | ', %(house_label)s, ': ', COALESCE(p.house_number, ''), ')'
			) AS display_name
		FROM `tabService Contract` sc
		JOIN `tabPremises` p ON sc.premises = p.name
		WHERE {where_clause}
		ORDER BY sc.name ASC
		LIMIT %(start)s, %(page_len)s
	"""
	return frappe.db.sql(query, params)


@frappe.whitelist(methods=["GET", "POST"])
def service_contract_data(service_contract: str | list[str]):
	"""Fetch basic contract and premises metadata for permitted Service Contracts."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	frappe.has_permission("Service Contract", "read", throw=True)
	frappe.has_permission("Premises", "read", throw=True)

	if isinstance(service_contract, str):
		service_contract = json.loads(service_contract)

	if not service_contract:
		return []

	names = [str(n) for n in service_contract if n]
	permitted = [n for n in names if frappe.has_permission("Service Contract", "read", doc=n)]
	if len(permitted) != len(names):
		frappe.throw(_("Not permitted to read one or more requested contracts."), frappe.PermissionError)

	return frappe.db.sql(
		"""
		SELECT
			sc.name,
			sc.full_name,
			p.sector,
			p.block,
			p.house_number AS house
		FROM `tabService Contract` sc
		LEFT JOIN `tabPremises` p ON sc.premises = p.name
		WHERE sc.name IN %(names)s
		ORDER BY sc.name ASC
		""",
		{"names": tuple(permitted)},
		as_dict=True,
	)

# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Service Contract controller governing subscriber-premises exclusivity and closure."""

import json

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt, getdate, today

from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	assert_no_pending_contract_payment_verification,
)
from qota.service_management.contract_closure import evaluate_contract_closure, validate_service_termination
from qota.service_management.doctype.contract_service.contract_service import (
	complete_service_termination,
	prepare_service_termination,
	register_contract_service,
	set_contract_category,
	validate_service_rate,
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

	def before_update_after_submit(self):
		self.guard_submitted_mutations()

	def before_submit(self):
		self.validate_parties()
		self.check_premises_exclusivity(lock=True)
		self.flags.category_members = _category_members(self.service_category)
		frappe.has_permission("Contract Service", "create", throw=True)

	def on_submit(self):
		self.db_set("status", "Active")
		for member in self.flags.category_members:
			register_contract_service(self, member.service_type, member.billing_basis, self.start_date)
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

		previous = self.get_doc_before_save()
		if previous.subscriber != self.subscriber or previous.premises != self.premises:
			frappe.throw(_("Subscriber and Premises cannot be modified on a submitted contract."))
		if getdate(previous.start_date) != getdate(self.start_date):
			frappe.throw(_("Start Date cannot be modified on a submitted contract."))
		if previous.service_category != self.service_category:
			frappe.throw(_("Change the category through the Service Contract."))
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
		previous_category: str | None = None,
		new_category: str | None = None,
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
		log.previous_category = previous_category
		log.new_category = new_category
		log.insert(ignore_permissions=True)
		return log


def _category_members(category_name):
	if not category_name:
		frappe.throw(_("Service Category is required."))
	category = frappe.get_doc("Service Category", category_name, for_update=True)
	category.check_permission("read")
	if not cint(category.is_active) or not category.members:
		frappe.throw(_("Select an active category with at least one service."))
	return category.members


def _editable_contract(name, effective_date):
	contract = frappe.get_doc("Service Contract", name, for_update=True)
	contract.check_permission("write")
	if contract.docstatus != 1 or contract.status != "Active":
		frappe.throw(_("A submitted Active Service Contract is required to change its services."))
	if not effective_date:
		frappe.throw(_("Effective Date is required."))
	effective = getdate(effective_date)
	if not getdate(contract.start_date) <= effective <= getdate(today()):
		frappe.throw(_("Effective Date must be between contract start and today."))
	if frappe.db.get_value("Service Contract Log", {
		"service_contract": name, "change_type": "Category Change", "operation_date": [">", effective],
	}, "name", for_update=True):
		frappe.throw(_("Effective Date cannot precede a recorded category change."))
	assert_no_pending_contract_payment_verification(name, for_update=True)
	if frappe.db.get_value("Monthly Bill", {
		"service_contract": name, "docstatus": 1, "end_date": [">=", effective],
	}, "name", for_update=True):
		frappe.throw(_("Effective Date intersects a confirmed Monthly Bill for contract {0}.").format(name))
	return contract, effective


def _locked_services(contract, service_type=None):
	filters = {"service_contract": contract.name}
	if service_type:
		filters["service_type"] = service_type
	return frappe.db.get_values(
		"Contract Service", filters,
		["name", "service_type", "status", "end_date", "requires_individual_rate"],
		as_dict=True, order_by="name asc", for_update=True,
	)


def _register_assignment(contract, service_type, billing_basis, effective, *, additional, rows):
	if any(row.status != "Terminated" for row in rows):
		frappe.throw(_("Service Type {0} already has a current service on contract {1}.").format(service_type, contract.name))
	if any(row.end_date and getdate(row.end_date) > effective for row in rows):
		frappe.throw(_("Effective Date cannot precede a previous termination."))
	service = register_contract_service(
		contract, service_type, billing_basis, effective, additional=additional, require_rate=True,
	)
	contract.add_log_entry(
		"Service Added", "service_type", _("Contract service assigned."), op_date=effective,
		reference_doctype="Contract Service", reference_name=service.name,
	)
	return {"name": service.name, "status": service.status}


@frappe.whitelist(methods=["POST"])
def add_contract_service(service_contract: str, service_type: str, effective_date: str, billing_basis: str | None = None):
	contract, effective = _editable_contract(service_contract, effective_date)
	category = frappe.get_doc("Service Category", contract.service_category, for_update=True)
	category.check_permission("read")
	member = next((row for row in category.members if row.service_type == service_type), None)
	basis = member.billing_basis if member else billing_basis
	if not basis:
		frappe.throw(_("Billing Basis is required."))
	return _register_assignment(
		contract, service_type, basis, effective, additional=not member,
		rows=_locked_services(contract, service_type),
	)


@frappe.whitelist(methods=["POST"])
def change_contract_category(service_contract: str, new_category: str, effective_date: str, reason: str, decisions=None):
	contract, effective = _editable_contract(service_contract, effective_date)
	previous = contract.service_category
	if previous == new_category:
		frappe.throw(_("Select a different category."))
	reason = (reason or "").strip()
	if not reason:
		frappe.throw(_("A reason is required."))
	members = {row.service_type: row for row in _category_members(new_category)}
	decisions = frappe.parse_json(decisions) or {}
	if not isinstance(decisions, dict) or any(not isinstance(decision, dict) for decision in decisions.values()):
		frappe.throw(_("Invalid service decisions."))
	services = _locked_services(contract)
	current = set()
	remaining = []
	for row in services:
		if row.status == "Terminated":
			continue
		current.add(row.service_type)
		additional = row.service_type not in members
		if additional and not cint(row.requires_individual_rate):
			decision = decisions.get(row.name) or {}
			if decision.get("action") == "Terminate":
				terminate_service(
					row.name, str(effective), reason, decision.get("final_reading"), contract.name,
				)
				continue
			if decision.get("action") != "Keep":
				frappe.throw(_("Choose whether to keep or terminate service {0}.").format(row.name))
		service = frappe.get_doc("Contract Service", row.name, for_update=True)
		service.check_permission("write")
		validate_service_rate(service, effective, category=new_category, requires_individual_rate=additional)
		remaining.append((service, additional))

	contract.service_category = new_category
	contract.flags._authorized_contract_mutation = True
	contract.save()
	log = contract.add_log_entry(
		"Category Change", "service_category", reason, op_date=effective,
		reference_doctype=contract.doctype, reference_name=contract.name,
		previous_category=previous, new_category=new_category,
	)
	for service, additional in remaining:
		set_contract_category(service, new_category, effective, additional=additional, log_name=log.name)
	for service_type in sorted(members.keys() - current):
		member = members[service_type]
		_register_assignment(
			contract, service_type, member.billing_basis, effective, additional=False,
			rows=[row for row in services if row.service_type == service_type],
		)
	return {"service_category": new_category, "log": log.name}


@frappe.whitelist(methods=["POST"])
def bulk_category_service(
	service_category: str, service_type: str, operation: str, effective_date: str,
	service_contracts=None, all_matching=False, preview=True, reason=None, final_readings=None,
):
	"""Preview or apply the normal service operations to an explicit selection."""
	if operation not in ("Add", "Terminate"):
		frappe.throw(_("Invalid service operation."))
	category = frappe.get_doc("Service Category", service_category)
	category.check_permission("read")
	preview = cint(preview)
	names = frappe.parse_json(service_contracts)
	if cint(all_matching):
		if not preview:
			frappe.throw(_("Confirm the reviewed contract selection."))
		names = frappe.get_list("Service Contract", filters={
			"service_category": service_category, "docstatus": 1, "status": "Active",
		}, order_by="name asc", pluck="name", limit_page_length=0)
	if not isinstance(names, list) or any(not isinstance(name, str) or not name for name in names):
		frappe.throw(_("Select Service Contracts."))
	readings = frappe.parse_json(final_readings) or {}
	if not isinstance(readings, dict):
		frappe.throw(_("Invalid closing meter readings."))

	results = []
	callbacks = (frappe.db.before_commit, frappe.db.after_commit, frappe.db.before_rollback, frappe.db.after_rollback)
	for name in sorted(set(names)):
		if preview:
			frappe.db.savepoint("qota_service_preview")
			callback_counts = [len(queue) for queue in callbacks]
		try:
			contract, effective = _editable_contract(name, effective_date)
			if contract.service_category != service_category:
				frappe.throw(_("Contract {0} does not belong to the selected category.").format(name))
			rows = _locked_services(contract, service_type)
			current = next((row for row in rows if row.status != "Terminated"), None)
			if operation == "Add":
				members = {row.service_type: row for row in _category_members(service_category)}
				if service_type not in members:
					frappe.throw(_("Only included services can be assigned to a category selection."))
				if cint(all_matching) and current:
					continue
				result = _register_assignment(
					contract, service_type, members[service_type].billing_basis,
					effective, additional=False, rows=rows,
				)
			else:
				if not current:
					if cint(all_matching):
						continue
					frappe.throw(_("Contract {0} has no current service of this type.").format(name))
				result = terminate_service(current.name, str(effective), reason, readings.get(name), name)
			results.append({"service_contract": name, "status": result["status"]})
		except (frappe.ValidationError, frappe.PermissionError) as exc:
			if not preview:
				raise
			frappe.clear_last_message()
			results.append({"service_contract": name, "error": str(exc) or _("Permission denied.")})
		finally:
			if preview:
				frappe.db.rollback(save_point="qota_service_preview")
				frappe.db.release_savepoint("qota_service_preview")
				for queue, count in zip(callbacks, callback_counts, strict=True):
					queue.cut(count)
	return results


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

	permitted = frappe.get_list(
		"Contract Service", filters={"service_contract": doc.name}, pluck="name", limit_page_length=0,
	)
	if not permitted:
		return []
	return frappe.db.sql(
		"""
		SELECT
			cs.name,
			cs.service_type,
			st.service_name AS service_type_name,
			cs.service_category,
			cs.requires_individual_rate,
			cs.billing_basis,
			cs.status,
			cs.start_date,
			cs.activation_date,
			cs.end_date,
			cs.meter_id
		FROM `tabContract Service` cs
		LEFT JOIN `tabService Type` st ON st.name = cs.service_type
		WHERE cs.service_contract = %s AND cs.name IN %s
		ORDER BY cs.creation ASC, cs.name ASC
		""",
		(doc.name, tuple(permitted)),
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

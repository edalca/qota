# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Service Contract controller governing subscriber-premises exclusivity, lifecycle predicates,
and fail-closed six-gate contractual closure.

Service Contract resides at Level 2 in the domain DAG and must never import
Contract Service, Debt Ledger Entry, or Service Status Cycle.
"""

from __future__ import annotations

import json
from datetime import date

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, getdate, today

from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.billing.doctype.billing_year.billing_year import lock_calendar, validate_open_service_interval
from qota.common.transactions import (
	ExecutionSeal,
	LockSpec,
	acquire_canonical_locks,
	block_document_rename,
	verify_mandatory_participants,
)

_CLOSURE_ROLES = ("System Manager", "Governance Manager")

REQUIRED_CLOSURE_PARTICIPANTS: tuple[str, ...] = (
	"services",
	"obligations",
	"accrued_periods",
	"refinancings",
	"operational_orders",
	"advances",
)
REQUIRED_CLOSURE_SEAL_PARTICIPANTS: tuple[str, ...] = (
	*REQUIRED_CLOSURE_PARTICIPANTS,
	"receipt_advances",
)


def lock_service_contracts(contract_names: list[str] | tuple[str, ...] | set[str]) -> None:
	"""Acquire Service Contract row locks in canonical ascending name order."""
	ordered = sorted({c for c in contract_names if c})
	for contract_name in ordered:
		row = frappe.db.sql(
			"SELECT name FROM `tabService Contract` WHERE name = %s FOR UPDATE",
			(contract_name,),
		)
		if not row:
			frappe.throw(_("Service Contract {0} does not exist.").format(contract_name))


def category_members_for_assignment(category_name: str):
	"""Validate and return active Service Category members for contract/service assignment."""
	if not category_name:
		frappe.throw(_("Service Category is required."))
	category = frappe.get_doc("Service Category", category_name, for_update=True)
	category.check_permission("read")
	if not cint(category.is_active) or not category.members:
		frappe.throw(_("Select an active category with at least one service."))
	return category.members


def assert_can_collect(service_contract: str, *, for_update: bool = False):
	"""Verify that a Service Contract is formalized and open for collection operations."""
	contract = frappe.get_doc("Service Contract", service_contract, for_update=for_update)
	if cint(contract.docstatus) != 1 or contract.status in ("Closed", "Cancelled"):
		frappe.throw(
			_("Service Contract {0} must be submitted and open for collections (current: {1}).").format(
				contract.name, _(contract.status or "Draft")
			)
		)
	return contract


def assert_can_refinance(service_contract: str, *, for_update: bool = False):
	"""Verify that a Service Contract is submitted and Active for refinancing/installments."""
	contract = frappe.get_doc("Service Contract", service_contract, for_update=for_update)
	if cint(contract.docstatus) != 1 or contract.status != "Active":
		frappe.throw(
			_("Service Contract {0} must be submitted and Active for refinancing (current: {1}).").format(
				contract.name, _(contract.status or "Draft")
			)
		)
	return contract


def assert_can_close(service_contract: str, *, for_update: bool = False):
	"""Verify that a Service Contract is eligible to enter contractual closure."""
	contract = frappe.get_doc("Service Contract", service_contract, for_update=for_update)
	if cint(contract.docstatus) != 1 or contract.status in ("Closed", "Cancelled"):
		frappe.throw(_("Only a submitted Active Service Contract can be closed."))
	return contract


def assert_can_cancel(service_contract: str):
	"""Verify that a Service Contract is not Closed before cancellation."""
	contract = frappe.get_doc("Service Contract", service_contract)
	if contract.status == "Closed":
		frappe.throw(_("A closed Service Contract cannot be cancelled."))
	return contract


def assert_can_modify_services(service_contract: str, effective_date: str):
	"""Lock Service Contract (L2), check permissions, and validate effective_date bounds."""
	contract = frappe.get_doc("Service Contract", service_contract, for_update=True)
	contract.check_permission("write")
	if cint(contract.docstatus) != 1 or contract.status != "Active":
		frappe.throw(_("A submitted Active Service Contract is required to change its services."))
	if not effective_date:
		frappe.throw(_("Effective Date is required."))
	effective = getdate(effective_date)
	if not getdate(contract.start_date) <= effective <= getdate(today()):
		frappe.throw(_("Effective Date must be between contract start and today."))
	if frappe.db.get_value(
		"Service Contract Log",
		{
			"service_contract": service_contract,
			"change_type": "Category Change",
			"operation_date": [">", effective],
		},
		"name",
		for_update=True,
	):
		frappe.throw(_("Effective Date cannot precede a recorded category change."))
	return contract, effective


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

	def before_rename(self, old, new, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def on_trash(self):
		if cint(self.docstatus) != 0 or self.status != "Draft":
			frappe.throw(_("Only Draft Service Contracts can be deleted."), frappe.PermissionError)

	def before_update_after_submit(self):
		self.guard_submitted_mutations()

	def check_if_latest(self):
		lock_calendar()
		return super().check_if_latest()

	def before_submit(self):
		validate_open_service_interval(self.start_date)
		self.validate_parties()
		self.check_premises_exclusivity(lock=True)
		self.flags.category_members = category_members_for_assignment(self.service_category)
		frappe.has_permission("Contract Service", "create", throw=True)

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

	def apply_category_change(self, new_category: str, effective_date: date, reason: str):
		"""Authorized owner mutation to transition Service Contract's category and write its log."""
		previous = self.service_category
		self.service_category = new_category
		self.flags._authorized_contract_mutation = True
		try:
			self.save()
		finally:
			self.flags._authorized_contract_mutation = False
		return self.add_log_entry(
			"Category Change",
			"service_category",
			reason,
			op_date=effective_date,
			reference_doctype=self.doctype,
			reference_name=self.name,
			previous_category=previous,
			new_category=new_category,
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


# ---------------------------------------------------------------------------
# Fail-Closed Six-Gate Contractual Closure
# ---------------------------------------------------------------------------


def _lock_contract_for_closure(service_contract: str, closing_dt: date) -> tuple[Document, dict]:
	"""Acquire canonical prefix locks L0 (SHARE) -> L1a (BC SHARE) -> L1b (Premises) -> L2 (SC)."""
	premises = frappe.db.get_value("Service Contract", service_contract, "premises")
	if not premises:
		if not frappe.db.exists("Service Contract", service_contract):
			frappe.throw(_("Service Contract {0} does not exist.").format(service_contract))

	year_names = frappe.get_all(
		"Billing Year",
		order_by="name asc",
		pluck="name",
	)
	cycle_names = frappe.get_all(
		"Billing Cycle",
		filters={"docstatus": ["!=", 2], "start_date": ["<=", str(closing_dt)]},
		order_by="name asc",
		pluck="name",
	)

	specs: list[LockSpec] = []
	if frappe.db.table_exists("Treasury Enablement Cycle"):
		specs.append(LockSpec("L0", "DocType", "Treasury Enablement Cycle", "SHARE"))
	specs.append(LockSpec("L1a", "DocType", "Billing Year", "SHARE", subrank=0))
	for yname in year_names:
		specs.append(LockSpec("L1a", "Billing Year", yname, "SHARE", subrank=0))
	for cname in cycle_names:
		specs.append(LockSpec("L1a", "Billing Cycle", cname, "SHARE", subrank=1))
	if premises:
		specs.append(LockSpec("L1b", "Premises", premises, "UPDATE"))
	specs.append(LockSpec("L2", "Service Contract", service_contract, "UPDATE"))
	calendar = [spec for spec in specs if spec.level in ("L0", "L1a")]
	acquire_canonical_locks(calendar)
	current_years = frappe.db.sql("SELECT name FROM `tabBilling Year` ORDER BY name LOCK IN SHARE MODE", pluck=True)
	current_cycles = frappe.db.sql(
		"""SELECT name FROM `tabBilling Cycle` WHERE docstatus != 2 AND start_date <= %s
		   ORDER BY name LOCK IN SHARE MODE""", (closing_dt,), pluck=True,
	)
	if list(current_years) != list(year_names) or list(current_cycles) != list(cycle_names):
		frappe.throw(_("Execution capability source state has changed."))
	acquire_canonical_locks(specs[len(calendar):])

	rows = frappe.db.sql(
		"""
		SELECT
			name, docstatus, status, subscriber, premises, start_date, end_date,
			service_category, reactivation_date, suspended_since, modified
		FROM `tabService Contract`
		WHERE name = %s
		FOR UPDATE
		""",
		(service_contract,),
		as_dict=True,
	)
	if not rows:
		frappe.throw(_("Service Contract {0} does not exist.").format(service_contract))
	doc = frappe.get_doc("Service Contract", service_contract)
	return doc, rows[0]


def evaluate_contract_closure(
	service_contract: str,
	closing_date: str | date,
	lock: bool = False,
) -> dict:
	"""Evaluate all six mandatory closure conditions fail-closed via owning participants.

	Simulation (lock=False) and confirmation (lock=True) execute the exact same six owner
	validators bound to a single ExecutionSeal. Missing, duplicate, or indeterminate responses
	always block closure.
	"""
	if not service_contract:
		frappe.throw(_("Service Contract is required."))

	closing_dt = getdate(closing_date)
	quantum, _precision = get_currency_quantum()

	if lock:
		contract_doc, contract = _lock_contract_for_closure(service_contract, closing_dt)
	else:
		rows = frappe.db.sql(
			"""
			SELECT
				name, docstatus, status, subscriber, premises, start_date, end_date,
				service_category, reactivation_date, suspended_since, modified
			FROM `tabService Contract`
			WHERE name = %s
			""",
			(service_contract,),
			as_dict=True,
		)
		if not rows:
			frappe.throw(_("Service Contract {0} does not exist.").format(service_contract))
		contract = rows[0]
		contract_doc = frappe.get_doc("Service Contract", service_contract)

	seal = ExecutionSeal(
		doctype="Service Contract",
		name=contract.name,
		action="evaluate_contract_closure",
		version=str(contract.modified or ""),
	)

	contract_doc.run_method(
		"evaluate_closure_gates",
		seal=seal,
		contract=contract,
		closing_dt=closing_dt,
		quantum=quantum,
		lock=lock,
	)

	all_ok, blockers = verify_mandatory_participants(seal, REQUIRED_CLOSURE_SEAL_PARTICIPANTS)

	conditions: dict[str, dict] = {}
	for key in REQUIRED_CLOSURE_PARTICIPANTS:
		att = seal.attestations.get(key)
		if att is None:
			conditions[key] = {
				"status": "indeterminate",
				"ok": False,
				"reasons": [_("Mandatory closure verification participant '{0}' did not respond.").format(key)],
				"details": {"code": "MISSING_PARTICIPANT"},
			}
		else:
			summary = att.summary or {}
			status = summary.get("status") or ("passed" if att.ok else "impediment")
			reasons = list(summary.get("reasons") or ([] if att.ok else [att.reason]))
			conditions[key] = {
				"status": status,
				"ok": bool(att.ok and status == "passed"),
				"reasons": reasons,
				"details": dict(summary.get("details") or {}),
			}

	rcp_att = seal.attestations.get("receipt_advances")
	if rcp_att is None:
		conditions["advances"]["status"] = "indeterminate"
		conditions["advances"]["ok"] = False
		conditions["advances"]["reasons"].append(
			_("Mandatory closure verification participant '{0}' did not respond.").format("receipt_advances")
		)
	elif not rcp_att.ok or (rcp_att.summary or {}).get("status") != "passed":
		rcp_summary = rcp_att.summary or {}
		rcp_status = rcp_summary.get("status") or "impediment"
		rcp_reasons = list(rcp_summary.get("reasons") or ([rcp_att.reason] if rcp_att.reason else []))
		conditions["advances"]["reasons"].extend(rcp_reasons)
		conditions["advances"]["ok"] = False
		if rcp_status == "indeterminate" or conditions["advances"]["status"] == "indeterminate":
			conditions["advances"]["status"] = "indeterminate"
		else:
			conditions["advances"]["status"] = "impediment"

	can_close = bool(all_ok and all(cond["status"] == "passed" for cond in conditions.values()))
	return {
		"service_contract": service_contract,
		"closing_date": str(closing_dt),
		"currency_quantum": str(quantum),
		"can_close": can_close,
		"conditions": conditions,
	}


@frappe.whitelist(methods=["GET"])
def get_contract_desk_actions(service_contract: str) -> dict:
	doc = frappe.get_doc("Service Contract", service_contract)
	doc.check_permission("read")
	open_contract = doc.docstatus == 1 and doc.status not in ("Closed", "Cancelled")
	can_change = (
		open_contract and doc.status == "Active" and doc.has_permission("write")
		and frappe.has_permission("Contract Service", "write")
	)
	return {
		"open": open_contract,
		"change_category": can_change,
		"add_service": can_change and frappe.has_permission("Contract Service", "create"),
		"close": open_contract and doc.has_permission("write")
			and bool(set(frappe.get_roles()).intersection(_CLOSURE_ROLES)),
	}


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
	try:
		doc.save()
	finally:
		doc.flags._authorized_contract_mutation = False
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


def get_regularization_contract_header(name: str, *, for_update: bool = False):
	"""Owner header lookup and active-lifecycle check for Billing Regularization."""
	if not name:
		return None
	return frappe.db.get_value(
		"Service Contract",
		name,
		["name", "subscriber", "status", "docstatus", "start_date", "end_date", "premises"],
		as_dict=True,
		for_update=for_update,
	)


def is_open_contract(contract_row) -> bool:
	"""Return True when a Service Contract header is submitted and neither Closed nor Cancelled."""
	return bool(
		contract_row
		and cint(contract_row.get("docstatus")) == 1
		and contract_row.get("status") not in ("Closed", "Cancelled")
	)


@frappe.whitelist(methods=["GET"])
def check_premises_occupancy(premises: str, exclude_contract: str | None = None) -> dict:
	"""Owner query checking whether `premises` is already occupied by an active Service Contract."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	frappe.has_permission("Service Contract", "read", throw=True)
	clean_premises = (premises or "").strip()
	if not clean_premises:
		return {"occupied": False, "occupying_contract": None}
	filters: dict = {
		"premises": clean_premises,
		"status": ["not in", ["Closed", "Cancelled"]],
		"docstatus": 1,
	}
	from qota.common.home import can_read_fields

	frappe.has_permission("Premises", "read", doc=clean_premises, throw=True)
	if not can_read_fields("Service Contract", ("name", "premises", "status", "docstatus")):
		raise frappe.PermissionError
	if exclude_contract and frappe.db.exists("Service Contract", exclude_contract):
		frappe.has_permission("Service Contract", "write", doc=exclude_contract, throw=True)
		filters["name"] = ["!=", exclude_contract]
	else:
		frappe.has_permission("Service Contract", "create", throw=True)
	existing = frappe.db.get_value("Service Contract", filters, "name")
	if existing:
		frappe.has_permission("Service Contract", "read", doc=existing, throw=True)
	return {"occupied": bool(existing), "occupying_contract": existing or None}


def is_closed_contract(name, *, lock=False):
	return frappe.db.get_value("Service Contract", name, "status", for_update=lock) == "Closed"


def annual_contracts(start, end):
	"""Include the entire submitted population intersecting this interval, including former occupants."""
	return frappe.db.sql(
		"""SELECT name, start_date, end_date, status='Closed' AS closed
		FROM `tabService Contract` WHERE docstatus=1 AND status!='Cancelled'
		AND start_date<=%s AND (end_date IS NULL OR end_date>=%s)
		ORDER BY name LOCK IN SHARE MODE""", (end, start), as_dict=True)

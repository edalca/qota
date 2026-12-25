# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Independent contracted service entity with controlled lifecycle and immutable history."""

from datetime import date, timedelta

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, getdate, now_datetime, today

from qota.billing.doctype.billing_year.billing_year import lock_calendar, validate_open_service_interval
from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.billing.doctype.service_rate.service_rate import (
	ServiceRateResolutionError,
	resolve_rate_for_day,
)
from qota.common.money import to_decimal
from qota.common.transactions import (
	DocumentWithProtectedChildren,
	ExecutionSeal,
	block_document_rename,
	isolated_savepoint,
	validate_child_row_provenance,
	verify_mandatory_participants,
)
from qota.service_management.doctype.service_contract.service_contract import (
	ServiceContract,
	assert_can_modify_services,
	category_members_for_assignment,
)
from qota.service_management.doctype.service_type_policy_revision.service_type_policy_revision import get_effective_policy_revision


class ServiceHistoryIssueError(Exception):
	"""Raised by Contract Service when accredited service history is missing or ambiguous."""

	def __init__(self, code: str, reason: str, details: str = "", contract_service: str | None = None):
		self.code = code
		self.reason = reason
		self.details = details
		self.contract_service = contract_service
		super().__init__(f"{code}: {reason} ({details})")


def _iter_dates(start: date, end: date):
	cursor = start
	while cursor <= end:
		yield cursor
		cursor += timedelta(days=1)


def active_service_days(service, period_start: date, period_end: date) -> list[dict]:
	"""Resolve active days against the service's accredited interval history."""
	history = sorted(service.plan_history or [], key=lambda row: cint(row.sequence_no))
	if cint(service.has_ambiguous_history) and not any(
		row.event_type == "Historical Ambiguity" and not cint(row.is_accredited) for row in history
	):
		raise ServiceHistoryIssueError(
			"AMBIGUOUS_HISTORY",
			_("Ambiguous Contract Service History"),
			service.ambiguity_notes or _("Service {0} is marked as having ambiguous history.").format(service.name),
			service.name,
		)
	if service.status == "Pending Activation":
		return []
	if not history:
		raise ServiceHistoryIssueError(
			"AMBIGUOUS_HISTORY",
			_("Missing Contract Service History"),
			_("Service {0} has no history records to establish active days.").format(service.name),
			service.name,
		)
	intervals = []
	for row in history:
		start = getdate(row.effective_from) if row.effective_from else None
		end = getdate(row.effective_to) if row.effective_to else None
		if (start is None or start <= period_end) and (end is None or end >= period_start):
			if not cint(row.is_accredited) or row.operational_status == "Unknown" or start is None:
				raise ServiceHistoryIssueError(
					"AMBIGUOUS_HISTORY",
					_("Unaccredited Service Interval"),
					_("Service {0} contains an unaccredited or Unknown history interval.").format(service.name),
					service.name,
				)
			intervals.append((start, end, row))

	active_days = []
	activation = getattr(service, "activation_date", None)
	termination = getattr(service, "end_date", None)
	for day in _iter_dates(period_start, period_end):
		covering = next(
			(row for start, end, row in reversed(intervals) if start <= day and (end is None or day <= end)),
			None,
		)
		if not covering and activation and getdate(activation) <= day and (not termination or day < getdate(termination)):
			raise ServiceHistoryIssueError(
				"AMBIGUOUS_HISTORY",
				_("Unaccredited Service Interval"),
				_("Service {0} has no accredited history for {1}.").format(service.name, day),
				service.name,
			)
		if covering and covering.operational_status == "Active":
			active_days.append(
				{
					"date": day,
					"service_category": covering.service_category or service.service_category,
					"requires_individual_rate": cint(covering.get("requires_individual_rate")),
					"billing_basis": covering.billing_basis or service.billing_basis,
					"meter_id": covering.meter_id or service.meter_id,
				}
			)
	return active_days


REQUIRED_TERMINATION_PARTICIPANTS: tuple[str, ...] = (
	"Service Status Cycle",
	"Debt Ledger Entry",
	"Debt Refinancing",
	"Meter Reading",
)


_PROTECTED_AFTER_CREATE_FIELDS = (
	"service_category",
	"requires_individual_rate",
	"billing_basis",
	"status",
	"activation_date",
	"end_date",
	"meter_id",
	"initial_reading",
	"meter_max_reading",
	"meter_installation_date",
	"has_ambiguous_history",
	"ambiguity_notes",
)

_TERMINATION_ROLES = ("System Manager", "Governance Manager")


def close_previous_history_row(history_rows, transition_date) -> None:
	"""Close the last accredited interval without changing documentary evidence."""
	last = next((row for row in reversed(history_rows or []) if cint(row.is_accredited)), None)
	if not last or last.effective_to:
		return
	t_date = getdate(transition_date)
	if last.effective_from and getdate(last.effective_from) < t_date:
		last.effective_to = add_days(t_date, -1)
	elif last.effective_from:
		last.effective_to = getdate(last.effective_from)
	else:
		last.effective_to = t_date


def validate_history_sequence(history_rows) -> None:
	"""Verify chronological consistency and zero overlaps across accredited history intervals."""
	accredited = [r for r in history_rows if cint(r.is_accredited) and r.effective_from]
	for idx in range(len(accredited)):
		row = accredited[idx]
		start = getdate(row.effective_from)
		end = getdate(row.effective_to) if row.effective_to else None
		if end and end < start:
			frappe.throw(
				_("Contract Service History row {0}: Effective To cannot precede Effective From.").format(
					row.sequence_no or idx + 1
				)
			)
		if idx < len(accredited) - 1:
			next_row = accredited[idx + 1]
			next_start = getdate(next_row.effective_from)
			if next_start < start:
				frappe.throw(_("Contract Service History intervals must be chronological."))
			if end is None or end > next_start:
				frappe.throw(_("Contract Service History accredited intervals cannot overlap."))


class ContractService(DocumentWithProtectedChildren):
	"""Independent service subscription belonging to a Service Contract."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF
		from qota.service_management.doctype.contract_service_history.contract_service_history import (
			ContractServiceHistory,
		)

		activation_date: DF.Date | None
		ambiguity_notes: DF.SmallText | None
		billing_basis: DF.Literal["Flat Rate", "Metered"]
		end_date: DF.Date | None
		full_name: DF.Data | None
		has_ambiguous_history: DF.Check
		initial_reading: DF.Float
		meter_id: DF.Data | None
		meter_installation_date: DF.Date | None
		meter_max_reading: DF.Float
		plan_history: DF.Table[ContractServiceHistory]
		premises: DF.Link | None
		service_category: DF.Link
		service_contract: DF.Link
		service_type: DF.Link
		start_date: DF.Date
		status: DF.Literal["Pending Activation", "Active", "Suspended", "Terminated"]
		subscriber: DF.Link | None
	# end: auto-generated types

	def before_insert(self):
		if not self.flags.get("_migration_mode"):
			start = self.start_date or frappe.db.get_value("Service Contract", self.service_contract, "start_date")
			if start:
				validate_open_service_interval(start)

	def validate(self):
		validate_child_row_provenance(
			self,
			"plan_history",
			"Contract Service History",
			frozen=not self.is_new() and not self.flags.get("_lifecycle_operation"),
		)
		contract = self._lock_and_validate_contract()
		self._validate_type_category_and_modality(contract)
		self._validate_metering_requirements()
		self._enforce_lifecycle_integrity(contract)
		validate_history_sequence(self.plan_history or [])

	def before_rename(self, old, new, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def _lock_and_validate_contract(self) -> dict:
		if not self.service_contract:
			frappe.throw(_("Service Contract is required."))

		rows = frappe.db.sql(
			"""
			SELECT name, docstatus, status, start_date, end_date, subscriber, premises, full_name, service_category
			FROM `tabService Contract`
			WHERE name = %s
			FOR UPDATE
			""",
			(self.service_contract,),
			as_dict=True,
		)
		if not rows:
			frappe.throw(_("Service Contract {0} does not exist.").format(self.service_contract))

		contract = rows[0]
		if (self.is_new() or self.flags.get("_lifecycle_operation")) and not self.flags.get("_migration_mode"):
			if cint(contract.docstatus) == 2 or contract.status in ("Closed", "Cancelled"):
				frappe.throw(
					_("Cannot register or modify services on a {0} Service Contract.").format(
						_(contract.status)
					)
				)

		if not self.start_date:
			self.start_date = contract.start_date or today()

		if contract.start_date and getdate(self.start_date) < getdate(contract.start_date):
			frappe.throw(_("Service Start Date cannot precede the Service Contract start date."))

		self.subscriber = contract.subscriber
		self.full_name = contract.full_name
		self.premises = contract.premises
		return contract

	def _validate_type_category_and_modality(self, contract):
		if self.is_new():
			if not self.flags.get("_contract_assignment") or cint(contract.docstatus) != 1:
				frappe.throw(_("Assign services through the Service Contract."))
			self.service_category = contract.service_category
		if not self.service_category:
			frappe.throw(_("Service Category is required."))

		service_type = frappe.get_doc("Service Type", self.service_type)
		if self.is_new() or self.flags.get("_checking_plan_change"):
			if not cint(service_type.is_active):
				frappe.throw(_("Service Type '{0}' is inactive.").format(service_type.service_name))

		if not service_type.allows_modality(self.billing_basis):
			frappe.throw(
				_("Billing basis '{0}' is not allowed for Service Type '{1}'.").format(
					_(self.billing_basis), service_type.service_name
				)
			)

	def _validate_metering_requirements(self):
		if self.billing_basis == "Metered":
			self.meter_id = " ".join((self.meter_id or "").split())
			if flt(self.initial_reading) < 0 or flt(self.meter_max_reading) < 0:
				frappe.throw(_("Meter readings cannot be negative."))
			if flt(self.meter_max_reading) > 0 and flt(self.meter_max_reading) <= flt(self.initial_reading):
				frappe.throw(_("Meter Max Reading must be greater than Initial Reading."))

			if self.status in ("Active", "Suspended") and not self.flags.get("_migration_mode"):
				if not self.meter_id:
					frappe.throw(_("Meter ID is mandatory for an active Metered service."))

			if self.meter_id and self.status != "Terminated":
				duplicate_meter = frappe.db.exists(
					"Contract Service",
					{
						"meter_id": self.meter_id,
						"status": ["!=", "Terminated"],
						"name": ["!=", self.name or ""],
					},
				)
				if duplicate_meter:
					frappe.throw(
						_("Meter ID '{0}' is already assigned to active Contract Service {1}.").format(
							self.meter_id, duplicate_meter
						)
					)
		elif self.is_new() and not self.flags.get("_migration_mode"):
			self.meter_id = None
			self.initial_reading = 0
			self.meter_max_reading = 0

	def _enforce_lifecycle_integrity(self, contract: dict):
		if self.is_new():
			if self.flags.get("_migration_mode"):
				return
			self.status = "Pending Activation"
			self.activation_date = None
			self.end_date = None
			self.meter_installation_date = None
			self.has_ambiguous_history = 0
			self.ambiguity_notes = None
			self.plan_history = []
			self.append(
				"plan_history",
				{
					"sequence_no": 1,
					"event_type": "Registration",
					"operational_status": "Pending Activation",
					"is_accredited": 1,
					"effective_from": self.start_date,
					"effective_to": None,
					"service_category": self.service_category,
					"requires_individual_rate": self.requires_individual_rate,
					"billing_basis": self.billing_basis,
					"meter_id": self.meter_id if self.billing_basis == "Metered" else None,
					"meter_reading": flt(self.initial_reading) if self.billing_basis == "Metered" else 0,
					"reference_doctype": "Service Contract",
					"reference_name": self.service_contract,
					"actor": frappe.session.user,
					"recorded_at": now_datetime(),
					"notes": _("Initial service registration."),
				},
			)
			return

		previous = frappe.get_doc("Contract Service", self.name)
		if previous.service_contract != self.service_contract:
			frappe.throw(_("Service Contract cannot be changed on an existing Contract Service."))
		if previous.service_type != self.service_type:
			frappe.throw(_("Service Type cannot be changed on an existing Contract Service."))
		if getdate(previous.start_date) != getdate(self.start_date):
			frappe.throw(_("Start Date cannot be changed on an existing Contract Service."))

		if self.flags.get("_lifecycle_operation"):
			return

		for field in _PROTECTED_AFTER_CREATE_FIELDS:
			prev_val = previous.get(field)
			curr_val = self.get(field)
			if field in ("activation_date", "end_date", "meter_installation_date"):
				prev_val = str(getdate(prev_val)) if prev_val else None
				curr_val = str(getdate(curr_val)) if curr_val else None
			elif field in ("initial_reading", "meter_max_reading"):
				prev_val = flt(prev_val)
				curr_val = flt(curr_val)
			elif field in ("has_ambiguous_history", "requires_individual_rate"):
				prev_val = cint(prev_val)
				curr_val = cint(curr_val)
			if prev_val != curr_val:
				frappe.throw(
					_(
						"Field '{0}' cannot be modified directly. Use the controlled lifecycle operations."
					).format(self.meta.get_label(field))
				)

		if _serialize_history(previous.plan_history) != _serialize_history(self.plan_history):
			frappe.throw(_("Contract Service History is append-only and cannot be edited directly."))

	def on_trash(self):
		if self.status != "Pending Activation" or self.activation_date:
			frappe.throw(_("Only a service that has never been activated can be deleted."))
		if any(r.operational_status != "Pending Activation" for r in (self.plan_history or [])):
			frappe.throw(_("Cannot delete a Contract Service with lifecycle history beyond registration."))


def _serialize_history(rows) -> list[tuple]:
	return [
		(
			cint(r.sequence_no),
			r.event_type,
			r.operational_status,
			cint(r.is_accredited),
			str(getdate(r.effective_from)) if r.effective_from else None,
			str(getdate(r.effective_to)) if r.effective_to else None,
			r.service_category,
			cint(r.get("requires_individual_rate")),
			r.billing_basis,
			r.meter_id or "",
			flt(r.meter_reading),
			r.reference_doctype or "",
			r.reference_name or "",
		)
		for r in (rows or [])
	]


def _lock_contract_and_service(service_name: str) -> tuple[dict, ContractService]:
	"""Acquire locks in canonical order: Service Contract -> Contract Service."""
	contract_name = frappe.db.get_value("Contract Service", service_name, "service_contract")
	if not contract_name:
		frappe.throw(_("Contract Service {0} not found.").format(service_name))

	contract_rows = frappe.db.sql(
		"""
		SELECT name, docstatus, status, start_date, end_date
		FROM `tabService Contract`
		WHERE name = %s
		FOR UPDATE
		""",
		(contract_name,),
		as_dict=True,
	)
	if not contract_rows:
		frappe.throw(_("Service Contract {0} not found.").format(contract_name))

	service_doc = frappe.get_doc("Contract Service", service_name, for_update=True)
	return contract_rows[0], service_doc


def _validate_transition_date(service_doc: ContractService, transition_date, label: str) -> object:
	if not transition_date:
		frappe.throw(_("{0} is required.").format(_(label)))
	t_date = getdate(transition_date)
	if t_date < getdate(service_doc.start_date):
		frappe.throw(_("{0} cannot precede the service Start Date.").format(_(label)))
	last = next((row for row in reversed(service_doc.plan_history or []) if cint(row.is_accredited)), None)
	if last:
		if last.effective_from and t_date < getdate(last.effective_from):
			frappe.throw(
				_("{0} ({1}) cannot precede the latest history interval start ({2}).").format(
					_(label), t_date, last.effective_from
				)
			)
	return t_date


def _append_history(
	service_doc: ContractService,
	*,
	event_type: str,
	operational_status: str,
	effective_from,
	meter_reading: float = 0.0,
	reference_doctype: str | None = None,
	reference_name: str | None = None,
	notes: str | None = None,
) -> None:
	validate_open_service_interval(effective_from)
	close_previous_history_row(service_doc.plan_history, effective_from)
	next_seq = max((cint(r.sequence_no) for r in (service_doc.plan_history or [])), default=0) + 1
	service_doc.append(
		"plan_history",
		{
			"sequence_no": next_seq,
			"event_type": event_type,
			"operational_status": operational_status,
			"is_accredited": 1,
			"effective_from": getdate(effective_from),
			"effective_to": None,
			"service_category": service_doc.service_category,
			"requires_individual_rate": service_doc.requires_individual_rate,
			"billing_basis": service_doc.billing_basis,
			"meter_id": service_doc.meter_id if service_doc.billing_basis == "Metered" else None,
			"meter_reading": flt(meter_reading),
			"reference_doctype": reference_doctype or "Contract Service",
			"reference_name": reference_name or service_doc.name,
			"actor": frappe.session.user,
			"recorded_at": now_datetime(),
			"notes": (notes or "").strip() or None,
		},
	)


def validate_service_rate(service, effective_date, *, category=None, requires_individual_rate=None):
	"""Use Service Rate's authoritative rate selection for the service's effective date."""
	service_type = frappe.get_doc("Service Type", service.service_type)
	get_effective_policy_revision(service.service_type, effective_date)
	try:
		return resolve_rate_for_day(
			service_type=service.service_type,
			service_category=category or service.service_category,
			service_contract=service.service_contract,
			contract_service=service.name,
			billing_basis=service.billing_basis,
			target_date=getdate(effective_date),
			requires_individual_rate=bool(
				service.requires_individual_rate if requires_individual_rate is None else requires_individual_rate
			),
		)
	except ServiceRateResolutionError as exc:
		frappe.throw(
			_("Cannot assign or activate service {0}: {1}").format(service_type.service_name, exc.details)
		)


def register_contract_service(contract, service_type, billing_basis, effective_date, *, additional=False,
                              require_rate=False):
	"""Create the native service record and activate it when no operational condition is outstanding."""
	service = frappe.new_doc("Contract Service")
	service.update({
		"service_contract": contract.name,
		"service_type": service_type,
		"service_category": contract.service_category,
		"billing_basis": billing_basis,
		"start_date": effective_date,
		"requires_individual_rate": int(additional),
	})
	type_doc = frappe.get_doc("Service Type", service_type)
	type_doc.check_permission("read")
	can_activate = billing_basis == "Flat Rate" and not cint(type_doc.requires_connection_charge)
	if require_rate or can_activate:
		validate_service_rate(service, effective_date)
	service.flags._contract_assignment = True
	service.insert()
	if can_activate:
		activate_service(service.name, str(effective_date))
		service.reload()
	return service


def set_contract_category(service, category, effective_date, *, additional, log_name):
	"""Record a contract-directed category change without replacing the service."""
	service.check_permission("write")
	effective_date = _validate_transition_date(service, effective_date, "Effective Date")
	service.service_category = category
	service.requires_individual_rate = int(additional)
	_append_history(
		service, event_type="Category Change", operational_status=service.status,
		effective_from=effective_date, meter_reading=service.initial_reading,
		reference_doctype="Service Contract Log", reference_name=log_name,
	)
	service.flags._lifecycle_operation = True
	service.save()


def category_on_date(service_name, effective_date):
	"""Return the contractual category recorded in the service's dated history."""
	return frappe.db.get_value(
		"Contract Service History",
		filters=[
			["parent", "=", service_name], ["parenttype", "=", "Contract Service"],
			["parentfield", "=", "plan_history"], ["is_accredited", "=", 1],
			["effective_from", "<=", getdate(effective_date)],
		],
		fieldname="service_category",
		order_by="effective_from desc, sequence_no desc",
	) or frappe.db.get_value("Contract Service", service_name, "service_category")


@frappe.whitelist(methods=["POST"])
def update_pending_service(
	contract_service: str,
	service_category: str | None = None,
	billing_basis: str | None = None,
	meter_id: str | None = None,
	initial_reading: float | str | None = None,
	meter_max_reading: float | str | None = None,
) -> dict:
	"""Update plan attributes on a Contract Service while still Pending Activation."""
	doc = frappe.get_doc("Contract Service", contract_service)
	doc.check_permission("write")

	contract, doc = _lock_contract_and_service(contract_service)
	doc.check_permission("write")
	if doc.status != "Pending Activation":
		frappe.throw(_("Only services in 'Pending Activation' can be edited before activation."))

	if service_category and service_category != doc.service_category:
		frappe.throw(_("Change the category through the Service Contract."))
	if billing_basis:
		doc.billing_basis = billing_basis
	if doc.billing_basis == "Metered":
		if meter_id is not None:
			doc.meter_id = meter_id
		if initial_reading is not None:
			doc.initial_reading = flt(initial_reading)
		if meter_max_reading is not None:
			doc.meter_max_reading = flt(meter_max_reading)
	else:
		doc.meter_id = None
		doc.initial_reading = 0
		doc.meter_max_reading = 0

	if doc.plan_history:
		latest = doc.plan_history[-1]
		latest.billing_basis = doc.billing_basis
		latest.meter_id = doc.meter_id
		latest.meter_reading = flt(doc.initial_reading) if doc.billing_basis == "Metered" else 0
		latest.actor = frappe.session.user
		latest.recorded_at = now_datetime()

	doc.flags._lifecycle_operation = True
	doc.flags._checking_plan_change = True
	doc.save()
	return doc.as_dict()


def _activation_charge_status(doc, *, lock=False) -> tuple[bool, str | None]:
	if not frappe.db.get_value("Service Type", doc.service_type, "requires_connection_charge", for_update=lock):
		return False, None
	bill = frappe.db.get_value(
		"Connection Bill", {"contract_service": doc.name, "docstatus": 1},
		["name", "status", "amount"], as_dict=True, for_update=lock,
	)
	if not bill:
		return True, _(
			"Direct activation is unavailable: Contract Service {0} requires a paid Connection Bill (connection charge)."
		).format(doc.name)
	quantum, _precision = get_currency_quantum()
	if to_decimal(bill.amount, quantum) >= quantum:
		balance = frappe.db.get_value(
			"Debt Ledger Entry",
			{"reference_doctype": "Connection Bill", "reference_name": bill.name, "docstatus": ["!=", 2]},
			"outstanding_amount", for_update=lock,
		)
		if bill.status != "Paid" or balance is None or to_decimal(balance, quantum) >= quantum:
			return True, _(
				"Connection Bill {0} (connection charge) must be paid in full before activating Contract Service {1}."
			).format(bill.name, doc.name)
	elif bill.status != "Paid":
		return True, _(
			"Connection Bill {0} (connection charge) must be confirmed as Paid before activating Contract Service {1}."
		).format(bill.name, doc.name)
	return True, None


def _requires_final_reading(doc) -> bool:
	return doc.status == "Active" and doc.billing_basis == "Metered"


@frappe.whitelist(methods=["GET"])
def get_contract_service_actions(contract_service: str) -> dict:
	doc = frappe.get_doc("Contract Service", contract_service)
	doc.check_permission("read")
	contract = frappe.get_doc("Service Contract", doc.service_contract)
	contract.check_permission("read")
	editable = doc.has_permission("write")
	pending = editable and doc.status == "Pending Activation" and contract.status == "Active" and contract.docstatus == 1
	requires_charge, blocker = _activation_charge_status(doc) if pending else (False, None)
	return {
		"edit_pending": pending,
		"activate": pending and not blocker,
		"create_connection_bill": pending and requires_charge and frappe.has_permission("Connection Bill", "create")
			and not frappe.db.exists("Connection Bill", {"contract_service": doc.name, "docstatus": ["!=", 2]}),
		"change_plan": editable and doc.status in ("Active", "Suspended"),
		"terminate": editable and contract.has_permission("write") and doc.status != "Terminated"
			and contract.docstatus != 2 and contract.status not in ("Closed", "Cancelled")
			and bool(set(frappe.get_roles()).intersection(_TERMINATION_ROLES)),
		"requires_final_reading": _requires_final_reading(doc),
	}


@frappe.whitelist(methods=["POST"])
def activate_service(
	contract_service: str,
	activation_date: str | None = None,
	meter_id: str | None = None,
	initial_reading: float | str | None = None,
	meter_max_reading: float | str | None = None,
	notes: str | None = None,
) -> dict:
	"""Activate a Pending Activation Contract Service after the parent contract is formalized."""
	lock_calendar()
	doc = frappe.get_doc("Contract Service", contract_service)
	doc.check_permission("write")

	contract, doc = _lock_contract_and_service(contract_service)
	doc.check_permission("write")
	if cint(contract.docstatus) != 1 or contract.status != "Active":
		frappe.throw(_("A submitted Active Service Contract is required before activating a service."))
	if doc.status != "Pending Activation":
		frappe.throw(_("Only services in 'Pending Activation' can be activated."))

	requires_charge, blocker = _activation_charge_status(doc, lock=True)
	if blocker:
		frappe.throw(blocker)

	eff_date = _validate_transition_date(doc, activation_date or doc.start_date, "Activation Date")
	validate_open_service_interval(eff_date)
	if meter_id is not None and doc.billing_basis == "Metered":
		doc.meter_id = meter_id
	if initial_reading is not None and doc.billing_basis == "Metered":
		doc.initial_reading = flt(initial_reading)
	if meter_max_reading is not None and doc.billing_basis == "Metered":
		doc.meter_max_reading = flt(meter_max_reading)

	validate_service_rate(doc, eff_date)
	doc.status = "Active"
	doc.activation_date = eff_date
	if doc.billing_basis == "Metered":
		if not cint(frappe.db.get_single_value("Billing Settings", "reading_window_days") or 0):
			frappe.throw(
				_("Cannot activate a Metered service while Billing Settings Reading Window (Days) is 0.")
			)
		doc.meter_installation_date = eff_date

	_append_history(
		doc,
		event_type="Activation",
		operational_status="Active",
		effective_from=eff_date,
		meter_reading=flt(doc.initial_reading) if doc.billing_basis == "Metered" else 0,
		reference_doctype="Service Contract",
		reference_name=doc.service_contract,
		notes=notes or _("Service activated."),
	)

	doc.flags._lifecycle_operation = True
	doc.flags._checking_plan_change = True
	doc.save()
	return doc.as_dict()


@frappe.whitelist(methods=["POST"])
def change_service_plan(
	contract_service: str,
	effective_date: str,
	service_category: str | None = None,
	billing_basis: str | None = None,
	meter_id: str | None = None,
	initial_reading: float | str | None = None,
	meter_max_reading: float | str | None = None,
	notes: str = "",
) -> dict:
	"""Record an audited modality or meter change without creating a new contract."""
	validate_open_service_interval(effective_date)
	doc = frappe.get_doc("Contract Service", contract_service)
	doc.check_permission("write")

	clean_notes = (notes or "").strip()
	if not clean_notes:
		frappe.throw(_("Notes / justification are required for a service plan change."))

	contract, doc = _lock_contract_and_service(contract_service)
	doc.check_permission("write")
	if cint(contract.docstatus) != 1 or contract.status != "Active":
		frappe.throw(_("Service plan changes require a submitted Active Service Contract."))
	if doc.status not in ("Active", "Suspended"):
		frappe.throw(
			_("Plan changes are only permitted on Active or Suspended services, not '{0}'.").format(
				_(doc.status)
			)
		)

	eff_date = _validate_transition_date(doc, effective_date, "Effective Date")

	if service_category and service_category != doc.service_category:
		frappe.throw(_("Change the category through the Service Contract."))
	new_basis = billing_basis or doc.billing_basis
	new_meter = " ".join((meter_id if meter_id is not None else (doc.meter_id or "")).split())
	if new_basis == "Flat Rate" and billing_basis == "Flat Rate":
		new_meter = ""

	basis_changed = new_basis != doc.billing_basis
	meter_changed = new_basis == "Metered" and new_meter != (doc.meter_id or "")

	if not (basis_changed or meter_changed):
		frappe.throw(_("Specify a change in billing basis or meter."))

	if basis_changed and meter_changed:
		event_type = "Plan Change"
	elif basis_changed:
		event_type = "Modality Change"
	else:
		event_type = "Meter Change"

	doc.billing_basis = new_basis
	if new_basis == "Metered":
		if not cint(frappe.db.get_single_value("Billing Settings", "reading_window_days") or 0):
			frappe.throw(
				_("Cannot change to Metered billing while Billing Settings Reading Window (Days) is 0.")
			)
		doc.meter_id = new_meter
		if initial_reading is not None:
			doc.initial_reading = flt(initial_reading)
		if meter_max_reading is not None:
			doc.meter_max_reading = flt(meter_max_reading)
		if basis_changed or meter_changed:
			doc.meter_installation_date = eff_date
		reading_snapshot = flt(initial_reading if initial_reading is not None else doc.initial_reading)
	else:
		doc.meter_id = None
		doc.initial_reading = 0
		doc.meter_max_reading = 0
		doc.meter_installation_date = None
		reading_snapshot = 0.0

	validate_service_rate(doc, eff_date)
	_append_history(
		doc,
		event_type=event_type,
		operational_status=doc.status,
		effective_from=eff_date,
		meter_reading=reading_snapshot,
		reference_doctype="Contract Service",
		reference_name=doc.name,
		notes=clean_notes,
	)

	doc.flags._lifecycle_operation = True
	doc.flags._checking_plan_change = True
	doc.save()
	return doc.as_dict()


def suspend_service(
	contract_service: str,
	effective_date: str,
	reason: str,
	reference_doctype: str | None = None,
	reference_name: str | None = None,
	final_reading: float | str | None = None,
	notes: str | None = None,
	administrative_reason: str | None = None,
) -> dict:
	"""Suspend an individual Active Contract Service without suspending the parent contract."""
	validate_open_service_interval(effective_date)
	doc = frappe.get_doc("Contract Service", contract_service)
	doc.check_permission("write")

	contract, doc = _lock_contract_and_service(contract_service)
	doc.check_permission("write")
	if cint(contract.docstatus) != 1 or contract.status != "Active":
		frappe.throw(_("Only services on an Active Service Contract can be suspended."))
	if doc.status != "Active":
		frappe.throw(_("Only an Active service can be suspended (current: {0}).").format(_(doc.status)))

	st = frappe.get_doc("Service Type", doc.service_type)
	if not st.allows_suspension_reason(reason, effective_date, administrative_reason):
		frappe.throw(
			_("Service Type '{0}' does not permit suspension for reason '{1}'.").format(
				st.service_name, _(reason)
			)
		)

	eff_date = _validate_transition_date(doc, effective_date, "Suspension Date")
	doc.status = "Suspended"
	_append_history(
		doc,
		event_type="Suspension",
		operational_status="Suspended",
		effective_from=eff_date,
		meter_reading=flt(final_reading or 0),
		reference_doctype=reference_doctype or "Contract Service",
		reference_name=reference_name or doc.name,
		notes=notes or _("Service suspended ({0}).").format(_(reason)),
	)

	doc.flags._lifecycle_operation = True
	doc.save()
	return doc.as_dict()


def reconnect_service(
	contract_service: str,
	effective_date: str,
	reference_doctype: str | None = None,
	reference_name: str | None = None,
	initial_reading: float | str | None = None,
	notes: str | None = None,
) -> dict:
	"""Restore an individual Suspended Contract Service back to Active."""
	doc = frappe.get_doc("Contract Service", contract_service)
	doc.check_permission("write")

	if not effective_date:
		frappe.throw(_("Effective Date is required."))
	if getdate(effective_date) > getdate(today()):
		frappe.throw(_("Effective Date must be between contract start and today."))
	validate_open_service_interval(getdate(effective_date))
	contract, doc = _lock_contract_and_service(contract_service)
	doc.check_permission("write")
	if cint(contract.docstatus) != 1 or contract.status != "Active":
		frappe.throw(_("Only services on an Active Service Contract can be reconnected."))
	if doc.status != "Suspended":
		frappe.throw(_("Only a Suspended service can be reconnected (current: {0}).").format(_(doc.status)))

	eff_date = _validate_transition_date(doc, effective_date, "Reconnection Date")
	try:
		active_service_days(doc, eff_date, getdate(today()))
	except ServiceHistoryIssueError as exc:
		frappe.throw(exc.details)
	doc.run_method("validate_service_reconnection", effective_date=eff_date)
	doc.status = "Active"
	_append_history(
		doc,
		event_type="Reconnection",
		operational_status="Active",
		effective_from=eff_date,
		meter_reading=flt(initial_reading or 0),
		reference_doctype=reference_doctype or "Contract Service",
		reference_name=reference_name or doc.name,
		notes=notes or _("Service reconnected."),
	)

	doc.flags._lifecycle_operation = True
	doc.save()
	return doc.as_dict()


def prepare_service_termination(
	contract_service: str,
	end_date: str,
	reason: str,
	*,
	service_contract: str | None = None,
):
	"""Authorize termination and acquire the contract and service locks for its coordinator."""
	if not any(role in frappe.get_roles() for role in _TERMINATION_ROLES):
		frappe.throw(_("Only System Manager or Governance Manager can terminate a service."), frappe.PermissionError)

	doc = frappe.get_doc("Contract Service", contract_service)
	doc.check_permission("write")

	clean_reason = (reason or "").strip()
	if not clean_reason:
		frappe.throw(_("A termination reason is required."))

	contract, doc = _lock_contract_and_service(contract_service)
	doc.check_permission("write")
	frappe.get_doc("Service Contract", contract.name).check_permission("write")
	if service_contract is not None and str(service_contract).strip() != contract.name:
		frappe.throw(
			_("Contract Service {0} does not belong to Service Contract {1}.").format(
				doc.name, service_contract
			)
		)
	if cint(contract.docstatus) == 2 or contract.status in ("Closed", "Cancelled"):
		frappe.throw(
			_("Cannot register or modify services on a {0} Service Contract.").format(
				_(contract.status)
			)
		)
	if doc.status == "Terminated":
		frappe.throw(_("Contract Service {0} is already Terminated.").format(doc.name))

	eff_date = _validate_transition_date(doc, end_date, "Termination Date")

	return contract, doc, eff_date, clean_reason


def complete_service_termination(
	doc: ContractService, eff_date, clean_reason: str, final_reading: float | str | None,
) -> dict:
	"""Persist history and status after the coordinator has cleared all gates under lock."""
	doc.status = "Terminated"
	doc.end_date = eff_date
	_append_history(
		doc,
		event_type="Termination",
		operational_status="Terminated",
		effective_from=eff_date,
		meter_reading=flt(final_reading or 0),
		reference_doctype="Contract Service",
		reference_name=doc.name,
		notes=clean_reason,
	)

	doc.flags._lifecycle_operation = True
	doc.save()
	return doc.as_dict()


# ---------------------------------------------------------------------------
# Service Contract Lifecycle Reactions & Controlled Service Management RPCs
# ---------------------------------------------------------------------------


def on_service_contract_submit(contract_doc, method=None) -> None:
	"""Create independent Contract Service records for the contract's category members."""
	members = getattr(contract_doc.flags, "category_members", None)
	if members is None:
		members = category_members_for_assignment(contract_doc.service_category)
	for member in members:
		register_contract_service(contract_doc, member.service_type, member.billing_basis, contract_doc.start_date)


def on_service_contract_before_cancel(contract_doc, method=None) -> None:
	"""Veto Service Contract cancellation while any Contract Service records exist."""
	active_services = frappe.get_all(
		"Contract Service",
		filters={
			"service_contract": contract_doc.name,
			"status": ["!=", "Pending Activation"],
		},
		pluck="name",
	)
	if active_services:
		frappe.throw(
			_(
				"Cannot cancel Service Contract {0} because it has services beyond Pending Activation: {1}."
			).format(contract_doc.name, ", ".join(active_services[:5]))
		)

	pending_services = frappe.get_all(
		"Contract Service",
		filters={"service_contract": contract_doc.name},
		pluck="name",
	)
	if pending_services:
		frappe.throw(
			_(
				"Delete or terminate pending Contract Service records ({0}) before cancelling this contract."
			).format(", ".join(pending_services[:5]))
		)


def evaluate_closure_gate_services(
	contract_doc,
	method=None,
	*,
	seal: ExecutionSeal,
	contract: dict,
	closing_dt: date,
	quantum=None,
	lock: bool = False,
) -> None:
	"""Closure Gate 1 (services): verify all contracted services are Terminated <= closing_dt."""
	for_update = " FOR UPDATE" if lock else ""
	services = frappe.db.sql(
		f"""
		SELECT
			name, service_type, service_category, billing_basis, status,
			start_date, activation_date, end_date, has_ambiguous_history, ambiguity_notes
		FROM `tabContract Service`
		WHERE service_contract = %s
		ORDER BY name ASC
		{for_update}
		""",
		(contract.name,),
		as_dict=True,
	)
	if services:
		names = tuple(s.name for s in services)
		frappe.db.sql(
			f"""
			SELECT parent, sequence_no
			FROM `tabContract Service History`
			WHERE parent IN %s
			ORDER BY parent ASC, sequence_no ASC
			{for_update}
			""",
			(names,),
		)

	reasons: list[str] = []
	indeterminate = False

	if not services:
		has_legacy_activity = bool(
			contract.service_category
			and (
				frappe.db.exists("Monthly Bill", {"service_contract": contract.name})
				or frappe.db.exists("Service Suspension", {"service_contract": contract.name})
				or frappe.db.exists("Service Reconnection", {"service_contract": contract.name})
				or frappe.db.exists("Connection Bill", {"service_contract": contract.name, "docstatus": ["<", 2]})
				or frappe.db.exists("Meter Reading", {"service_contract": contract.name, "docstatus": ["<", 2]})
			)
		)
		if has_legacy_activity:
			seal.record(
				"services",
				ok=False,
				reason=_(
					"Contract {0} has legacy service activity without Contract Service records; "
					"migrate service coverage before closing."
				).format(contract.name),
				summary={"status": "indeterminate", "reasons": [
					_(
						"Contract {0} has legacy service activity without Contract Service records; "
						"migrate service coverage before closing."
					).format(contract.name)
				]},
			)
			return
		seal.record("services", ok=True, summary={"status": "passed", "reasons": [], "details": {}})
		return

	for svc in services:
		if cint(svc.has_ambiguous_history):
			indeterminate = True
			reasons.append(
				_("Contract Service {0} has ambiguous history that must be resolved before closure.").format(
					svc.name
				)
			)
		if svc.status != "Terminated":
			reasons.append(
				_("Contract Service {0} is in '{1}' status and must be Terminated.").format(
					svc.name, _(svc.status)
				)
			)
		elif not svc.end_date:
			indeterminate = True
			reasons.append(_("Terminated Contract Service {0} is missing its End Date.").format(svc.name))
		elif getdate(svc.end_date) > closing_dt:
			reasons.append(
				_("Contract Service {0} termination date ({1}) cannot be after closing date ({2}).").format(
					svc.name, svc.end_date, closing_dt
				)
			)

	if not reasons:
		seal.record(
			"services",
			ok=True,
			summary={"status": "passed", "reasons": [], "details": {"service_count": len(services)}},
		)
	else:
		status = "indeterminate" if indeterminate else "impediment"
		seal.record(
			"services",
			ok=False,
			reason="; ".join(reasons),
			summary={"status": status, "reasons": reasons, "details": {}},
		)


def _editable_contract(name: str, effective_date: str):
	validate_open_service_interval(effective_date)
	contract, effective = assert_can_modify_services(name, effective_date)
	contract.run_method("validate_contract_service_edit", contract=contract, effective_date=effective)
	if frappe.db.get_value(
		"Monthly Bill",
		{"service_contract": name, "docstatus": 1, "end_date": [">=", effective]},
		"name",
		for_update=True,
	):
		frappe.throw(_("Effective Date intersects a confirmed Monthly Bill for contract {0}.").format(name))
	return contract, effective


def _locked_services(contract, service_type=None):
	filters = {"service_contract": contract.name}
	if service_type:
		filters["service_type"] = service_type
	return frappe.db.get_values(
		"Contract Service",
		filters,
		["name", "service_type", "status", "end_date", "requires_individual_rate"],
		as_dict=True,
		order_by="name asc",
		for_update=True,
	)


def _register_assignment(contract, service_type, billing_basis, effective, *, additional, rows):
	if any(row.status != "Terminated" for row in rows):
		frappe.throw(
			_("Service Type {0} already has a current service on contract {1}.").format(service_type, contract.name)
		)
	if any(row.end_date and getdate(row.end_date) > effective for row in rows):
		frappe.throw(_("Effective Date cannot precede a previous termination."))
	service = register_contract_service(
		contract,
		service_type,
		billing_basis,
		effective,
		additional=additional,
		require_rate=True,
	)
	contract.add_log_entry(
		"Service Added",
		"service_type",
		_("Contract service assigned."),
		op_date=effective,
		reference_doctype="Contract Service",
		reference_name=service.name,
	)
	return {"name": service.name, "status": service.status}


@frappe.whitelist(methods=["POST"])
def add_contract_service(
	service_contract: str,
	service_type: str,
	effective_date: str,
	billing_basis: str | None = None,
):
	contract, effective = _editable_contract(service_contract, effective_date)
	category = frappe.get_doc("Service Category", contract.service_category, for_update=True)
	category.check_permission("read")
	member = next((row for row in category.members if row.service_type == service_type), None)
	basis = member.billing_basis if member else billing_basis
	if not basis:
		frappe.throw(_("Billing Basis is required."))
	return _register_assignment(
		contract,
		service_type,
		basis,
		effective,
		additional=not member,
		rows=_locked_services(contract, service_type),
	)


@frappe.whitelist(methods=["POST"])
def change_contract_category(
	service_contract: str,
	new_category: str,
	effective_date: str,
	reason: str,
	decisions=None,
):
	contract, effective = _editable_contract(service_contract, effective_date)
	previous = contract.service_category
	if previous == new_category:
		frappe.throw(_("Select a different category."))
	reason = (reason or "").strip()
	if not reason:
		frappe.throw(_("A reason is required."))
	members = {row.service_type: row for row in category_members_for_assignment(new_category)}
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
					row.name,
					str(effective),
					reason,
					decision.get("final_reading"),
					contract.name,
				)
				continue
			if decision.get("action") != "Keep":
				frappe.throw(_("Choose whether to keep or terminate service {0}.").format(row.name))
		service = frappe.get_doc("Contract Service", row.name, for_update=True)
		service.check_permission("write")
		validate_service_rate(service, effective, category=new_category, requires_individual_rate=additional)
		remaining.append((service, additional))

	log = contract.apply_category_change(new_category, effective, reason)
	for service, additional in remaining:
		set_contract_category(service, new_category, effective, additional=additional, log_name=log.name)
	for service_type in sorted(members.keys() - current):
		member = members[service_type]
		_register_assignment(
			contract,
			service_type,
			member.billing_basis,
			effective,
			additional=False,
			rows=[row for row in services if row.service_type == service_type],
		)
	return {"service_category": new_category, "log": log.name}


@frappe.whitelist(methods=["POST"])
def bulk_category_service(
	service_category: str,
	service_type: str,
	operation: str,
	effective_date: str,
	service_contracts=None,
	all_matching=False,
	preview=True,
	reason=None,
	final_readings=None,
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
		names = frappe.get_list(
			"Service Contract",
			filters={"service_category": service_category, "docstatus": 1, "status": "Active"},
			order_by="name asc",
			pluck="name",
			limit_page_length=0,
		)
	if not isinstance(names, list) or any(not isinstance(name, str) or not name for name in names):
		frappe.throw(_("Select Service Contracts."))
	readings = frappe.parse_json(final_readings) or {}
	if not isinstance(readings, dict):
		frappe.throw(_("Invalid closing meter readings."))

	results = []
	for name in sorted(set(names)):
		if preview:
			try:
				with isolated_savepoint("qota_service_preview"):
					result = _execute_bulk_category_entry(
						name, service_category, service_type, operation, effective_date,
						all_matching=bool(cint(all_matching)), reason=reason, readings=readings,
					)
					if result is not None:
						results.append(result)
					raise _PreviewRollback()
			except _PreviewRollback:
				pass
			except (frappe.ValidationError, frappe.PermissionError) as exc:
				frappe.clear_last_message()
				results.append({"service_contract": name, "error": str(exc) or _("Permission denied.")})
		else:
			result = _execute_bulk_category_entry(
				name, service_category, service_type, operation, effective_date,
				all_matching=bool(cint(all_matching)), reason=reason, readings=readings,
			)
			if result is not None:
				results.append(result)
	return results


class _PreviewRollback(Exception):
	pass


def _execute_bulk_category_entry(
	name: str,
	service_category: str,
	service_type: str,
	operation: str,
	effective_date: str,
	*,
	all_matching: bool,
	reason: str | None,
	readings: dict,
):
	contract, effective = _editable_contract(name, effective_date)
	if contract.service_category != service_category:
		frappe.throw(_("Contract {0} does not belong to the selected category.").format(name))
	rows = _locked_services(contract, service_type)
	current = next((row for row in rows if row.status != "Terminated"), None)
	if operation == "Add":
		members = {row.service_type: row for row in category_members_for_assignment(service_category)}
		if service_type not in members:
			frappe.throw(_("Only included services can be assigned to a category selection."))
		if all_matching and current:
			return None
		result = _register_assignment(
			contract,
			service_type,
			members[service_type].billing_basis,
			effective,
			additional=False,
			rows=rows,
		)
	else:
		if not current:
			if all_matching:
				return None
			frappe.throw(_("Contract {0} has no current service of this type.").format(name))
		result = terminate_service(current.name, str(effective), reason, readings.get(name), name)
	return {"service_contract": name, "status": result["status"]}


@frappe.whitelist(methods=["POST"])
def terminate_service(
	contract_service: str,
	end_date: str,
	reason: str,
	final_reading: float | str | None = None,
	service_contract: str | None = None,
) -> dict:
	"""Permanently terminate a Contract Service with fail-closed multi-owner coordination."""
	validate_open_service_interval(end_date)
	contract, doc, eff_date, clean_reason = prepare_service_termination(
		contract_service,
		end_date,
		reason,
		service_contract=service_contract,
	)

	was_suspended = doc.status == "Suspended"
	was_active_metered = _requires_final_reading(doc)

	# Fail-closed validation & pre-termination recording (Meter Reading runs while CS is still Active)
	seal = ExecutionSeal(
		doctype="Contract Service",
		name=doc.name,
		action="terminate_service",
		version=str(doc.modified),
	)
	doc.run_method(
		"validate_service_termination",
		seal=seal,
		contract=contract,
		was_suspended=was_suspended,
		was_active_metered=was_active_metered,
		eff_date=eff_date,
		clean_reason=clean_reason,
		final_reading=final_reading,
	)
	ok, blockers = verify_mandatory_participants(seal, REQUIRED_TERMINATION_PARTICIPANTS)
	if not ok:
		frappe.throw("\n".join(b["message"] for b in blockers))

	# Post-validation operational reaction (closes executed SSC cycles as Closed by Termination)
	doc.run_method(
		"on_service_terminating",
		contract=contract,
		eff_date=eff_date,
		clean_reason=clean_reason,
	)
	return complete_service_termination(doc, eff_date, clean_reason, final_reading)


@frappe.whitelist(methods=["GET"])
def get_contract_services_overview(service_contract: str) -> list[dict]:
	"""Return Contract Service records linked to a Service Contract after permission checks."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	doc = frappe.get_doc("Service Contract", service_contract)
	doc.check_permission("read")
	frappe.has_permission("Contract Service", "read", throw=True)

	permitted = frappe.get_list(
		"Contract Service",
		filters={"service_contract": doc.name},
		pluck="name",
		limit_page_length=0,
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


def get_active_contract_service_names(service_contract: str) -> set[str]:
	"""Owner query returning active Contract Service identifiers for a Service Contract."""
	if not service_contract:
		return set()
	return set(
		frappe.get_all(
			"Contract Service",
			filters={"service_contract": service_contract, "status": "Active"},
			pluck="name",
		)
		or ()
	)


@frappe.whitelist(methods=["GET"])
def preview_category_change_decisions(service_contract: str, new_category: str) -> dict:
	"""Owner preview returning included category services and existing services requiring keep/terminate decisions."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	from qota.service_management.doctype.service_category.service_category import (
		get_category_services,
	)

	members = get_category_services(new_category)
	services = get_contract_services_overview(service_contract)
	included = {row["service_type"] for row in (members or [])}
	decisions = []
	for svc in services or []:
		if (
			svc.get("status") != "Terminated"
			and not cint(svc.get("requires_individual_rate"))
			and svc.get("service_type") not in included
		):
			decisions.append(
				{
					**svc,
					"requires_closing_reading": bool(
						svc.get("status") == "Active" and svc.get("billing_basis") == "Metered"
					),
				}
			)
	return {"members": members or [], "decisions": decisions}


def suspended_contracts(services):
	"""Return fully and partially suspended contracts among provisioned services."""
	suspended = {row.service_contract for row in services if row.status == "Suspended"}
	active = {row.service_contract for row in services if row.status == "Active"}
	return suspended - active, suspended & active


def annual_services(contracts):
	"""Load the same service and history evidence used to resolve active service days."""
	if not contracts:
		return []
	services = frappe.db.sql(
		"""SELECT name, service_contract, status, activation_date, end_date, has_ambiguous_history,
			ambiguity_notes, service_category, billing_basis, meter_id
		FROM `tabContract Service` WHERE service_contract IN %s ORDER BY name LOCK IN SHARE MODE""",
		(contracts,), as_dict=True)
	by_name = {s.name: s for s in services}
	for service in services:
		service.plan_history = []
	if services:
		for row in frappe.db.sql(
			"""SELECT parent, sequence_no, event_type, is_accredited, operational_status, effective_from,
				effective_to, service_category, requires_individual_rate, billing_basis, meter_id
			FROM `tabContract Service History` WHERE parent IN %s AND parenttype='Contract Service'
			AND parentfield='plan_history' ORDER BY parent, sequence_no LOCK IN SHARE MODE""",
			(list(by_name),), as_dict=True):
			by_name[row.parent].plan_history.append(row)
	return services

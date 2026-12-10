# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Independent contracted service entity with controlled lifecycle and immutable history."""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, flt, getdate, now_datetime, today

from qota.service_management.doctype.service_type.service_type import get_effective_policy_revision
from qota.common.money import get_currency_quantum, to_decimal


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


class ContractService(Document):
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

	def validate(self):
		contract = self._lock_and_validate_contract()
		self._validate_type_category_and_modality(contract)
		self._validate_metering_requirements()
		self._enforce_lifecycle_integrity(contract)
		validate_history_sequence(self.plan_history or [])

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
	"""Use the same rate selection that will price the service's accrued days."""
	from qota.billing.engine import resolve_rate_for_day
	from qota.billing.periods import BillingIssueError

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
	except BillingIssueError as exc:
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
	doc = frappe.get_doc("Contract Service", contract_service)
	doc.check_permission("write")

	contract, doc = _lock_contract_and_service(contract_service)
	doc.check_permission("write")
	if cint(contract.docstatus) != 1 or contract.status != "Active":
		frappe.throw(_("A submitted Active Service Contract is required before activating a service."))
	if doc.status != "Pending Activation":
		frappe.throw(_("Only services in 'Pending Activation' can be activated."))

	if frappe.db.get_value("Service Type", doc.service_type, "requires_connection_charge", for_update=True):
		cb = frappe.db.get_value(
			"Connection Bill",
			{"contract_service": doc.name, "docstatus": 1},
			["name", "status", "amount"],
			as_dict=True,
			for_update=True,
		)
		if not cb:
			frappe.throw(
				_(
					"Direct activation is unavailable: Contract Service {0} requires a paid Connection Bill (connection charge)."
				).format(doc.name)
			)
		quantum, _prec = get_currency_quantum()
		if to_decimal(cb.amount, quantum) >= quantum:
			dle = frappe.db.get_value(
				"Debt Ledger Entry",
				{"reference_doctype": "Connection Bill", "reference_name": cb.name, "docstatus": ["!=", 2]},
				["name", "outstanding_amount"],
				as_dict=True,
				for_update=True,
			)
			if cb.status != "Paid" or not dle or to_decimal(dle.outstanding_amount, quantum) >= quantum:
				frappe.throw(
					_(
						"Connection Bill {0} (connection charge) must be paid in full before activating Contract Service {1}."
					).format(cb.name, doc.name)
				)
		elif cb.status != "Paid":
			frappe.throw(
				_(
					"Connection Bill {0} (connection charge) must be confirmed as Paid before activating Contract Service {1}."
				).format(cb.name, doc.name)
			)

	eff_date = _validate_transition_date(doc, activation_date or doc.start_date, "Activation Date")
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
) -> dict:
	"""Suspend an individual Active Contract Service without suspending the parent contract."""
	doc = frappe.get_doc("Contract Service", contract_service)
	doc.check_permission("write")

	contract, doc = _lock_contract_and_service(contract_service)
	doc.check_permission("write")
	if cint(contract.docstatus) != 1 or contract.status != "Active":
		frappe.throw(_("Only services on an Active Service Contract can be suspended."))
	if doc.status != "Active":
		frappe.throw(_("Only an Active service can be suspended (current: {0}).").format(_(doc.status)))

	st = frappe.get_doc("Service Type", doc.service_type)
	if not st.allows_suspension_reason(reason):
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

	contract, doc = _lock_contract_and_service(contract_service)
	doc.check_permission("write")
	if cint(contract.docstatus) != 1 or contract.status != "Active":
		frappe.throw(_("Only services on an Active Service Contract can be reconnected."))
	if doc.status != "Suspended":
		frappe.throw(_("Only a Suspended service can be reconnected (current: {0}).").format(_(doc.status)))

	eff_date = _validate_transition_date(doc, effective_date, "Reconnection Date")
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

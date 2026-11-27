# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Independent contracted service entity with controlled lifecycle and immutable history."""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, flt, getdate, now_datetime, today


_PROTECTED_AFTER_CREATE_FIELDS = (
	"service_category",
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
	"""Close the latest open Contract Service History interval without creating overlaps."""
	if not history_rows:
		return
	last = history_rows[-1]
	if last.effective_to:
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
		from qota.governance.doctype.contract_service_history.contract_service_history import (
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
		self._validate_type_category_and_modality()
		self._validate_metering_requirements()
		self._enforce_lifecycle_integrity(contract)
		validate_history_sequence(self.plan_history or [])

	def _lock_and_validate_contract(self) -> dict:
		if not self.service_contract:
			frappe.throw(_("Service Contract is required."))

		rows = frappe.db.sql(
			"""
			SELECT name, docstatus, status, start_date, end_date, subscriber, premises, full_name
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

	def _validate_type_category_and_modality(self):
		if not self.service_type:
			frappe.throw(_("Service Type is required."))
		if not self.service_category:
			frappe.throw(_("Service Category is required."))

		service_type_doc = frappe.get_doc("Service Type", self.service_type)
		category_info = frappe.db.get_value(
			"Service Category",
			self.service_category,
			["service_type", "is_active"],
			as_dict=True,
		)
		if not category_info:
			frappe.throw(_("Service Category {0} does not exist.").format(self.service_category))

		if category_info.service_type != self.service_type:
			frappe.throw(
				_("Service Category '{0}' belongs to Service Type '{1}', not '{2}'.").format(
					self.service_category, category_info.service_type, self.service_type
				)
			)

		if self.is_new() or self.flags.get("_checking_plan_change"):
			if not cint(service_type_doc.is_active):
				frappe.throw(_("Service Type '{0}' is inactive.").format(service_type_doc.service_name))
			if not cint(category_info.is_active):
				frappe.throw(_("Service Category '{0}' is inactive.").format(self.service_category))

		if not service_type_doc.allows_modality(self.billing_basis):
			frappe.throw(
				_("Billing basis '{0}' is not allowed for Service Type '{1}'.").format(
					_(self.billing_basis), service_type_doc.service_name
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
			elif field == "has_ambiguous_history":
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

	frappe.db.sql(
		"SELECT name FROM `tabContract Service` WHERE name = %s FOR UPDATE",
		(service_name,),
	)
	service_doc = frappe.get_doc("Contract Service", service_name)
	return contract_rows[0], service_doc


def _validate_transition_date(service_doc: ContractService, transition_date, label: str) -> object:
	if not transition_date:
		frappe.throw(_("{0} is required.").format(_(label)))
	t_date = getdate(transition_date)
	if t_date < getdate(service_doc.start_date):
		frappe.throw(_("{0} cannot precede the service Start Date.").format(_(label)))
	if service_doc.plan_history:
		last = service_doc.plan_history[-1]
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


def _sync_transitional_contract_mirror(service_doc: ContractService) -> None:
	"""Mirror primary service attributes onto hidden legacy fields if not yet populated or single-service."""
	siblings = frappe.get_all(
		"Contract Service",
		filters={"service_contract": service_doc.service_contract},
		fields=["name", "creation"],
		order_by="creation asc, name asc",
	)
	if not siblings or siblings[0].name != service_doc.name:
		return

	frappe.db.set_value(
		"Service Contract",
		service_doc.service_contract,
		{
			"service_category": service_doc.service_category,
			"billing_basis": service_doc.billing_basis,
			"meter_id": service_doc.meter_id if service_doc.billing_basis == "Metered" else "",
			"start_reading": flt(service_doc.initial_reading)
			if service_doc.billing_basis == "Metered"
			else 0,
		},
		update_modified=False,
	)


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

	if service_category:
		doc.service_category = service_category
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
		latest.service_category = doc.service_category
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
		from qota.governance.contract_closure import get_currency_quantum, to_decimal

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
	_sync_transitional_contract_mirror(doc)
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
	"""Record an audited category, modality, or meter change without creating a new contract."""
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

	new_category = service_category or doc.service_category
	new_basis = billing_basis or doc.billing_basis
	new_meter = " ".join((meter_id if meter_id is not None else (doc.meter_id or "")).split())
	if new_basis == "Flat Rate" and billing_basis == "Flat Rate":
		new_meter = ""

	cat_changed = new_category != doc.service_category
	basis_changed = new_basis != doc.billing_basis
	meter_changed = new_basis == "Metered" and new_meter != (doc.meter_id or "")

	if not (cat_changed or basis_changed or meter_changed):
		frappe.throw(_("Specify at least one change in category, billing basis, or meter."))

	changed_kinds = sum(1 for x in (cat_changed, basis_changed, meter_changed) if x)
	if changed_kinds > 1:
		event_type = "Plan Change"
	elif cat_changed:
		event_type = "Category Change"
	elif basis_changed:
		event_type = "Modality Change"
	else:
		event_type = "Meter Change"

	doc.service_category = new_category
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
	_sync_transitional_contract_mirror(doc)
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


@frappe.whitelist(methods=["POST"])
def terminate_service(
	contract_service: str,
	end_date: str,
	reason: str,
	final_reading: float | str | None = None,
) -> dict:
	"""Permanently terminate a Contract Service, distinguishing definitive end from suspension."""
	if not any(role in frappe.get_roles() for role in _TERMINATION_ROLES):
		frappe.throw(_("Only System Manager or Governance Manager can terminate a service."), frappe.PermissionError)

	doc = frappe.get_doc("Contract Service", contract_service)
	doc.check_permission("write")

	clean_reason = (reason or "").strip()
	if not clean_reason:
		frappe.throw(_("A termination reason is required."))

	contract, doc = _lock_contract_and_service(contract_service)
	doc.check_permission("write")
	if doc.status == "Terminated":
		frappe.throw(_("Contract Service {0} is already Terminated.").format(doc.name))

	eff_date = _validate_transition_date(doc, end_date, "Termination Date")

	from qota.governance.contract_closure import validate_service_termination
	from qota.governance.doctype.service_status_cycle.service_status_cycle import (
		close_cycles_by_termination,
	)

	was_suspended = doc.status == "Suspended"
	validate_service_termination(contract, suspended=was_suspended, contract_service=doc.name)

	if not was_suspended and doc.status == "Active" and doc.billing_basis == "Metered":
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

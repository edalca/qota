# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""End-to-end suspension and reconnection lifecycle controller per Contract Service."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import json

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, formatdate, getdate, now_datetime, today

from qota.billing.doctype.billing_year.billing_year import validate_open_service_interval
from qota.billing.doctype.service_charge_rate.service_charge_rate import (
	resolve_and_validate_charge_amount,
)
from qota.service_management.doctype.service_charge_type.service_charge_type import get_native_charge_type
from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import get_eligible_credit_lots
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	get_captured_debt_obligations,
	get_visible_obligation_balances,
	get_operative_monthly_bill,
	has_live_reservation,
	make_debt_ledger_entry,
	record_cycle_capture,
	release_cycle_capture,
)
from qota.collections.doctype.debt_refinancing.debt_refinancing import expire_overdue_proposals
from qota.common.dates import local_now
from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.common.home import can_read_fields, read_rows
from qota.common.money import to_decimal
from qota.service_management.doctype.contract_service.contract_service import (
	category_on_date,
	suspended_contracts,
	reconnect_service,
	suspend_service,
)
from qota.service_management.service_policy_weekdays import is_weekday_allowed
from qota.service_management.doctype.service_type.service_type import permits_suspension
from qota.service_management.doctype.suspension_reason.suspension_reason import available_reason
from qota.service_management.doctype.service_type_policy_revision.service_type_policy_revision import get_effective_policy_revision
from qota.service_management.events import queue_domain_event
from qota.common.transactions import DocumentWithProtectedChildren, isolated_savepoint, block_document_rename, block_finalized_document_trash, validate_child_row_provenance


TERMINAL_CYCLE_STATUSES = ("Completed", "Cancelled", "Closed by Termination")
OPEN_CYCLE_STATUSES = (
	"Draft",
	"Suspension Scheduled",
	"Suspension Executed",
	"Reconnection Requested",	"Pending Reconnection Payment",
	"Reconnection Scheduled",
)
SUBMITTED_OPEN_CYCLE_STATUSES = (
	"Suspension Scheduled",
	"Suspension Executed",
	"Reconnection Requested",	"Pending Reconnection Payment",
	"Reconnection Scheduled",
)
EXECUTED_OPEN_CYCLE_STATUSES = (
	"Suspension Executed",
	"Reconnection Requested",	"Pending Reconnection Payment",
	"Reconnection Scheduled",
)
SUSPENSION_REASONS = ("Arrears", "Administrative")
_CYCLE_TRANSITION = object()


class IndeterminateServiceAttribution(frappe.ValidationError):
	"""Raised when consolidated arrears cannot be attributed unambiguously to a Contract Service."""


class ServiceStatusCycle(DocumentWithProtectedChildren):
	"""Manages a single suspension and reconnection cycle for one Contract Service."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF
		from qota.service_management.doctype.service_status_cycle_obligation.service_status_cycle_obligation import (
			ServiceStatusCycleObligation,
		)

		amended_from: DF.Link | None
		billing_basis: DF.Data | None
		cancellation_reason: DF.SmallText | None
		cancellation_settled_amount: DF.Currency
		cancellation_trigger_dle: DF.Link | None
		cancellation_trigger_doctype: DF.Data | None
		cancellation_trigger_name: DF.Data | None
		cancelled_at: DF.Datetime | None
		cancelled_by: DF.Link | None
		captured_currency: DF.Link | None
		captured_currency_precision: DF.Int
		valuation_currency: DF.Link | None
		valuation_precision: DF.Int
		captured_obligations: DF.Table[ServiceStatusCycleObligation]
		captured_obligations_total: DF.Currency
		closure_reference_doctype: DF.Data | None
		closure_reference_name: DF.Data | None
		contract_service: DF.Link
		executed_reconnection_at: DF.Datetime | None
		executed_reconnection_by: DF.Link | None
		executed_reconnection_date: DF.Date | None
		executed_suspension_at: DF.Datetime | None
		executed_suspension_by: DF.Link | None
		executed_suspension_date: DF.Date | None
		full_name: DF.Data | None
		policy_revision: DF.Link | None
		premises: DF.Link | None
		reconnection_allow_modification_applied: DF.Check
		reconnection_amount_modified_by: DF.Link | None
		reconnection_charge_applies: DF.Check
		reconnection_charge_rate: DF.Link | None
		reconnection_charge_type: DF.Link | None
		reconnection_default_amount: DF.Currency
		reconnection_dle: DF.Link | None
		reconnection_evidence: DF.SmallText | None
		reconnection_final_amount: DF.Currency
		reconnection_is_amount_modified: DF.Check
		reconnection_meter_reading: DF.Link | None
		reconnection_modification_reason: DF.SmallText | None
		reconnection_order_at: DF.Datetime | None
		reconnection_order_by: DF.Link | None
		reconnection_order_date: DF.Date | None
		reconnection_payment_status: DF.Literal["", "Not Applicable", "Unpaid", "Partially Paid", "Paid"]
		reconnection_start_reading: DF.Float
		requires_technical_cut: DF.Check
		requires_technical_reconnection: DF.Check
		scheduled_reconnection_at: DF.Datetime | None
		scheduled_reconnection_by: DF.Link | None
		scheduled_reconnection_date: DF.Date | None
		scheduled_suspension_at: DF.Datetime | None
		scheduled_suspension_by: DF.Link | None
		scheduled_suspension_date: DF.Date | None
		service_category: DF.Link | None
		service_contract: DF.Link
		service_type: DF.Link | None
		source_service_charge: DF.Link | None
		status: DF.Literal[
			"Draft",
			"Suspension Scheduled",
			"Suspension Executed",
			"Reconnection Requested",			"Pending Reconnection Payment",
			"Reconnection Scheduled",
			"Completed",
			"Cancelled",
			"Closed by Termination",
		]
		subscriber: DF.Link | None
		suspension_closing_reading: DF.Float
		suspension_evidence: DF.SmallText | None
		suspension_meter_reading: DF.Link | None
		suspension_notes: DF.SmallText | None
		suspension_order_date: DF.Date
		suspension_reason: DF.Literal["Arrears", "Administrative"]
		terminated_at: DF.Datetime | None
		terminated_by: DF.Link | None
		termination_reason: DF.SmallText | None
	# end: auto-generated types

	def get_execution_readings(self):
		"""Only executed metered operations can substantiate a numeric reading, including zero."""
		if self.billing_basis != "Metered":
			return {"closing": None, "start": None}
		return {
			"closing": self.suspension_closing_reading if self.executed_suspension_date else None,
			"start": self.reconnection_start_reading if self.executed_reconnection_date else None,
		}

	def onload(self):
		if self.status == "Suspension Executed":
			self.set_onload("allow_charge_modification", bool(cint(
				frappe.db.get_single_value("Billing Settings", "allow_reconnection_charge_modification")
			)))

	def validate(self) -> None:
		validate_child_row_provenance(self, 'captured_obligations', 'Service Status Cycle Obligation', frozen=self.docstatus in (1, 2))
		if self.docstatus == 0:
			self._prepare_and_validate_suspension_order(for_submit=False)

	def before_update_after_submit(self) -> None:
		validate_child_row_provenance(self, 'captured_obligations', 'Service Status Cycle Obligation', frozen=self.docstatus in (1, 2))
		if self.flags.get("_authorized_cycle_transition") is not _CYCLE_TRANSITION:
			frappe.throw(
				_("Service Status Cycle operational state cannot be mutated directly. Use authorized actions.")
			)

	def before_submit(self) -> None:
		self._prepare_and_validate_suspension_order(for_submit=True)
		self.status = "Suspension Scheduled"
		self.scheduled_suspension_by = frappe.session.user
		self.scheduled_suspension_at = now_datetime()

	def on_submit(self) -> None:
		queue_domain_event(
			"service_status_cycle.suspension_scheduled",
			{
				"cycle": self.name,
				"service_contract": self.service_contract,
				"contract_service": self.contract_service,
				"suspension_reason": self.suspension_reason,
				"scheduled_suspension_date": str(self.scheduled_suspension_date),
			},
			transition_field="scheduled_suspension_at",
			transition_time=self.scheduled_suspension_at,
		)

	def before_cancel(self) -> None:
		frappe.throw(
			_(
				"Service Status Cycle records cannot be cancelled with Frappe cancel. "
				"Use 'Cancel Scheduled Suspension' before execution."
			)
		)

	def _lock_contract_and_service(self) -> tuple[dict, dict]:
		if not self.service_contract:
			frappe.throw(_("Service Contract is required."))
		if not self.contract_service:
			frappe.throw(_("Contract Service is required."))

		contract_rows = frappe.db.sql(
			"""
			SELECT name, docstatus, status, subscriber, full_name, premises
			FROM `tabService Contract`
			WHERE name = %s
			FOR UPDATE
			""",
			(self.service_contract,),
			as_dict=True,
		)
		if not contract_rows:
			frappe.throw(_("Service Contract {0} does not exist.").format(self.service_contract))
		cs_rows = frappe.db.sql(
			"""
			SELECT name, service_contract, service_type, service_category, billing_basis,
			       status, activation_date, start_date, meter_id, meter_max_reading
			FROM `tabContract Service`
			WHERE name = %s
			FOR UPDATE
			""",
			(self.contract_service,),
			as_dict=True,
		)
		if not cs_rows:
			frappe.throw(_("Contract Service {0} does not exist.").format(self.contract_service))
		return contract_rows[0], cs_rows[0]

	def _prepare_and_validate_suspension_order(self, *, for_submit: bool) -> None:
		previous = self.get_doc_before_save()
		for field in ("source_legacy_suspension", "source_legacy_reconnection"):
			if (self.get(field) or "") != ((previous.get(field) if previous else None) or ""):
				frappe.throw(_("Historical order references cannot be changed."))
		if self.source_legacy_suspension and previous:
			for field in ("service_contract", "contract_service", "suspension_reason", "administrative_reason"):
				if self.get(field) != previous.get(field):
					frappe.throw(_("The original suspension and service cannot be changed."))
		for field in self.meta.fields:
			if (field.allow_on_submit or field.fieldname.startswith("valuation_")) and field.fieldname != "status" and self.get(field.fieldname):
				frappe.throw(_("Execution and reconnection evidence must be recorded through cycle actions."))
		if self.suspension_reason == "Administrative" and not (self.suspension_notes or "").strip():
			frappe.throw(_("Provide a justification for the administrative suspension."))
		if for_submit:
			contract, cs = self._lock_contract_and_service()
		else:
			if not self.service_contract or not self.contract_service:
				frappe.throw(_("Service Contract and Contract Service are required."))
			contract = frappe.db.get_value(
				"Service Contract",
				self.service_contract,
				["name", "docstatus", "status", "subscriber", "full_name", "premises"],
				as_dict=True,
			)
			cs = frappe.db.get_value(
				"Contract Service",
				self.contract_service,
				[
					"name",
					"service_contract",
					"service_type",
					"service_category",
					"billing_basis",
					"status",
					"activation_date",
					"start_date",
				],
				as_dict=True,
			)
			if not contract or not cs:
				frappe.throw(_("Invalid Service Contract or Contract Service."))

		if cint(contract.docstatus) != 1 or contract.status != "Active":
			frappe.throw(_("Service Contract {0} must be submitted and Active.").format(self.service_contract))
		if cs.service_contract != self.service_contract:
			frappe.throw(
				_("Contract Service {0} does not belong to Service Contract {1}.").format(
					self.contract_service, self.service_contract
				)
			)
		if cs.status != "Active":
			frappe.throw(
				_("Only an Active Contract Service can enter a suspension cycle (current status: {0}).").format(
					_(cs.status)
				)
			)

		self.subscriber = contract.subscriber
		self.full_name = contract.full_name
		self.premises = contract.premises
		self.service_type = cs.service_type
		self.service_category = cs.service_category
		self.billing_basis = cs.billing_basis

		if self.suspension_reason not in SUSPENSION_REASONS:
			frappe.throw(
				_("Suspension Reason must be one of: {0}.").format(", ".join(SUSPENSION_REASONS))
			)

		existing_open = frappe.db.sql(
			"""
			SELECT name, status
			FROM `tabService Status Cycle`
			WHERE contract_service = %s
			  AND name != %s
			  AND docstatus = 1
			  AND status IN %s
			LIMIT 1
			FOR UPDATE
			""",
			(self.contract_service, self.name or "", SUBMITTED_OPEN_CYCLE_STATUSES),
			as_dict=True,
		)
		if existing_open:
			frappe.throw(
				_(
					"Contract Service {0} already has an open Service Status Cycle ({1}: {2})."
				).format(self.contract_service, existing_open[0].name, _(existing_open[0].status))
			)

		order_date = getdate(self.suspension_order_date or today())
		sched_date = getdate(self.scheduled_suspension_date or order_date)
		self.suspension_order_date = order_date
		self.scheduled_suspension_date = sched_date

		if cs.activation_date and sched_date < getdate(cs.activation_date):
			frappe.throw(
				_("Scheduled Suspension Date cannot precede service activation date ({0}).").format(
					formatdate(cs.activation_date)
				)
			)

		eval_res = evaluate_service_suspension_eligibility(
			self.contract_service,
			self.suspension_reason,
			eval_date=order_date,
			scheduled_date=sched_date,
			source_service_charge=self.source_service_charge,
			administrative_reason=self.administrative_reason,
			lock_obligations=for_submit,
		)
		if not eval_res["eligible"]:
			frappe.throw(eval_res["reason"])

		policy = eval_res["policy"]
		self.policy_revision = policy["name"]
		self.requires_technical_cut = cint(policy["requires_technical_cut"])
		self.requires_technical_reconnection = cint(policy["requires_technical_reconnection"])

		if eval_res.get("source_service_charge"):
			self.source_service_charge = eval_res["source_service_charge"]
		else:
			self.source_service_charge = None

		self.set("captured_obligations", [])
		quantum, self.captured_currency_precision = get_currency_quantum()
		self.captured_currency = frappe.db.get_single_value("Billing Settings", "default_currency") or "HNL"
		total_captured = Decimal("0").quantize(quantum)
		for row in eval_res["captured_obligations"]:
			self.append("captured_obligations", row)
			total_captured += to_decimal(row["captured_outstanding_amount"], quantum)
		self.captured_obligations_total = float(total_captured)
		self.status = "Draft"

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def on_trash(self):
		block_finalized_document_trash(self)


def _get_contract_active_history_services(service_contract: str, up_to_date: date) -> list[dict]:
	return frappe.db.sql(
		"""
		SELECT name, service_type, start_date, activation_date, end_date, status
		FROM `tabContract Service`
		WHERE service_contract = %s
		  AND status != 'Pending Activation'
		  AND activation_date <= %s
		ORDER BY start_date ASC, name ASC
		""",
		(service_contract, up_to_date),
		as_dict=True,
	)


def _is_monthly_bill_covering_service(
	mb_name: str,
	contract_service_name: str,
	service_contract: str,
	mb_end_date: date,
) -> bool:
	items = frappe.get_all(
		"Monthly Bill Item",
		filters={"parent": mb_name, "installment_debt": ["is", "not set"]},
		fields=["contract_service", "gross_amount", "amount", "active_days", "consumption_m3"],
	)
	if items:
		null_cs = [i for i in items if not i.contract_service]
		if null_cs:
			frappe.throw(
				_(
					"Monthly Bill {0} has breakdown lines without Contract Service traceability."
				).format(mb_name),
				exc=IndeterminateServiceAttribution,
			)
		return any(
			i.contract_service == contract_service_name
			and (
				flt(i.active_days or 0) > 0
				or flt(i.gross_amount or 0) > 0
				or flt(i.amount or 0) > 0
				or flt(i.consumption_m3 or 0) > 0
			)
			for i in items
		)

	# Legacy unitemized bill: allow only if contract has strictly one unambiguous service up to bill end
	candidates = _get_contract_active_history_services(service_contract, getdate(mb_end_date))
	if len(candidates) == 1:
		return candidates[0].name == contract_service_name
	frappe.throw(
		_(
			"Monthly Bill {0} cannot be unambiguously attributed to Contract Service {1} for suspension eligibility."
		).format(mb_name, contract_service_name),
		exc=IndeterminateServiceAttribution,
	)



def evaluate_service_suspension_eligibility(
	contract_service: str,
	suspension_reason: str,
	*,
	eval_date: date | str | None = None,
	scheduled_date: date | str | None = None,
	source_service_charge: str | None = None,
	administrative_reason: str | None = None,
	check_schedule_rules: bool = True,
	economic_only: bool = False,
	lock_obligations: bool = False,
	current_cycle: str | None = None,
	captured_names: set[tuple[str, str | None]] | None = None,
) -> dict:
	"""Evaluate whether a Contract Service satisfies policy & economic rules for suspension."""
	cs = frappe.db.get_value(
		"Contract Service",
		contract_service,
		["name", "service_contract", "service_type", "service_category", "status"],
		as_dict=True,
	)
	if not cs:
		frappe.throw(_("Contract Service {0} does not exist.").format(contract_service))

	if not economic_only:
		expire_overdue_proposals(cs.service_contract)

	as_of = getdate(eval_date or today())
	now = local_now()
	sched = getdate(scheduled_date or as_of)
	policy = get_effective_policy_revision(cs.service_type, as_of)

	if not cint(policy.get("is_suspendable")):
		return {
			"eligible": False,
			"reason": _("Service Type '{0}' is not configured as suspendable.").format(cs.service_type),
			"policy": policy,
			"captured_obligations": [],
		}

	if check_schedule_rules:
		min_notice = cint(policy.get("min_suspension_notice_days") or 0)
		earliest = add_days(as_of, min_notice)
		if sched < earliest:
			return {
				"eligible": False,
				"reason": _(
					"Scheduled Suspension Date ({0}) violates minimum suspension notice of {1} day(s) (earliest: {2})."
				).format(formatdate(sched), min_notice, formatdate(earliest)),
				"policy": policy,
				"captured_obligations": [],
			}
		if not is_weekday_allowed(policy.get("allowed_suspension_weekdays"), sched):
			return {
				"eligible": False,
				"reason": _(
					"Scheduled Suspension Date ({0}) falls on a weekday not permitted by Service Type policy."
				).format(formatdate(sched)),
				"policy": policy,
				"captured_obligations": [],
			}
	elif not economic_only:
		if not is_weekday_allowed(policy.get("allowed_suspension_weekdays"), as_of):
			return {
				"eligible": False,
				"reason": _(
					"Execution date ({0}) falls on a weekday not permitted by Service Type policy."
				).format(formatdate(as_of)),
				"policy": policy,
				"captured_obligations": [],
			}

	if not permits_suspension(policy, suspension_reason, administrative_reason, lock=lock_obligations):
		return {
			"eligible": False,
			"reason": _("The selected suspension class or reason is not allowed for {0} on {1}.").format(
				cs.service_type, formatdate(as_of)
			),
			"policy": policy,
			"captured_obligations": [],
		}

	quantum, _prec = get_currency_quantum()

	if suspension_reason == "Administrative":
		if not available_reason(administrative_reason, lock=lock_obligations).requires_unpaid_fine:
			return {"eligible": True, "reason": None, "policy": policy, "captured_obligations": []}
		if not source_service_charge:
			return {
				"eligible": False,
				"reason": _("Select a valid unpaid fine for the suspension reason “{0}”.").format(
					frappe.utils.escape_html(administrative_reason)
				),
				"policy": policy,
				"captured_obligations": [],
			}
		sc_doc = frappe.db.get_value(
			"Service Charge",
			source_service_charge,
			["name", "docstatus", "service_contract", "contract_service", "charge_type", "charge_category", "amount"],
			as_dict=True,
		)
		if not sc_doc or cint(sc_doc.docstatus) != 1:
			return {
				"eligible": False,
				"reason": _("Source Service Charge {0} must be submitted.").format(source_service_charge),
				"policy": policy,
				"captured_obligations": [],
			}
		if sc_doc.contract_service != cs.name or sc_doc.charge_category != "Fine":
			return {
				"eligible": False,
				"reason": _(
					"Source Service Charge {0} must be a Fine belonging to Contract Service {1}."
				).format(source_service_charge, cs.name),
				"policy": policy,
				"captured_obligations": [],
			}
		if not cint(frappe.db.get_value("Service Charge Type", sc_doc.charge_type, "allows_infraction_suspension")):
			return {
				"eligible": False,
				"reason": _("Charge Type '{0}' does not allow suspension based on an unpaid fine.").format(
					sc_doc.charge_type
				),
				"policy": policy,
				"captured_obligations": [],
			}
		other_cycle = frappe.db.get_value(
			"Service Status Cycle",
			{
				"source_service_charge": source_service_charge,
				"contract_service": cs.name,
				"status": ["!=", "Cancelled"],
				"name": ["!=", current_cycle or ""],
				"docstatus": 1,
			},
			"name",
		)
		if other_cycle:
			return {
				"eligible": False,
				"reason": _(
					"Service Charge {0} already originated active/executed Service Status Cycle {1}."
				).format(source_service_charge, other_cycle),
				"policy": policy,
				"captured_obligations": [],
			}

		for_update = "FOR UPDATE" if lock_obligations else ""
		dle_rows = frappe.db.sql(
			f"""
			SELECT name, entry_type, billing_period, due_date, reference_doctype, reference_name, monthly_bill,
			       amount, outstanding_amount, is_reserved, reserved_by_refinancing, reserved_until
			FROM `tabDebt Ledger Entry`
			WHERE reference_doctype = 'Service Charge'
			  AND reference_name = %s
			  AND docstatus != 2
			{for_update}
			""",
			(source_service_charge,),
			as_dict=True,
		)
		if not dle_rows or to_decimal(dle_rows[0].outstanding_amount, quantum) < quantum:
			return {
				"eligible": False,
				"reason": _("Source Service Charge {0} has no unpaid Debt Ledger Entry.").format(
					source_service_charge
				),
				"policy": policy,
				"captured_obligations": [],
			}
		dle = dle_rows[0]
		if has_live_reservation(dle, now):
			return {
				"eligible": False,
				"reason": _(
					"Source Service Charge {0} is currently reserved under pending Debt Refinancing {1}."
				).format(source_service_charge, dle.reserved_by_refinancing or ""),
				"policy": policy,
				"captured_obligations": [],
			}
		return {
			"eligible": True,
			"reason": None,
			"policy": policy,
			"source_service_charge": source_service_charge,
			"captured_obligations": [
				{
					"debt_ledger_entry": dle.name,
					"obligation_class": "Fine",
					"entry_type": dle.entry_type,
					"billing_period": dle.billing_period,
					"due_date": dle.due_date,
					"reference_doctype": dle.reference_doctype,
					"reference_name": dle.reference_name,
					"captured_amount": float(to_decimal(dle.amount, quantum)),
					"captured_outstanding_amount": float(to_decimal(dle.outstanding_amount, quantum)),
				}
			],
		}

	if suspension_reason != "Arrears":
		return {
			"eligible": False,
			"reason": _("Unsupported suspension reason '{0}'.").format(suspension_reason),
			"policy": policy,
			"captured_obligations": [],
		}

	allow_monthly = cint(policy.get("allow_suspension_for_arrears"))
	allow_ref = cint(policy.get("allow_suspension_for_refinancing_arrears"))
	if not allow_monthly and not allow_ref:
		return {
			"eligible": False,
			"reason": _("Neither monthly nor refinancing arrears suspension is enabled for Service Type '{0}'.").format(
				cs.service_type
			),
			"policy": policy,
			"captured_obligations": [],
		}

	grace_days = cint(policy.get("grace_period_days") or 0)
	for_update = "FOR UPDATE" if lock_obligations else ""
	pending_dles = frappe.db.sql(
		f"""
		SELECT name, entry_type, billing_period, due_date, reference_doctype, reference_name, monthly_bill,
		       is_independent_charge, amount, outstanding_amount, is_reserved, reserved_by_refinancing, reserved_until
		FROM `tabDebt Ledger Entry`
		WHERE service_contract = %s
		  AND docstatus != 2
		  AND outstanding_amount > 0
		  AND due_date IS NOT NULL
		ORDER BY due_date ASC, name ASC
		{for_update}
		""",
		(cs.service_contract,),
		as_dict=True,
	)

	if captured_names is not None:
		pending_dles = [row for row in pending_dles if row.name in captured_names]

	# Exclude obligations covered by an active (non-expired) refinancing reservation
	pending_dles = [row for row in pending_dles if not has_live_reservation(row, now)]

	overdue_cutoff = lambda d: add_days(getdate(d.due_date), grace_days) < as_of

	monthly_candidates: list[dict] = []
	monthly_bills = set()
	monthly_amount = Decimal("0").quantize(quantum)

	if allow_monthly:
		for d in pending_dles:
			monthly_bill = get_operative_monthly_bill(d)
			if not monthly_bill or not overdue_cutoff(d):
				continue
			mb_end = frappe.db.get_value(
				"Monthly Bill",
				{"name": monthly_bill, "service_contract": cs.service_contract, "docstatus": 1},
				"end_date",
			)
			if not mb_end:
				frappe.throw(
					_("Cannot trace source obligation {0} on this contract.").format(d.name),
					exc=IndeterminateServiceAttribution,
				)
			if not _is_monthly_bill_covering_service(
				monthly_bill, cs.name, cs.service_contract, mb_end
			):
				continue
			outstanding_dec = to_decimal(d.outstanding_amount, quantum)
			if outstanding_dec >= quantum:
				monthly_bills.add(monthly_bill)
				monthly_amount += outstanding_dec
				monthly_candidates.append(d)

	monthly_count = len(monthly_bills)
	ref_candidates: list[dict] = []
	ref_count = 0
	ref_amount = Decimal("0").quantize(quantum)

	if allow_ref:
		# Installments belong to the agreement on this contract, regardless of the original principal.
		for d in pending_dles:
			if d.entry_type != "Refinancing Installment" or not overdue_cutoff(d):
				continue
			outstanding_dec = to_decimal(d.outstanding_amount, quantum)
			if outstanding_dec >= quantum:
				ref_count += 1
				ref_amount += outstanding_dec
				ref_candidates.append(d)

	monthly_min_cnt = cint(policy.get("min_overdue_monthly_count") or 0)
	monthly_min_amt = to_decimal(policy.get("min_overdue_monthly_amount") or 0, quantum)
	monthly_eligible = bool(
		allow_monthly
		and (monthly_min_cnt > 0 or monthly_min_amt > 0)
		and monthly_count >= monthly_min_cnt
		and monthly_amount >= monthly_min_amt
	)

	ref_min_cnt = cint(policy.get("min_overdue_refinancing_count") or 0)
	ref_min_amt = to_decimal(policy.get("min_overdue_refinancing_amount") or 0, quantum)
	ref_eligible = bool(
		allow_ref
		and (ref_min_cnt > 0 or ref_min_amt > 0)
		and ref_count >= ref_min_cnt
		and ref_amount >= ref_min_amt
	)

	if not monthly_eligible and not ref_eligible:
		return {
			"eligible": False,
			"reason": _(
				"Arrears thresholds are not met for Contract Service {0} as of {1} "
				"(monthly: {2}/{3} qty, {4}/{5} amt; refinancing: {6}/{7} qty, {8}/{9} amt)."
			).format(
				cs.name,
				formatdate(as_of),
				monthly_count,
				monthly_min_cnt,
				float(monthly_amount),
				float(monthly_min_amt),
				ref_count,
				ref_min_cnt,
				float(ref_amount),
				float(ref_min_amt),
			),
			"policy": policy,
			"captured_obligations": [],
			"metrics": {
				"monthly_count": monthly_count,
				"monthly_amount": float(monthly_amount),
				"refinancing_count": ref_count,
				"refinancing_amount": float(ref_amount),
			},
		}

	captured: list[dict] = []
	if monthly_eligible:
		for d in monthly_candidates:
			captured.append(
				{
					"debt_ledger_entry": d.name,
					"obligation_class": "Monthly Arrears",
					"entry_type": d.entry_type,
					"billing_period": d.billing_period,
					"due_date": d.due_date,
					"reference_doctype": d.reference_doctype,
					"reference_name": d.reference_name,
					"captured_amount": float(to_decimal(d.amount, quantum)),
					"captured_outstanding_amount": float(to_decimal(d.outstanding_amount, quantum)),
				}
			)
	if ref_eligible:
		for d in ref_candidates:
			captured.append(
				{
					"debt_ledger_entry": d.name,
					"obligation_class": "Refinancing Arrears",
					"entry_type": d.entry_type,
					"billing_period": d.billing_period,
					"due_date": d.due_date,
					"reference_doctype": d.reference_doctype,
					"reference_name": d.reference_name,
					"captured_amount": float(to_decimal(d.amount, quantum)),
					"captured_outstanding_amount": float(to_decimal(d.outstanding_amount, quantum)),
				}
			)

	return {
		"eligible": True,
		"reason": None,
		"policy": policy,
		"captured_obligations": captured,
		"metrics": {
			"monthly_count": monthly_count,
			"monthly_amount": float(monthly_amount),
			"refinancing_count": ref_count,
			"refinancing_amount": float(ref_amount),
		},
	}


def on_reconnection_debt_effect(doc, method=None) -> None:
	if doc.reference_doctype != "Service Status Cycle" or not doc.reference_name or doc.docstatus == 2:
		return
	source = frappe.db.get_value(
		"Service Status Cycle", doc.reference_name, ["docstatus", "reconnection_payment_status"],
		as_dict=True, for_update=True,
	)
	if not source or source.docstatus != 1:
		return
	quantum, _ = get_currency_quantum()
	paid = to_decimal(doc.paid_amount, quantum) + to_decimal(doc.advance_applied_amount, quantum)
	status = "Paid" if paid == to_decimal(doc.amount, quantum) else ("Partially Paid" if paid else "Unpaid")
	if status != source.reconnection_payment_status:
		frappe.db.set_value(
			"Service Status Cycle", doc.reference_name, "reconnection_payment_status", status,
			update_modified=False,
		)


def on_debt_ledger_entry_changed(doc, method=None) -> None:
	"""Doc event hook reacting to Debt Ledger Entry settlements without circular imports."""
	delta = doc.flags.get("_last_settled_delta")
	if delta is None:
		return
	handle_dle_settlement_for_status_cycles(
		doc.name,
		settled_delta=delta,
		trigger_info=doc.flags.get("_settlement_trigger"),
	)


def handle_dle_settlement_for_status_cycles(
	dle_name: str,
	*,
	settled_delta: Decimal | float | None = None,
	trigger_info: dict | None = None,
) -> list[str]:
	"""
	Automatically cancel all Suspension Scheduled Service Status Cycles capturing `dle_name`
	when any valid payment, advance, refinancing, or waiver reduces its captured balance by >= 1 quantum.
	"""
	if not dle_name or not frappe.db.exists("DocType", "Service Status Cycle"):
		return []

	quantum, _prec = get_currency_quantum()
	delta_dec = to_decimal(settled_delta or 0, quantum)
	if delta_dec < quantum:
		return []

	cycles = frappe.db.sql(
		"""
		SELECT DISTINCT ssc.name, ssc.service_contract, ssc.contract_service
		FROM `tabService Status Cycle` ssc
		INNER JOIN `tabService Status Cycle Obligation` ob ON ob.parent = ssc.name
		WHERE ssc.docstatus = 1
		  AND ssc.status = 'Suspension Scheduled'
		  AND ob.debt_ledger_entry = %s
		ORDER BY ssc.name ASC
		FOR UPDATE
		""",
		(dle_name,),
		as_dict=True,
	)
	if not cycles:
		return []

	trig_dt = (trigger_info or {}).get("doctype")
	trig_dn = (trigger_info or {}).get("name")
	now_ts = now_datetime()
	cancelled_names: list[str] = []

	for row in cycles:
		reason_text = _(
			"Automatically cancelled because captured obligation {0} registered a settlement of {1}."
		).format(dle_name, float(delta_dec))
		frappe.db.set_value(
			"Service Status Cycle",
			row.name,
			{
				"status": "Cancelled",
				"cancelled_at": now_ts,
				"cancelled_by": frappe.session.user,
				"cancellation_trigger_doctype": trig_dt or "Debt Ledger Entry",
				"cancellation_trigger_name": trig_dn or dle_name,
				"cancellation_trigger_dle": dle_name,
				"cancellation_settled_amount": float(delta_dec),
				"cancellation_reason": reason_text,
			},
			update_modified=False,
		)
		cancelled_names.append(row.name)
		queue_domain_event(
			{
				"Payment Receipt": "service_status_cycle.suspension_cancelled_by_payment",
				"Debt Refinancing": "service_status_cycle.suspension_cancelled_by_refinancing",
			}.get(trig_dt, "service_status_cycle.suspension_cancelled_by_settlement"),
			{
				"cycle": row.name,
				"service_contract": row.service_contract,
				"contract_service": row.contract_service,
				"trigger_dle": dle_name,
				"trigger_doctype": trig_dt or "Debt Ledger Entry",
				"trigger_name": trig_dn or dle_name,
				"settled_amount": float(delta_dec),
			},
			transition_field="cancelled_at",
			transition_time=now_ts,
		)

	return cancelled_names


def _create_operational_meter_reading(
	cs: dict,
	*,
	reading_type: str,
	reading_date: date,
	reading_value: float | str | None,
	notes: str | None = None,
) -> str | None:
	if cs.billing_basis != "Metered":
		return None
	if reading_value is None or str(reading_value).strip() == "":
		frappe.throw(_("Meter reading is required to complete '{0}' on a Metered service.").format(_(reading_type)))

	from qota.billing.doctype.meter_reading.meter_reading import record_operational_reading

	return record_operational_reading(
		service_contract=cs.service_contract,
		contract_service=cs.name,
		reading_type=reading_type,
		reading_date=reading_date,
		current_reading=reading_value,
		meter_id=cs.meter_id,
		exception_reason=(notes or "").strip() or _(reading_type),
	)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def administrative_reason_query(doctype, txt, searchfield, start, page_len, filters):
	"""Limit Link results to the effective policy of one service or the contract selection."""
	frappe.has_permission("Service Status Cycle", "create", throw=True)
	filters = frappe.parse_json(filters) or {}
	if filters.get("contract_service"):
		conditions = {"name": filters["contract_service"]}
	elif filters.get("service_contract"):
		frappe.has_permission("Service Contract", "read", doc=filters["service_contract"], throw=True)
		conditions = {"service_contract": filters["service_contract"], "status": "Active"}
	else:
		return []
	services = frappe.get_list("Contract Service", filters=conditions, pluck="service_type", limit_page_length=0)
	names = set()
	for service_type in set(services):
		policy = get_effective_policy_revision(service_type, filters.get("order_date") or today())
		if policy["is_suspendable"]:
			names.update(row["administrative_reason"] for row in policy["allowed_reasons"])
	if not names:
		return []
	return frappe.get_list(
		"Suspension Reason", filters={"enabled": 1, "name": ["in", sorted(names)]},
		or_filters={"reason_name": ["like", f"%{txt}%"]},
		fields=["name"], as_list=True, start=start, page_length=page_len, order_by="name",
	)


@frappe.whitelist(methods=["POST"])
def preview_suspension_eligibility(
	contract_service: str,
	suspension_reason: str,
	suspension_order_date: str | None = None,
	scheduled_suspension_date: str | None = None,
	source_service_charge: str | None = None,
	administrative_reason: str | None = None,
) -> dict:
	"""Return suspension eligibility, applicable policy, and captured obligations preview."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	if not (
		frappe.has_permission("Service Status Cycle", "create")
		or frappe.has_permission("Service Status Cycle", "read")
	):
		frappe.throw(_("Not permitted to inspect Service Status Cycle eligibility."), frappe.PermissionError)
	if not contract_service or not frappe.db.exists("Contract Service", contract_service):
		frappe.throw(_("Contract Service {0} does not exist.").format(contract_service or ""))
	frappe.has_permission("Contract Service", "read", doc=contract_service, throw=True)
	parent_contract = frappe.db.get_value("Contract Service", contract_service, "service_contract")
	if parent_contract:
		frappe.has_permission("Service Contract", "read", doc=parent_contract, throw=True)

	return evaluate_service_suspension_eligibility(
		contract_service,
		suspension_reason,
		eval_date=suspension_order_date or today(),
		scheduled_date=scheduled_suspension_date or suspension_order_date or today(),
		source_service_charge=source_service_charge or None,
		administrative_reason=administrative_reason,
		check_schedule_rules=True,
		lock_obligations=False,
	)


@frappe.whitelist(methods=["POST"])
def get_eligible_services_for_contract(
	service_contract: str,
	suspension_reason: str = "Arrears",
	suspension_order_date: str | None = None,
	scheduled_suspension_date: str | None = None,
	administrative_reason: str | None = None,
) -> list[dict]:
	"""Return active services of one Service Contract with individual suspension eligibility."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	frappe.has_permission("Service Contract", "read", doc=service_contract, throw=True)
	frappe.has_permission("Service Status Cycle", "create", throw=True)

	sc = frappe.db.get_value(
		"Service Contract", service_contract, ["docstatus", "status"], as_dict=True
	)
	if not sc or cint(sc.docstatus) != 1 or sc.status != "Active":
		frappe.throw(_("Service Contract {0} must be submitted and Active.").format(service_contract))

	services = frappe.get_all(
		"Contract Service",
		filters={"service_contract": service_contract, "status": "Active"},
		fields=["name", "service_type", "service_category", "billing_basis", "activation_date"],
		order_by="start_date asc, name asc",
	)
	results = []
	for cs in services:
		open_cycle = frappe.db.get_value(
			"Service Status Cycle",
			{
				"contract_service": cs.name,
				"docstatus": 1,
				"status": ["in", list(SUBMITTED_OPEN_CYCLE_STATUSES)],
			},
			["name", "status"],
			as_dict=True,
		)
		if open_cycle:
			results.append(
				{
					"contract_service": cs.name,
					"service_type": cs.service_type,
					"service_category": cs.service_category,
					"billing_basis": cs.billing_basis,
					"eligible": False,
					"reason": _("Already has open cycle {0} ({1}).").format(
						open_cycle.name, _(open_cycle.status)
					),
					"obligations_count": 0,
					"obligations_total": 0.0,
				}
			)
			continue

		reason = available_reason(administrative_reason)
		if suspension_reason == "Administrative" and reason and reason.requires_unpaid_fine:
			fines = frappe.db.sql(
				"""
				SELECT sc.name, dle.outstanding_amount
				FROM `tabService Charge` sc
				INNER JOIN `tabService Charge Type` ct ON ct.name = sc.charge_type
				INNER JOIN `tabDebt Ledger Entry` dle
				        ON dle.reference_doctype = 'Service Charge' AND dle.reference_name = sc.name
				WHERE sc.contract_service = %s
				  AND sc.docstatus = 1
				  AND sc.charge_category = 'Fine'
				  AND ct.allows_infraction_suspension = 1
				  AND dle.docstatus != 2
				  AND COALESCE(dle.regularization_voided, 0) = 0
				  AND dle.outstanding_amount > 0
				ORDER BY sc.posting_date ASC, sc.name ASC
				""",
				(cs.name,),
				as_dict=True,
			)
			first_fine = fines[0].name if fines else None
			ev = evaluate_service_suspension_eligibility(
				cs.name,
				suspension_reason,
				administrative_reason=administrative_reason,
				eval_date=suspension_order_date or today(),
				scheduled_date=scheduled_suspension_date or suspension_order_date or today(),
				source_service_charge=first_fine,
				check_schedule_rules=True,
			)
			ev_fines = [f.name for f in fines]
		else:
			ev = evaluate_service_suspension_eligibility(
				cs.name,
				suspension_reason,
				administrative_reason=administrative_reason,
				eval_date=suspension_order_date or today(),
				scheduled_date=scheduled_suspension_date or suspension_order_date or today(),
				check_schedule_rules=True,
			)
			ev_fines = []

		results.append(
			{
				"contract_service": cs.name,
				"service_type": cs.service_type,
				"service_category": cs.service_category,
				"billing_basis": cs.billing_basis,
				"eligible": bool(ev["eligible"]),
				"reason": ev.get("reason") or "",
				"obligations_count": len(ev.get("captured_obligations") or []),
				"obligations_total": sum(
					flt(o["captured_outstanding_amount"]) for o in (ev.get("captured_obligations") or [])
				),
				"eligible_fines": ev_fines,
				"source_service_charge": ev.get("source_service_charge"),
			}
		)
	return results


@frappe.whitelist(methods=["POST"])
def create_cycles_by_contract(
	service_contract: str,
	contract_services: str | list[str],
	suspension_reason: str,
	scheduled_suspension_date: str,
	suspension_order_date: str | None = None,
	source_service_charges: str | dict[str, str] | None = None,
	suspension_notes: str | None = None,
	submit: int | bool = 1,
	administrative_reason: str | None = None,
) -> list[str]:
	"""
	Administrative creation helper: create one independent Service Status Cycle per selected
	Contract Service of a single Service Contract, reusing ordinary backend validation.
	"""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	frappe.has_permission("Service Status Cycle", "create", throw=True)
	if cint(submit):
		frappe.has_permission("Service Status Cycle", "submit", throw=True)
	frappe.has_permission("Service Contract", "read", doc=service_contract, throw=True)

	if isinstance(contract_services, str):
		selected = json.loads(contract_services)
	else:
		selected = list(contract_services or [])
	for cs_name in selected:
		frappe.has_permission("Contract Service", "read", doc=cs_name, throw=True)
	selected = list(dict.fromkeys(str(x).strip() for x in selected if str(x).strip()))
	if not selected:
		frappe.throw(_("Select at least one Contract Service."))

	if isinstance(source_service_charges, str):
		charge_map = json.loads(source_service_charges) if source_service_charges.strip() else {}
	else:
		charge_map = dict(source_service_charges or {})

	frappe.db.sql("SELECT name FROM `tabService Contract` WHERE name = %s FOR UPDATE", (service_contract,))
	created: list[str] = []
	for cs_name in selected:
		doc = frappe.get_doc(
			{
				"doctype": "Service Status Cycle",
				"service_contract": service_contract,
				"contract_service": cs_name,
				"suspension_reason": suspension_reason,
				"administrative_reason": administrative_reason,
				"source_service_charge": charge_map.get(cs_name),
				"suspension_order_date": suspension_order_date or today(),
				"scheduled_suspension_date": scheduled_suspension_date,
				"suspension_notes": suspension_notes,
			}
		)
		doc.insert()
		if cint(submit):
			doc.submit()
		created.append(doc.name)
	return created


@frappe.whitelist(methods=["POST"])
def cancel_scheduled_suspension(cycle_name: str, reason: str) -> dict:
	"""Explicitly withdraw a Suspension Scheduled cycle before physical cut execution."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	doc = frappe.get_doc("Service Status Cycle", cycle_name)
	doc.check_permission("write")

	clean_reason = (reason or "").strip()
	if not clean_reason:
		frappe.throw(_("A cancellation reason is required."))

	contract, _cs = doc._lock_contract_and_service()
	doc = frappe.get_doc("Service Status Cycle", doc.name, for_update=True)
	doc.check_permission("write")

	if cint(doc.docstatus) != 1 or doc.status != "Suspension Scheduled":
		frappe.throw(
			_("Only cycles in 'Suspension Scheduled' can be cancelled (current status: {0}).").format(
				_(doc.status)
			)
		)

	doc.status = "Cancelled"
	doc.cancelled_at = now_datetime()
	doc.cancelled_by = frappe.session.user
	doc.cancellation_trigger_doctype = "User"
	doc.cancellation_trigger_name = frappe.session.user
	doc.cancellation_reason = clean_reason
	doc.flags._authorized_cycle_transition = _CYCLE_TRANSITION
	doc.flags.ignore_validate_update_after_submit = True
	doc.save()

	queue_domain_event(
		"service_status_cycle.suspension_cancelled_administratively",
		{
			"cycle": doc.name,
			"service_contract": doc.service_contract,
			"contract_service": doc.contract_service,
			"reason": clean_reason,
			"trigger_doctype": "User",
			"trigger_name": frappe.session.user,
		},
		transition_field="cancelled_at",
		transition_time=doc.cancelled_at,
	)
	return doc.as_dict()


def _validate_execution_date(executed_date, scheduled_date):
	if not scheduled_date or executed_date < getdate(scheduled_date) or executed_date > getdate(today()):
		frappe.throw(_("Execution must be on or after the scheduled date and cannot be in the future."))


@frappe.whitelist(methods=["POST"])
def execute_suspension(
	cycle_name: str,
	executed_date: str,
	evidence: str = "",
	closing_reading: float | str | None = None,
) -> dict:
	"""Execute suspension on Contract Service after locking and revalidating policy and captured DLEs."""
	validate_open_service_interval(executed_date, getdate(today()))
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	doc = frappe.get_doc("Service Status Cycle", cycle_name)
	doc.check_permission("write")

	contract, cs = doc._lock_contract_and_service()
	doc = frappe.get_doc("Service Status Cycle", doc.name, for_update=True)
	doc.check_permission("write")

	if cint(doc.docstatus) != 1 or doc.status != "Suspension Scheduled":
		frappe.throw(
			_("Cannot execute suspension: cycle {0} is in status '{1}'.").format(
				doc.name, _(doc.status)
			)
		)

	exec_date = getdate(executed_date)
	_validate_execution_date(exec_date, doc.scheduled_suspension_date)
	if exec_date < getdate(cs.activation_date or cs.start_date):
		frappe.throw(_("Executed Suspension Date cannot precede service activation date."))

	clean_evidence = (evidence or "").strip()
	if cint(doc.requires_technical_cut) and not clean_evidence:
		frappe.throw(_("Operational evidence is required to confirm a technical cut."))

	quantum, _prec = get_currency_quantum()

	# Synchronously expire any overdue refinancing reservations before validating execution
	expire_overdue_proposals(doc.service_contract)

	# Lock and verify captured obligations remain completely unsettled and unreserved since capture
	if doc.captured_obligations:
		locked_dles = get_captured_debt_obligations(doc.captured_obligations, quantum, lock=True, include_related=False)
		for ob in doc.captured_obligations:
			live = locked_dles.get(ob.debt_ledger_entry)
			if not live:
				frappe.throw(
					_("Cannot execute suspension: captured obligation {0} no longer exists.").format(
						ob.debt_ledger_entry
					)
				)
			if cint(live.is_reserved):
				frappe.throw(
					_(
						"Cannot execute suspension: captured obligation {0} is protected by an active "
						"refinancing reservation ({1}). The scheduled suspension remains pending until "
						"the refinancing proposal is formalized or expires."
					).format(ob.debt_ledger_entry, live.reserved_by_refinancing or "")
				)
			live_out = to_decimal(live.outstanding_amount, quantum)
			cap_out = to_decimal(ob.captured_outstanding_amount, quantum)
			if live_out <= cap_out - quantum:
				frappe.throw(
					_(
						"Cannot execute suspension: captured obligation {0} received a payment or settlement after scheduling."
					).format(ob.debt_ledger_entry)
				)

	# Revalidate current effective policy and eligibility at execution date
	reval = evaluate_service_suspension_eligibility(
		doc.contract_service,
		doc.suspension_reason,
		eval_date=exec_date,
		scheduled_date=exec_date,
		source_service_charge=doc.source_service_charge,
		administrative_reason=doc.administrative_reason,
		check_schedule_rules=False,
		lock_obligations=True,
		current_cycle=doc.name,
		captured_names={ob.debt_ledger_entry for ob in doc.captured_obligations},
	)
	if not reval["eligible"]:
		frappe.throw(
			_("Cannot execute suspension on {0}: {1}").format(formatdate(exec_date), reval["reason"])
		)

	mr_name = _create_operational_meter_reading(
		cs,
		reading_type="Suspension Cut",
		reading_date=exec_date,
		reading_value=closing_reading,
		notes=clean_evidence or _("Suspension cut reading for {0}.").format(doc.name),
	)

	suspend_service(
		doc.contract_service,
		effective_date=str(exec_date),
		reason=doc.suspension_reason,
		administrative_reason=doc.administrative_reason,
		reference_doctype="Service Status Cycle",
		reference_name=doc.name,
		final_reading=flt(closing_reading or 0) if cs.billing_basis == "Metered" else None,
		notes=clean_evidence or _("Suspension executed via {0}.").format(doc.name),
	)

	doc.status = "Suspension Executed"
	doc.executed_suspension_date = exec_date
	doc.executed_suspension_by = frappe.session.user
	doc.executed_suspension_at = now_datetime()
	doc.suspension_evidence = clean_evidence or None
	doc.suspension_closing_reading = flt(closing_reading or 0) if cs.billing_basis == "Metered" else 0
	doc.suspension_meter_reading = mr_name
	doc.flags._authorized_cycle_transition = _CYCLE_TRANSITION
	doc.flags.ignore_validate_update_after_submit = True
	doc.save()

	captured_dles = [row.debt_ledger_entry for row in (doc.captured_obligations or []) if row.debt_ledger_entry]
	if captured_dles:
		record_cycle_capture(captured_dles, doc.name)

	queue_domain_event(
		"service_status_cycle.suspension_executed",
		{
			"cycle": doc.name,
			"service_contract": doc.service_contract,
			"contract_service": doc.contract_service,
			"executed_suspension_date": str(exec_date),
		},
		transition_field="executed_suspension_at",
		transition_time=doc.executed_suspension_at,
	)
	return doc.as_dict()


def _reconnection_quote(doc, order_date, *, lock=False, custom_amount=None, modification_reason=None):
	if not doc.executed_suspension_date or order_date < getdate(doc.executed_suspension_date):
		frappe.throw(_("Reconnection Order Date cannot precede Executed Suspension Date."))
	if order_date > getdate(today()):
		frappe.throw(_("The reconnection request date cannot be in the future."))
	return resolve_and_validate_charge_amount(
		charge_type=get_native_charge_type("Reconnection"),
		target_date=order_date,
		service_type=doc.service_type,
		service_category=category_on_date(doc.contract_service, order_date),
		suspension_reason=doc.suspension_reason,
		administrative_reason=doc.administrative_reason,
		lock=lock,
		submitted_amount=custom_amount,
		use_submitted_amount=custom_amount is not None and str(custom_amount).strip() != "",
		modification_reason=modification_reason,
	)


@frappe.whitelist(methods=["POST"])
def preview_reconnection(cycle_name: str, order_date: str):
	doc = frappe.get_doc("Service Status Cycle", cycle_name)
	doc.check_permission("read")
	doc.check_permission("write")
	if doc.docstatus != 1 or doc.status != "Suspension Executed":
		frappe.throw(_("An executed suspension is required."))
	return _reconnection_quote(doc, getdate(order_date))


@frappe.whitelist(methods=["POST"])
def issue_reconnection_order(
	cycle_name: str,
	order_date: str | None = None,
	custom_amount: float | str | None = None,
	modification_reason: str | None = None,
	expected_rate: str | None = None,
) -> dict:
	"""
	Issue reconnection order once all captured obligations of the executed cycle have 0 outstanding.
	Generates the Reconnection Fee obligation when configured rate/policy results in > 0.
	"""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	doc = frappe.get_doc("Service Status Cycle", cycle_name)
	doc.check_permission("write")

	contract, cs = doc._lock_contract_and_service()
	doc = frappe.get_doc("Service Status Cycle", doc.name, for_update=True)
	doc.check_permission("write")

	if cint(doc.docstatus) != 1 or doc.status != "Suspension Executed":
		frappe.throw(
			_("Reconnection order can only be issued from 'Suspension Executed' (current: {0}).").format(
				_(doc.status)
			)
		)
	if doc.reconnection_order_date:
		frappe.throw(_("Reconnection order has already been issued for cycle {0}.").format(doc.name))

	quantum, _prec = get_currency_quantum()

	_assert_captured_obligations_cleared(doc, quantum)

	ord_date = getdate(order_date or today())
	if cs.service_contract != contract.name or cs.service_type != doc.service_type or cs.status != "Suspended":
		frappe.throw(_("The original service must still be suspended."))
	resolved = _reconnection_quote(
		doc, ord_date, lock=True, custom_amount=custom_amount, modification_reason=modification_reason
	)
	if expected_rate and expected_rate != resolved["rate_name"]:
		frappe.throw(_("The reconnection rate has changed. Review the request again."))

	with isolated_savepoint("issue_reconnection"):
		doc.reconnection_order_date = ord_date
		doc.reconnection_order_by = frappe.session.user
		doc.reconnection_order_at = now_datetime()
		doc.reconnection_charge_applies = int(resolved["amount"] > 0)
		doc.valuation_precision = _prec
		doc.valuation_currency = frappe.db.get_single_value("Billing Settings", "default_currency")
		doc.reconnection_charge_type = resolved["charge_type"]
		doc.reconnection_charge_rate = resolved["rate_name"]
		doc.reconnection_default_amount = resolved["default_amount"]
		doc.reconnection_final_amount = resolved["amount"]
		doc.reconnection_allow_modification_applied = resolved["allow_modification_applied"]
		doc.reconnection_is_amount_modified = resolved["is_amount_modified"]
		doc.reconnection_amount_modified_by = resolved["amount_modified_by"]
		doc.reconnection_modification_reason = resolved["modification_reason"]
		doc.reconnection_payment_status = "Unpaid" if doc.reconnection_charge_applies else "Not Applicable"
		doc.status = "Pending Reconnection Payment" if doc.reconnection_charge_applies else "Reconnection Requested"
		doc.flags._authorized_cycle_transition = _CYCLE_TRANSITION
		doc.flags.ignore_validate_update_after_submit = True
		doc.save()

		if to_decimal(doc.reconnection_final_amount, quantum) >= quantum:
			dle = make_debt_ledger_entry(
				contract_name=doc.service_contract,
				entry_type="Reconnection Fee",
				amount=doc.reconnection_final_amount,
				ref_dt="Service Status Cycle",
				ref_dn=doc.name,
				description=_("Reconnection fee for Contract Service {0} ({1}).").format(
					doc.contract_service, doc.name
				),
				reference_date=str(ord_date),
				skip_duplicate_check=False,
				covered_services=[doc.contract_service] if doc.contract_service else None,
			)
			frappe.db.set_value(
				"Service Status Cycle",
				doc.name,
				"reconnection_dle",
				dle.name,
				update_modified=False,
			)
			doc.reconnection_dle = dle.name
			doc.reconnection_payment_status = frappe.db.get_value(doc.doctype, doc.name, "reconnection_payment_status")

		queue_domain_event(
			"service_status_cycle.reconnection_order_issued",
			{
				"cycle": doc.name,
				"service_contract": doc.service_contract,
				"contract_service": doc.contract_service,
				"reconnection_final_amount": float(doc.reconnection_final_amount or 0),
				"reconnection_dle": doc.reconnection_dle,
			},
			transition_field="reconnection_order_at",
			transition_time=doc.reconnection_order_at,
		)
	return doc.as_dict()


def _reconnection_obligations(doc, *, lock):
	quantum, _precision = get_currency_quantum()
	captures = list(doc.captured_obligations)
	if doc.reconnection_dle:
		captures.append(frappe._dict(debt_ledger_entry=doc.reconnection_dle))
	return get_captured_debt_obligations(captures, quantum, lock=lock)


@frappe.whitelist(methods=["GET", "POST"])
def get_reconnection_balances(cycle_name):
	doc = frappe.get_doc("Service Status Cycle", cycle_name)
	doc.check_permission("read")
	frappe.get_doc("Service Contract", doc.service_contract).check_permission("read")
	for dt in ("Debt Ledger Entry", "Advance Ledger Entry"):
		frappe.has_permission(dt, "read", throw=True)
	quantum, _ = get_currency_quantum()
	obligations = _reconnection_obligations(doc, lock=False)
	owed = sum((to_decimal(row.outstanding_amount, quantum) for row in obligations.values()), Decimal(0))
	credit_lots = get_eligible_credit_lots(doc.service_contract, balance_type="Available Credit", lock=False)
	credit = sum((to_decimal(row.remaining_amount, quantum) for row in credit_lots), Decimal(0))
	advances = get_eligible_credit_lots(doc.service_contract, balance_type="Monthly Advance", lock=False)
	return {
		"outstanding": owed,
		"monthly_advance": sum((to_decimal(row.remaining_amount, quantum) for row in advances), Decimal(0)),
		"available_credit": credit,
		"cash_after_credit": max(Decimal(0), owed - credit),
		"credit_origins": sorted({row.reference_name for row in credit_lots}),
	}


def _assert_captured_obligations_cleared(doc: ServiceStatusCycle, quantum: Decimal) -> None:
	if doc.captured_obligations:
		for row in _reconnection_obligations(doc, lock=True).values():
			if row.name == doc.reconnection_dle:
				continue
			if cint(row.is_reserved):
				frappe.throw(
					_(
						"Captured obligation {0} is only reserved under pending refinancing {1} "
						"and has not been effectively settled."
					).format(row.name, row.reserved_by_refinancing or "")
				)
			if to_decimal(row.outstanding_amount, quantum) >= quantum:
				frappe.throw(
					_("Captured obligation {0} still has an outstanding balance ({1}).").format(
						row.name, row.outstanding_amount
					)
				)


def _assert_reconnection_economically_cleared(doc: ServiceStatusCycle) -> None:
	quantum, _precision = get_currency_quantum()
	_assert_captured_obligations_cleared(doc, quantum)
	expected_amount = to_decimal(doc.reconnection_final_amount, quantum)
	if expected_amount > 0 and not doc.reconnection_dle:
		frappe.throw(_("The reconnection charge is missing its ledger entry."))
	if doc.reconnection_dle:
		dle = frappe.db.get_value(
			"Debt Ledger Entry",
			{
				"name": doc.reconnection_dle,
				"entry_type": "Reconnection Fee",
				"reference_doctype": doc.doctype,
				"reference_name": doc.name,
				"docstatus": ["!=", 2],
				"service_contract": doc.service_contract,
			},
			[
				"name",
				"amount",
				"outstanding_amount",
				"refinanced_amount",
				"adjustment_credit_amount",
				"waived_amount",
				"paid_amount",
				"advance_applied_amount",
				"is_reserved",
			],
			as_dict=True,
			for_update=True,
		)
		if not dle:
			frappe.throw(_("Linked Reconnection Debt Ledger Entry {0} is missing.").format(doc.reconnection_dle))
		if cint(dle.is_reserved):
			frappe.throw(_("Reconnection Fee {0} cannot be reserved or refinanced.").format(dle.name))
		if to_decimal(dle.refinanced_amount, quantum) > 0:
			frappe.throw(
				_("Reconnection Fee {0} cannot be settled via refinancing; monetary payment is required.").format(
					dle.name
				)
			)
		if to_decimal(dle.adjustment_credit_amount, quantum) > 0:
			frappe.throw(
				_("Reconnection Fee {0} cannot be settled via adjustment credits; monetary payment is required.").format(
					dle.name
				)
			)
		monetary_payment = to_decimal(dle.paid_amount, quantum) + to_decimal(dle.advance_applied_amount, quantum)
		if (
			to_decimal(dle.outstanding_amount, quantum) != 0
			or monetary_payment != expected_amount
			or to_decimal(dle.amount, quantum) != expected_amount
		):
			frappe.throw(
				_(
					"Reconnection charge ({0}: {1}) must be paid in full before scheduling or executing reconnection."
				).format(dle.name, expected_amount - monetary_payment)
			)


@frappe.whitelist(methods=["POST"])
def schedule_reconnection(cycle_name: str, scheduled_date: str | None = None) -> dict:
	"""Schedule physical/administrative reconnection after reconnection fee and captured debts are settled."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	doc = frappe.get_doc("Service Status Cycle", cycle_name)
	doc.check_permission("write")

	contract, cs = doc._lock_contract_and_service()
	doc = frappe.get_doc("Service Status Cycle", doc.name, for_update=True)
	doc.check_permission("write")

	if cint(doc.docstatus) != 1 or doc.status not in ("Reconnection Requested", "Pending Reconnection Payment"):
		frappe.throw(
			_("A reconnection request is required before scheduling (current status: {0}).").format(
				_(doc.status)
			)
		)

	_assert_reconnection_economically_cleared(doc)

	sched_date = getdate(scheduled_date or today())
	if not doc.reconnection_order_date or sched_date < getdate(doc.reconnection_order_date):
		frappe.throw(_("Scheduled Reconnection Date cannot precede Reconnection Order Date."))

	eff_policy = get_effective_policy_revision(cs.service_type, sched_date)
	if cint(eff_policy.get("is_suspendable")) and not is_weekday_allowed(
		eff_policy["allowed_reconnection_weekdays"], sched_date
	):
		frappe.throw(
			_(
				"Scheduled Reconnection Date ({0}) falls on a weekday not permitted by Service Type policy."
			).format(formatdate(sched_date))
		)

	doc.status = "Reconnection Scheduled"
	doc.scheduled_reconnection_date = sched_date
	doc.scheduled_reconnection_by = frappe.session.user
	doc.scheduled_reconnection_at = now_datetime()
	doc.flags._authorized_cycle_transition = _CYCLE_TRANSITION
	doc.flags.ignore_validate_update_after_submit = True
	doc.save()

	queue_domain_event(
		"service_status_cycle.reconnection_scheduled",
		{
			"cycle": doc.name,
			"service_contract": doc.service_contract,
			"contract_service": doc.contract_service,
			"scheduled_reconnection_date": str(sched_date),
		},
		transition_field="scheduled_reconnection_at",
		transition_time=doc.scheduled_reconnection_at,
	)
	return doc.as_dict()


@frappe.whitelist(methods=["POST"])
def execute_reconnection(
	cycle_name: str,
	executed_date: str | None = None,
	evidence: str = "",
	initial_reading: float | str | None = None,
) -> dict:
	"""Execute reconnection, restoring Contract Service to Active and completing the cycle."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	doc = frappe.get_doc("Service Status Cycle", cycle_name)
	doc.check_permission("write")

	if not executed_date:
		frappe.throw(_("Effective Date is required."))
	exec_date = getdate(executed_date)
	validate_open_service_interval(exec_date, getdate(today()))
	contract, cs = doc._lock_contract_and_service()
	doc = frappe.get_doc("Service Status Cycle", doc.name, for_update=True)
	doc.check_permission("write")

	if cint(doc.docstatus) != 1 or doc.status != "Reconnection Scheduled":
		frappe.throw(
			_("Reconnection can only be executed from 'Reconnection Scheduled' (current: {0}).").format(
				_(doc.status)
			)
		)

	_assert_reconnection_economically_cleared(doc)

	_validate_execution_date(exec_date, doc.scheduled_reconnection_date)
	if doc.executed_suspension_date and exec_date < getdate(doc.executed_suspension_date):
		frappe.throw(_("Executed Reconnection Date cannot precede Executed Suspension Date."))

	eff_policy = get_effective_policy_revision(cs.service_type, exec_date)
	if cint(eff_policy.get("is_suspendable")) and not is_weekday_allowed(
		eff_policy["allowed_reconnection_weekdays"], exec_date
	):
		frappe.throw(
			_(
				"Executed Reconnection Date ({0}) falls on a weekday not permitted by Service Type policy."
			).format(formatdate(exec_date))
		)

	clean_evidence = (evidence or "").strip()
	if cint(doc.requires_technical_reconnection) and not clean_evidence:
		frappe.throw(_("Operational evidence is required to confirm a technical reconnection."))

	with isolated_savepoint("execute_reconnection"):
		mr_name = _create_operational_meter_reading(
			cs,
			reading_type="Reconnection Start",
			reading_date=exec_date,
			reading_value=initial_reading,
			notes=clean_evidence or _("Reconnection start reading for {0}.").format(doc.name),
		)

		reconnect_service(
			doc.contract_service,
			effective_date=str(exec_date),
			reference_doctype="Service Status Cycle",
			reference_name=doc.name,
			initial_reading=flt(initial_reading or 0) if cs.billing_basis == "Metered" else None,
			notes=clean_evidence or _("Reconnection executed via {0}.").format(doc.name),
		)

		doc.status = "Completed"
		doc.executed_reconnection_date = exec_date
		doc.executed_reconnection_by = frappe.session.user
		doc.executed_reconnection_at = now_datetime()
		doc.reconnection_evidence = clean_evidence or None
		doc.reconnection_start_reading = flt(initial_reading or 0) if cs.billing_basis == "Metered" else 0
		doc.reconnection_meter_reading = mr_name
		doc.flags._authorized_cycle_transition = _CYCLE_TRANSITION
		doc.flags.ignore_validate_update_after_submit = True
		doc.save()

		captured_dles = [row.debt_ledger_entry for row in (doc.captured_obligations or []) if row.debt_ledger_entry]
		if captured_dles:
			release_cycle_capture(captured_dles, doc.name)

		queue_domain_event(
			"service_status_cycle.reconnection_executed",
			{
				"cycle": doc.name,
				"service_contract": doc.service_contract,
				"contract_service": doc.contract_service,
				"executed_reconnection_date": str(exec_date),
			},
			transition_field="executed_reconnection_at",
			transition_time=doc.executed_reconnection_at,
		)
		return doc.as_dict()


def close_cycles_by_termination(
	contract_service: str,
	*,
	reason: str,
	reference_doctype: str = "Contract Service",
	reference_name: str | None = None,
) -> list[str]:
	"""
	Called internally when terminating a Contract Service.
	Validates no conflicting non-executed open cycle prevents termination (or blocks Suspension Scheduled),
	and closes executed suspended cycles cleanly as Closed by Termination.
	"""
	if not frappe.db.exists("DocType", "Service Status Cycle"):
		return []

	open_cycles = frappe.db.sql(
		"""
		SELECT name, status, reconnection_dle
		FROM `tabService Status Cycle`
		WHERE contract_service = %s
		  AND docstatus = 1
		  AND status IN %s
		ORDER BY name ASC
		FOR UPDATE
		""",
		(contract_service, SUBMITTED_OPEN_CYCLE_STATUSES),
		as_dict=True,
	)
	closed: list[str] = []
	now_ts = now_datetime()
	for row in open_cycles:
		if row.status in ("Suspension Scheduled", "Reconnection Scheduled"):
			frappe.throw(
				_(
					"Resolve Service Status Cycle {0} ({1}) before terminating Contract Service {2}."
				).format(row.name, _(row.status), contract_service)
			)
		updates = {
			"status": "Closed by Termination",
			"terminated_at": now_ts,
			"terminated_by": frappe.session.user,
			"termination_reason": reason,
			"closure_reference_doctype": reference_doctype,
			"closure_reference_name": reference_name or contract_service,
		}
		frappe.db.set_value(
			"Service Status Cycle",
			row.name,
			updates,
			update_modified=False,
		)
		captured_dles = frappe.get_all(
			"Service Status Cycle Obligation",
			filters={"parent": row.name, "parenttype": "Service Status Cycle"},
			pluck="debt_ledger_entry",
		)
		if captured_dles:
			release_cycle_capture(captured_dles, row.name)
		closed.append(row.name)
		queue_domain_event(
			"service_status_cycle.closed_by_termination",
			{
				"cycle": row.name,
				"contract_service": contract_service,
				"reason": reason,
			},
			transition_field="terminated_at",
			transition_time=now_ts,
		)
	return closed


def current_suspension_statuses(services):
	"""Summarize current service state and open orders without reviving historical records."""
	full, partial = suspended_contracts(services)
	labels = {name: _("Suspended") for name in full}
	labels.update({name: _("Partially Suspended") for name in partial})
	contracts = {row.service_contract for row in services}
	if not contracts:
		return labels
	orders = frappe.get_list(
		"Service Status Cycle",
		filters={"service_contract": ["in", sorted(contracts)], "docstatus": 1,
			"status": ["in", SUBMITTED_OPEN_CYCLE_STATUSES]},
		fields=["service_contract", "status"], limit_page_length=0, order_by="name",
	)
	for row in orders:
		if row.status == "Suspension Executed":
			continue
		key = row.service_contract
		parts = labels.get(key, "").split(" · ") if key in labels else []
		if _(row.status) not in parts:
			labels[key] = " · ".join([*parts, _(row.status)])
	return labels


def _unabsorbed_orders(contract, *, lock):
	"""An absorbed order stays historical even after cancellation of its replacement."""
	results = []
	for doctype, link, evidence in (
		("Service Suspension", "source_legacy_suspension", "executed_date"),
		("Service Reconnection", "source_legacy_reconnection", "execution_date"),
	):
		results.append(frappe.db.sql(
			f"""
			SELECT o.name, o.docstatus, o.status, o.{evidence}
			FROM `tab{doctype}` o
			WHERE o.service_contract = %s AND NOT EXISTS (
				SELECT 1 FROM `tabService Status Cycle` c
				WHERE c.service_contract = o.service_contract AND c.{link} = o.name
				  AND c.contract_service IS NOT NULL
				  AND (c.docstatus = 1 OR (c.docstatus = 2 AND c.status = 'Cancelled'))
			)
			ORDER BY o.name {"FOR UPDATE" if lock else ""}
			""", (contract,), as_dict=True,
		))
	return results


def _evaluate_operational_orders(suspensions: list[dict], reconnections: list[dict], status_cycles: list[dict] | None = None) -> tuple[str, list[str]]:
	reasons: list[str] = []
	indeterminate = False

	for susp in suspensions:
		if cint(susp.docstatus) == 2:
			continue
		if cint(susp.docstatus) == 0 or susp.status != "Executed":
			reasons.append(
				_("Pending Service Suspension order {0} (status: {1}).").format(
					susp.name, _(susp.status or "Draft")
				)
			)
		elif not susp.executed_date:
			indeterminate = True
			reasons.append(
				_("Service Suspension {0} is marked Executed without executed_date.").format(susp.name)
			)

	for rec in reconnections:
		if cint(rec.docstatus) == 2:
			continue
		if cint(rec.docstatus) == 0 or rec.status != "Executed":
			reasons.append(
				_("Pending Service Reconnection order {0} (status: {1}).").format(
					rec.name, _(rec.status or "Draft")
				)
			)
		elif not rec.execution_date:
			indeterminate = True
			reasons.append(
				_("Service Reconnection {0} is marked Executed without execution_date.").format(rec.name)
			)

	for cycle in status_cycles or ():
		if cint(cycle.docstatus) == 2:
			continue
		if cint(cycle.docstatus) == 0 or cycle.status not in ("Completed", "Cancelled", "Closed by Termination"):
			reasons.append(
				_("Open Service Status Cycle {0} (status: {1}).").format(
					cycle.name, _(cycle.status or "Draft")
				)
			)
		elif cycle.status == "Completed" and (
			not cycle.executed_suspension_date or not cycle.executed_reconnection_date
		):
			indeterminate = True
			reasons.append(
				_("Service Status Cycle {0} is Completed without execution timestamps.").format(cycle.name)
			)
		elif cycle.status == "Closed by Termination" and (
			not cycle.executed_suspension_date or not cycle.terminated_at
		):
			indeterminate = True
			reasons.append(
				_("Service Status Cycle {0} is Closed by Termination without execution/termination evidence.").format(
					cycle.name
				)
			)

	if not reasons:
		return "passed", []
	return ("indeterminate" if indeterminate else "impediment"), reasons


def evaluate_closure_gate_operational_orders(
	contract_doc,
	method=None,
	*,
	seal,
	contract,
	closing_dt,
	quantum=None,
	lock: bool = False,
) -> None:
	"""Closure Gate (operational_orders): verify zero open status cycles or legacy orders."""
	for_update = " FOR UPDATE" if lock else ""
	suspensions, reconnections = _unabsorbed_orders(contract.name, lock=lock)
	status_cycles = frappe.db.sql(
		f"""
		SELECT
			name, docstatus, status, contract_service,
			executed_suspension_date, executed_reconnection_date, terminated_at, reconnection_dle
		FROM `tabService Status Cycle`
		WHERE service_contract = %s
		ORDER BY name ASC
		{for_update}
		""",
		(contract.name,),
		as_dict=True,
	)
	status, reasons = _evaluate_operational_orders(suspensions, reconnections, status_cycles)
	seal.record(
		"operational_orders",
		ok=(status == "passed"),
		reason="; ".join(reasons),
		summary={"status": status, "reasons": reasons, "details": {}},
	)


def on_contract_service_termination_validation(
	cs_doc,
	method=None,
	*,
	seal,
	contract,
	was_suspended: bool,
	was_active_metered: bool,
	eff_date,
	clean_reason: str,
	final_reading=None,
) -> None:
	"""Fail-closed reaction on Contract Service termination: reject pending cycles/legacy orders."""
	cycles = frappe.db.sql(
		"""
		SELECT name, docstatus, status
		FROM `tabService Status Cycle`
		WHERE service_contract = %s
		  AND contract_service = %s
		ORDER BY name ASC
		FOR UPDATE
		""",
		(contract.name, cs_doc.name),
		as_dict=True,
	)
	for cycle in cycles:
		if cint(cycle.docstatus) == 0 or cycle.status in ("Suspension Scheduled", "Reconnection Scheduled"):
			seal.record(
				"Service Status Cycle",
				ok=False,
				reason=_("Pending Service Status Cycle {0} (status: {1}).").format(
					cycle.name, _(cycle.status or "Draft")
				),
			)
			return

	suspensions, reconnections = _unabsorbed_orders(contract.name, lock=True)
	status, reasons = _evaluate_operational_orders(suspensions, reconnections)
	if status != "passed":
		seal.record("Service Status Cycle", ok=False, reason="\n".join(reasons))
		return

	seal.record("Service Status Cycle", ok=True)


def get_uncovered_reconnection_obligations(debt_id: str, allocations: dict, quantum: Decimal):
	"""Return (cycle_name, uncovered_obligations) when debt_id is a Reconnection Fee for a Service Status Cycle."""
	ref = frappe.db.get_value(
		"Debt Ledger Entry",
		debt_id,
		["reference_doctype", "reference_name"],
		as_dict=True,
	)
	if not ref or ref.reference_doctype != "Service Status Cycle":
		return None, []
	captures = frappe.get_all(
		"Service Status Cycle Obligation",
		filters={"parent": ref.reference_name, "parenttype": "Service Status Cycle"},
		fields=["debt_ledger_entry"],
	)
	pending = get_captured_debt_obligations(captures, quantum)
	return ref.reference_name, [
		row for key, row in pending.items() if to_decimal(row.outstanding_amount, quantum) > allocations.get(key, 0)
	]


def on_contract_service_terminating(
	cs_doc,
	method=None,
	*,
	contract,
	eff_date,
	clean_reason: str,
) -> None:
	"""Close open executed Service Status Cycles as Closed by Termination."""
	close_cycles_by_termination(
		cs_doc.name,
		reason=clean_reason,
		reference_doctype="Contract Service",
		reference_name=cs_doc.name,
	)


def get_suspension_history(filters=None):
	"""Return the reader's finalized cycles and current debt, including both cancellation paths."""
	filters = filters or {}
	status = filters.get("status") or "All"
	if status not in ("All", *SUBMITTED_OPEN_CYCLE_STATUSES, *TERMINAL_CYCLE_STATUSES):
		return []
	conditions = {"docstatus": ["in", [1, 2]]}
	if status not in ("All", "Cancelled"):
		conditions.update(docstatus=1, status=status)
	for key in ("suspension_reason", "administrative_reason", "service_type", "premises"):
		if filters.get(key):
			if not isinstance(filters[key], str):
				frappe.throw(_("Invalid filters"))
			conditions[key] = filters[key]

	cycles = read_rows(
		"Service Status Cycle",
		["name", "docstatus", "status", "full_name", "service_contract", "contract_service",
		 "service_type", "premises", "suspension_reason", "administrative_reason",
		 "scheduled_suspension_date", "executed_suspension_date", "reconnection_final_amount",
		 "executed_reconnection_date", "reconnection_dle"],
		conditions, order_by="scheduled_suspension_date desc, creation desc, name asc",
	) or []
	for cycle in cycles:
		if cycle.docstatus == 2:
			cycle.status = "Cancelled"
		cycle.cancelled = cycle.status == "Cancelled"
		cycle.active_suspension = cycle.status in EXECUTED_OPEN_CYCLE_STATUSES
		if cycle.cancelled:
			cycle.reconnection_final_amount = 0
	if status == "Cancelled":
		cycles = [cycle for cycle in cycles if cycle.cancelled]

	live = [cycle for cycle in cycles if not cycle.cancelled]
	captures = {}
	if live and can_read_fields(
		"Service Status Cycle Obligation", ["debt_ledger_entry"], parent_doctype="Service Status Cycle",
	):
		captures = get_cycle_captured_obligation_names_batch([cycle.name for cycle in live])
	for cycle in live:
		if cycle.reconnection_dle:
			captures.setdefault(cycle.name, []).append(cycle.reconnection_dle)
	balances = get_visible_obligation_balances(captures)
	for cycle in cycles:
		cycle.balances = balances.get(cycle.name, {})
	return cycles


def get_cycle_captured_obligation_names_batch(cycle_names: list[str]) -> dict[str, list[str]]:
	"""Batch-read captured Debt Ledger Entry names for a set of Service Status Cycles."""
	cycles = sorted({c for c in (cycle_names or []) if c})
	if not cycles:
		return {}
	rows = frappe.get_all(
		"Service Status Cycle Obligation",
		filters={"parenttype": "Service Status Cycle", "parent": ["in", cycles]},
		fields=["parent", "debt_ledger_entry"],
		order_by="parent asc, idx asc",
	)
	grouped: dict[str, list[str]] = {c: [] for c in cycles}
	for row in rows:
		if row.debt_ledger_entry:
			grouped.setdefault(row.parent, []).append(row.debt_ledger_entry)
	return grouped


def validate_receipt_reconnection_reversal(receipt_name, dle, monthly_bill_group) -> None:
	if dle.reference_doctype == "Service Status Cycle":
		ssc_status = frappe.db.get_value("Service Status Cycle", dle.reference_name, "status", for_update=True)
		if ssc_status in ("Reconnection Scheduled", "Completed"):
			frappe.throw(
				_(
					"Cannot cancel Payment Receipt {0} because Service Status Cycle {1} is already '{2}'."
				).format(receipt_name, dle.reference_name, _(ssc_status))
			)
	captured_reconn = frappe.db.sql(
		"""
		SELECT ssc.name, ssc.status
		FROM `tabService Status Cycle` ssc
		INNER JOIN `tabService Status Cycle Obligation` ob ON ob.parent = ssc.name
		INNER JOIN `tabDebt Ledger Entry` captured ON captured.name = ob.debt_ledger_entry
		WHERE (
			ob.debt_ledger_entry = %s
			OR (%s IS NOT NULL AND (
				(captured.entry_type = 'Monthly Fee' AND captured.reference_doctype = 'Monthly Bill' AND captured.reference_name = %s)
				OR (captured.entry_type = 'Regularization Adjustment' AND COALESCE(captured.is_independent_charge, 0) = 0 AND captured.monthly_bill = %s)
			))
		)
		  AND ssc.docstatus = 1
		  AND ssc.status IN ('Reconnection Scheduled', 'Completed')
		LIMIT 1
		FOR UPDATE
		""",
		(dle.name, monthly_bill_group or None, monthly_bill_group, monthly_bill_group),
		as_dict=True,
	)
	if captured_reconn:
		frappe.throw(
			_(
				"Cannot cancel Payment Receipt {0} because obligation {1} enabled reconnection on {2} ({3})."
			).format(receipt_name, dle.name, captured_reconn[0].name, _(captured_reconn[0].status))
		)


def on_regularization_dependency_validation(
	doc,
	method=None,
	*,
	seal=None,
	check_mode: str = "bill_replacement",
	debt_names=(),
	monthly_bill: str | None = None,
	lock: bool = False,
) -> None:
	"""Owner dependency gate for Billing Regularization bill replacement and reversal."""
	message = regularization_blocker(debt_names, monthly_bill, check_mode=check_mode, lock=lock)
	seal.record("Service Status Cycle", ok=not message, reason=message or "")


def regularization_blocker(debt_names, monthly_bill, *, check_mode="bill_replacement", lock=False):
	names = tuple(sorted({str(d).strip() for d in (debt_names or ()) if d and str(d).strip()}))
	if not names:
		return None
	include_scheduled = check_mode == "bill_replacement"
	states = ("Suspension Scheduled",) if include_scheduled else ("",)
	lock_clause = " LOCK IN SHARE MODE" if lock else ""
	has_dep = bool(
		frappe.db.sql(
			f"""
			SELECT cycle.name
			FROM `tabService Status Cycle Obligation` obligation
			JOIN `tabService Status Cycle` cycle ON cycle.name = obligation.parent
			WHERE cycle.docstatus != 2
			  AND obligation.debt_ledger_entry IN %(debts)s
			  AND (cycle.executed_suspension_date IS NOT NULL OR cycle.status IN %(scheduled)s)
			LIMIT 1{lock_clause}
			""",
			{"debts": names, "scheduled": states},
		)
	)
	if has_dep:
		msg = (
			_("Monthly Bill {0} has refinancing or operational dependencies.").format(monthly_bill or names[0])
			if check_mode == "bill_replacement"
			else _("An executed service operation depends on this regularization.")
		)
		return msg
	return None



def assert_reconnection_not_completed_for_obligation(dle_name: str, operation_name: str) -> None:
	"""Owner check blocking Advance Operation cancellation once its Service Status Cycle reconnection is scheduled or completed."""
	ref = frappe.db.get_value(
		"Debt Ledger Entry",
		dle_name,
		["reference_doctype", "reference_name"],
		as_dict=True,
	)
	if not ref or ref.reference_doctype != "Service Status Cycle" or not ref.reference_name:
		return
	ssc_status = frappe.db.get_value(
		"Service Status Cycle", ref.reference_name, "status", for_update=True
	)
	if ssc_status in ("Reconnection Scheduled", "Completed"):
		frappe.throw(
			_(
				"Cannot cancel Advance Operation {0} because Service Status Cycle {1} is already '{2}'."
			).format(operation_name, ref.reference_name, _(ssc_status))
		)


def get_pending_operation_counts():
	from frappe.query_builder.functions import Count
	from qota.common.home import can_read_fields

	metrics = {}
	doctype = "Service Status Cycle"
	if can_read_fields(doctype, ("docstatus", "status")):
		scope = frappe.get_list(doctype, fields=["name", "status"], filters={"docstatus": 1,
			"status": ["in", ["Suspension Scheduled", "Reconnection Requested", "Pending Reconnection Payment", "Reconnection Scheduled"]]},
			run=False, order_by=None).as_("operations")
		rows = frappe.qb.from_(scope).select(scope.status, Count(scope.name)).groupby(scope.status).run()
		counts = dict(rows)
		metrics["suspensions"] = counts.get("Suspension Scheduled", 0)
		metrics["reconnections"] = counts.get("Reconnection Requested", 0) + counts.get("Pending Reconnection Payment", 0) + counts.get("Reconnection Scheduled", 0)

	return metrics

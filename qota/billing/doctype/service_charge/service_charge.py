# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Unified non-recurring Service Charge controller (Fine and Surcharge)."""

from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, today

from qota.billing.doctype.service_charge_rate.service_charge_rate import (
	resolve_and_validate_charge_amount,
)
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	clear_and_delete_debt,
	make_debt_ledger_entry,
)
from qota.governance.contract_closure import get_currency_quantum, to_decimal
from qota.governance.doctype.service_type.service_type import get_effective_policy_revision


ELIGIBLE_CS_STATUSES = ("Pending Activation", "Active", "Suspended")
CHARGE_TO_ENTRY_TYPE = {
	"Fine": "Service Fine",
	"Surcharge": "Surcharge",
}


class ServiceCharge(Document):
	"""Individual Fine or Surcharge applied to a Contract Service."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		allow_modification_applied: DF.Check
		amended_from: DF.Link | None
		amount: DF.Currency
		amount_modified_by: DF.Link | None
		charge_category: DF.Literal["", "Fine", "Surcharge"]
		charge_type: DF.Link
		contract_service: DF.Link
		default_amount: DF.Currency
		description: DF.SmallText
		full_name: DF.Data | None
		is_amount_modified: DF.Check
		modification_reason: DF.SmallText | None
		posting_date: DF.Date
		premises: DF.Link | None
		service_category: DF.Link | None
		service_charge_rate: DF.Link | None
		service_contract: DF.Link
		service_type: DF.Link | None
		status: DF.Literal["Draft", "Unpaid", "Partially Paid", "Paid", "Cancelled"]
		subscriber: DF.Link | None
	# end: auto-generated types

	def validate(self) -> None:
		self._validate_contract_and_service()
		self._validate_charge_type_and_rate()

	def on_submit(self) -> None:
		quantum, _prec = get_currency_quantum()
		if to_decimal(self.amount, quantum) >= quantum:
			self.db_set("status", "Unpaid")
			self._create_debt_ledger_entry()
		else:
			self.db_set("status", "Paid")

	def before_cancel(self) -> None:
		blocking_cycle = frappe.db.exists(
			"Service Status Cycle",
			{
				"source_service_charge": self.name,
				"status": ["!=", "Cancelled"],
			},
		)
		if blocking_cycle:
			frappe.throw(
				_(
					"Cannot cancel Service Charge {0} while active Service Status Cycle {1} references it."
				).format(self.name, blocking_cycle)
			)

	def on_cancel(self) -> None:
		clear_and_delete_debt("Service Charge", self.name)
		self.db_set("status", "Cancelled")

	def _validate_contract_and_service(self) -> None:
		if not self.service_contract:
			frappe.throw(_("Service Contract is required."))
		sc = frappe.db.get_value(
			"Service Contract",
			self.service_contract,
			["docstatus", "status", "subscriber", "full_name", "premises"],
			as_dict=True,
		)
		if not sc or sc.docstatus != 1 or sc.status != "Active":
			frappe.throw(_("Service Contract {0} must be submitted and Active.").format(self.service_contract))
		self.subscriber = sc.subscriber
		self.full_name = sc.full_name
		self.premises = sc.premises

		if not self.contract_service:
			frappe.throw(_("Contract Service is required."))
		cs = frappe.db.get_value(
			"Contract Service",
			self.contract_service,
			["service_contract", "service_type", "service_category", "status"],
			as_dict=True,
		)
		if not cs:
			frappe.throw(_("Contract Service {0} does not exist.").format(self.contract_service))
		if cs.service_contract != self.service_contract:
			frappe.throw(
				_("Contract Service {0} does not belong to Service Contract {1}.").format(
					self.contract_service, self.service_contract
				)
			)
		if cs.status not in ELIGIBLE_CS_STATUSES:
			frappe.throw(
				_("Cannot record a Service Charge on Contract Service {0} with status '{1}'.").format(
					self.contract_service, _(cs.status)
				)
			)
		self.service_type = cs.service_type
		self.service_category = cs.service_category

	def _validate_charge_type_and_rate(self) -> None:
		if not self.charge_type:
			frappe.throw(_("Service Charge Type is required."))
		ct = frappe.db.get_value(
			"Service Charge Type",
			self.charge_type,
			["charge_name", "charge_category", "is_active"],
			as_dict=True,
		)
		if not ct:
			frappe.throw(_("Service Charge Type {0} does not exist.").format(self.charge_type))
		if not cint(ct.is_active):
			frappe.throw(_("Service Charge Type '{0}' is inactive.").format(ct.charge_name))
		if ct.charge_category not in CHARGE_TO_ENTRY_TYPE:
			frappe.throw(
				_("Service Charge supports only Fine or Surcharge concepts, not '{0}'.").format(
					_(ct.charge_category)
				)
			)
		self.charge_category = ct.charge_category

		if self.charge_category == "Fine":
			if not cint(frappe.db.get_value("Service Type", self.service_type, "allows_fines")):
				frappe.throw(
					_("Service Type '{0}' does not allow issuing fines.").format(self.service_type)
				)

		posting_dt = self.posting_date or today()
		use_submitted = self.amount is not None and str(self.amount) != ""
		resolved = resolve_and_validate_charge_amount(
			charge_type=self.charge_type,
			target_date=posting_dt,
			service_type=self.service_type,
			service_category=self.service_category,
			submitted_amount=self.amount if use_submitted else None,
			use_submitted_amount=use_submitted,
			modification_reason=self.modification_reason,
		)
		self.service_charge_rate = resolved["rate_name"]
		self.default_amount = resolved["default_amount"]
		self.amount = resolved["amount"]
		self.is_amount_modified = resolved["is_amount_modified"]
		self.allow_modification_applied = resolved["allow_modification_applied"]
		self.amount_modified_by = resolved["amount_modified_by"]
		self.modification_reason = resolved["modification_reason"]

	def _create_debt_ledger_entry(self) -> None:
		entry_type = CHARGE_TO_ENTRY_TYPE[self.charge_category]
		make_debt_ledger_entry(
			contract_name=self.service_contract,
			entry_type=entry_type,
			amount=self.amount,
			ref_dt="Service Charge",
			ref_dn=self.name,
			description=self.description or f"{_(self.charge_category)}: {self.contract_service}",
			reference_date=self.posting_date,
		)


@frappe.whitelist(methods=["POST"])
def get_service_charge_preview(
	contract_service: str,
	charge_type: str,
	posting_date: str | None = None,
) -> dict:
	"""Preview service metadata and default rate for a draft Service Charge."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	if not (
		frappe.has_permission("Service Charge", "create")
		or frappe.has_permission("Service Charge", "write")
	):
		frappe.throw(_("Not permitted to access Service Charge."), frappe.PermissionError)

	cs = frappe.db.get_value(
		"Contract Service",
		contract_service,
		["service_contract", "service_type", "service_category", "status"],
		as_dict=True,
	)
	if not cs:
		frappe.throw(_("Contract Service {0} does not exist.").format(contract_service))

	resolved = resolve_and_validate_charge_amount(
		charge_type=charge_type,
		target_date=posting_date or today(),
		service_type=cs.service_type,
		service_category=cs.service_category,
	)
	return {
		"service_contract": cs.service_contract,
		"service_type": cs.service_type,
		"service_category": cs.service_category,
		"charge_category": resolved["charge_category"],
		"service_charge_rate": resolved["rate_name"],
		"default_amount": resolved["default_amount"],
		"amount": resolved["default_amount"],
		"allow_modification_applied": resolved["allow_modification_applied"],
	}


@frappe.whitelist(methods=["POST"])
def can_create_infraction_suspension(service_charge: str) -> dict:
	"""Check whether an infraction Service Status Cycle can be initiated from this Service Charge."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	frappe.has_permission("Service Charge", "read", throw=True)

	doc = frappe.get_doc("Service Charge", service_charge)
	if doc.docstatus != 1 or doc.charge_category != "Fine":
		return {"eligible": False}
	if not frappe.has_permission("Service Status Cycle", "create"):
		return {"eligible": False}

	allows_inf = cint(frappe.db.get_value("Service Charge Type", doc.charge_type, "allows_infraction_suspension"))
	if not allows_inf:
		return {"eligible": False}

	cs_status = frappe.db.get_value("Contract Service", doc.contract_service, "status")
	if cs_status != "Active":
		return {"eligible": False}

	policy = get_effective_policy_revision(doc.service_type, today())
	if not (cint(policy.get("is_suspendable")) and cint(policy.get("allow_suspension_for_infraction"))):
		return {"eligible": False}

	quantum, _prec = get_currency_quantum()
	dle = frappe.db.get_value(
		"Debt Ledger Entry",
		{"reference_doctype": "Service Charge", "reference_name": doc.name},
		["name", "outstanding_amount"],
		as_dict=True,
	)
	if not dle or to_decimal(dle.outstanding_amount, quantum) < quantum:
		return {"eligible": False}

	open_cycle = frappe.db.exists(
		"Service Status Cycle",
		{
			"contract_service": doc.contract_service,
			"status": ["not in", ["Completed", "Cancelled", "Closed by Termination"]],
		},
	)
	if open_cycle:
		return {"eligible": False}

	return {
		"eligible": True,
		"service_contract": doc.service_contract,
		"contract_service": doc.contract_service,
		"service_charge": doc.name,
	}

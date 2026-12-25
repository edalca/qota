# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Initial service connection charge controller linked to Contract Service and Service Charge Rate."""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, today
from qota.service_management.doctype.contract_service.contract_service import category_on_date

from qota.billing.doctype.service_charge_rate.service_charge_rate import (
	resolve_and_validate_charge_amount,
)
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	make_debt_ledger_entry,
	void_unsettled_debt_for_source,
)
from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.common.money import to_decimal
from qota.service_management.doctype.service_charge_type.service_charge_type import get_native_charge_type
from qota.common.transactions import block_document_rename, block_finalized_document_trash


ELIGIBLE_CS_STATUSES = ("Pending Activation", "Active", "Suspended")


class ConnectionBill(Document):
	"""Charge for connecting a Contract Service using the native Connection rate hierarchy."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		allow_modification_applied: DF.Check
		amended_from: DF.Link | None
		amount: DF.Currency
		amount_modified_by: DF.Link | None
		charge_type: DF.Link | None
		contract_service: DF.Link
		default_amount: DF.Currency
		description: DF.SmallText | None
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
		self.check_no_duplicate()
		self._resolve_and_validate_amount()

	def on_submit(self) -> None:
		quantum, _prec = get_currency_quantum()
		if to_decimal(self.amount, quantum) >= quantum:
			self.db_set("status", "Unpaid")
			self.create_debt_ledger_entry()
		else:
			self.db_set("status", "Paid")

	def before_cancel(self) -> None:
		if self.contract_service:
			cs = frappe.db.get_value(
				"Contract Service",
				self.contract_service,
				["status", "service_type"],
				as_dict=True,
			)
			if cs and cs.status != "Pending Activation":
				requires_conn = cint(frappe.db.get_value("Service Type", cs.service_type, "requires_connection_charge"))
				if requires_conn:
					frappe.throw(
						_(
							"Cannot cancel Connection Bill {0} because Contract Service {1} is already {2}."
						).format(self.name, self.contract_service, _(cs.status))
					)

	def on_cancel(self) -> None:
		self.remove_debt_ledger_entry()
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
			frappe.throw(_("Contract Service is required for Connection Bill."))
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
				_("Cannot issue a Connection Bill for Contract Service {0} with status '{1}'.").format(
					self.contract_service, _(cs.status)
				)
			)
		self.service_type = cs.service_type
		self.service_category = category_on_date(self.contract_service, self.posting_date or today())

	def _resolve_and_validate_amount(self) -> None:
		native_type = get_native_charge_type("Connection")
		posting_dt = self.posting_date or today()
		use_submitted = self.amount is not None and str(self.amount) != ""
		resolved = resolve_and_validate_charge_amount(
			charge_type=native_type,
			target_date=posting_dt,
			service_type=self.service_type,
			service_category=self.service_category,
			submitted_amount=self.amount if use_submitted else None,
			use_submitted_amount=use_submitted,
			modification_reason=self.modification_reason,
		)
		self.charge_type = resolved["charge_type"]
		self.service_charge_rate = resolved["rate_name"]
		self.default_amount = resolved["default_amount"]
		self.amount = resolved["amount"]
		self.is_amount_modified = resolved["is_amount_modified"]
		self.allow_modification_applied = resolved["allow_modification_applied"]
		self.amount_modified_by = resolved["amount_modified_by"]
		self.modification_reason = resolved["modification_reason"]

	def check_no_duplicate(self) -> None:
		"""Raise an error if an active Connection Bill already exists for this Contract Service."""
		existing = frappe.db.exists(
			"Connection Bill",
			{
				"contract_service": self.contract_service,
				"docstatus": ["!=", 2],
				"name": ["!=", self.name or ""],
			},
		)
		if existing:
			frappe.throw(
				_("A Connection Bill ({0}) already exists for Contract Service {1}.").format(
					existing, self.contract_service
				)
			)

	def create_debt_ledger_entry(self) -> None:
		"""Create a Debt Ledger Entry for the connection fee amount."""
		description = self.description or _("Connection fee for Contract Service {0} ({1}).").format(
			self.contract_service, self.service_contract
		)
		make_debt_ledger_entry(
			contract_name=self.service_contract,
			entry_type="Connection Fee",
			amount=self.amount,
			ref_dt="Connection Bill",
			ref_dn=self.name,
			description=description,
			reference_date=self.posting_date,
			covered_services=[self.contract_service] if self.contract_service else None,
		)

	def remove_debt_ledger_entry(self) -> None:
		"""Causally void the associated Debt Ledger Entry when this charge is cancelled."""
		void_unsettled_debt_for_source("Connection Bill", self.name)

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def on_trash(self):
		block_finalized_document_trash(self)


@frappe.whitelist(methods=["POST"])
def get_connection_charge_preview(contract_service: str, posting_date: str | None = None) -> dict:
	"""Preview native Connection rate metadata and modification policy for a Contract Service."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	if not (
		frappe.has_permission("Connection Bill", "create")
		or frappe.has_permission("Connection Bill", "write")
	):
		frappe.throw(_("Not permitted to access Connection Bill."), frappe.PermissionError)

	cs = frappe.db.get_value(
		"Contract Service",
		contract_service,
		["service_contract", "service_type", "service_category", "status"],
		as_dict=True,
	)
	if not cs:
		frappe.throw(_("Contract Service {0} does not exist.").format(contract_service))
	frappe.has_permission("Contract Service", "read", doc=contract_service, throw=True)
	if cs.service_contract:
		frappe.has_permission("Service Contract", "read", doc=cs.service_contract, throw=True)

	native_type = get_native_charge_type("Connection")
	resolved = resolve_and_validate_charge_amount(
		charge_type=native_type,
		target_date=posting_date or today(),
		service_type=cs.service_type,
		service_category=category_on_date(contract_service, posting_date or today()),
	)
	return {
		"service_contract": cs.service_contract,
		"service_type": cs.service_type,
		"service_category": category_on_date(contract_service, posting_date or today()),
		"charge_type": resolved["charge_type"],
		"service_charge_rate": resolved["rate_name"],
		"default_amount": resolved["default_amount"],
		"amount": resolved["default_amount"],
		"allow_modification_applied": resolved["allow_modification_applied"],
	}


def on_debt_effect(doc, method=None) -> None:
	if doc.reference_doctype != "Connection Bill" or not doc.reference_name or doc.docstatus == 2:
		return
	source = frappe.db.get_value(
		"Connection Bill", doc.reference_name, ["docstatus", "status"], as_dict=True, for_update=True,
	)
	if source and source.docstatus == 1:
		status = doc.status
		if source.status != status:
			frappe.db.set_value("Connection Bill", doc.reference_name, "status", status, update_modified=False)

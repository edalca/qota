# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, getdate

from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	make_debt_ledger_entry,
	void_unsettled_debt_for_source,
)
from qota.service_management.doctype.contract_service.contract_service import reconnect_service
from qota.common.transactions import block_document_rename, block_finalized_document_trash


_LEGACY_MSG = _(
	"Service Reconnection has been operationally replaced by Service Status Cycle. Issue and execute reconnections from Service Status Cycle."
)


class ServiceReconnection(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		amended_from: DF.Link | None
		billing_basis: DF.Literal["", "Flat Rate", "Metered"]
		execution_date: DF.Date | None
		full_name: DF.Data | None
		initial_reading: DF.Float
		premises: DF.Link | None
		reconnection_fee: DF.Currency
		remarks: DF.SmallText | None
		service_contract: DF.Link
		service_suspension: DF.Link
		status: DF.Literal["Draft", "Unpaid", "Paid", "Scheduled", "Executed", "Cancelled"]
		subscriber: DF.Link | None
	# end: auto-generated types

	def validate(self) -> None:
		"""Retired operational controller; blocked outside migration."""
		if not (frappe.flags.get("in_patch") or self.flags.get("_allow_legacy_migration")):
			frappe.throw(_LEGACY_MSG)
		self.validate_contract_status()
		self.enforce_fee_rules()
		self.set_default_remarks()

	def before_submit(self) -> None:
		if not (frappe.flags.get("in_patch") or self.flags.get("_allow_legacy_migration")):
			frappe.throw(_LEGACY_MSG)

	def before_cancel(self) -> None:
		if not (frappe.flags.get("in_patch") or self.flags.get("_allow_legacy_migration")):
			frappe.throw(_LEGACY_MSG)

	def set_default_remarks(self) -> None:
		"""Populate remarks with a default message if not already set."""
		if self.remarks:
			return

		suspension = frappe.db.get_value(
			"Service Suspension",
			self.service_suspension,
			["suspension_type"],
			as_dict=True,
		)
		if not suspension:
			return

		fee_line = (
			f"{_('Reconnection Fee')}: {frappe.utils.fmt_money(flt(self.reconnection_fee))}"
			if flt(self.reconnection_fee) > 0
			else _("Free Reconnection")
		)

		self.remarks = (
			f"{_('Reconnection for contract')} {self.service_contract} | "
			f"{_('Previous suspension')}: {_(suspension.suspension_type)} | "
			f"{fee_line}"
		)

	def validate_contract_status(self) -> None:
		"""Ensures the contract has an active executed suspension eligible for reconnection."""
		contract = frappe.db.get_value(
			"Service Contract",
			self.service_contract,
			["docstatus", "status", "suspended_since"],
			as_dict=True,
			for_update=True,
		)
		has_suspended_service = bool(
			frappe.db.exists(
				"Contract Service",
				{"service_contract": self.service_contract, "status": "Suspended"},
			)
		)
		if (
			not contract
			or contract.docstatus != 1
			or contract.status in ("Draft", "Closed", "Cancelled")
			or (contract.status != "Suspended" and not contract.suspended_since and not has_suspended_service)
		):
			frappe.throw(
				_("Contract {0} is not suspended. Reconnection not applicable.").format(self.service_contract)
			)
		suspension = frappe.db.get_value("Service Suspension", self.service_suspension,
			["docstatus", "status", "service_contract", "effective_date", "executed_date"], as_dict=True, for_update=True)
		if (not suspension or suspension.docstatus != 1 or suspension.status != "Executed"
			or suspension.service_contract != self.service_contract or not suspension.executed_date
			or not suspension.effective_date or suspension.effective_date != contract.suspended_since):
			frappe.throw(_("The reconnection must reference the current executed suspension of this contract."))
		current = frappe.get_all("Service Suspension", filters={"service_contract": self.service_contract,
			"docstatus": 1, "status": "Executed", "effective_date": contract.suspended_since}, pluck="name")
		if current != [self.service_suspension]:
			frappe.throw(_("The current suspension cannot be determined unambiguously."))
		duplicate = frappe.db.exists(self.doctype, {"service_suspension": self.service_suspension,
			"docstatus": ["<", 2], "name": ["!=", self.name]})
		if duplicate:
			frappe.throw(_("A reconnection order already exists for this suspension."))

	def enforce_fee_rules(self) -> None:
		"""
		The reconnection fee is 0 when the subscriber requested the cut.
		A debt or fine suspension keeps the fee from Billing Settings.
		"""
		last_suspension = frappe.db.get_value(
			"Service Suspension",
			{"name": self.service_suspension, "status": "Executed", "docstatus": 1},
			["suspension_type"],
			as_dict=True,
			order_by="creation desc",
		)

		if last_suspension:
			is_free = last_suspension.suspension_type == "Subscriber Request"

			if is_free:
				self.reconnection_fee = 0
				if not self.remarks:
					self.remarks = _("Free Reconnection: Previous suspension was due to {0}.").format(
						_(last_suspension.suspension_type)
					)
			elif self.is_new() and not self.reconnection_fee:
				# Not free and new document: load the default fee from settings
				default_fee = frappe.db.get_single_value("Billing Settings", "reconnection_fee_item")
				self.reconnection_fee = flt(default_fee)

	def on_submit(self) -> None:
		"""
		Handles financial impact. If fee > 0, creates debt.
		If fee = 0, goes straight to Paid to allow immediate work.
		"""
		service_contract = frappe.get_doc("Service Suspension", self.service_suspension).service_contract

		if flt(self.reconnection_fee) > 0:
			self.db_set("status", "Unpaid")
			make_debt_ledger_entry(
				contract_name=service_contract,
				entry_type="Reconnection Fee",
				amount=flt(self.reconnection_fee),
				ref_dt=self.doctype,
				ref_dn=self.name,
				description=_("Reconnection Fee - Order {0}").format(self.name),
			)
		else:
			self.db_set("status", "Paid")

	def on_cancel(self) -> None:
		"""Cleans up financial records."""
		void_unsettled_debt_for_source(self.doctype, self.name)
		self.db_set("status", "Cancelled")

	@frappe.whitelist()
	def execute_reconnection_logic(self, initial_reading: float, execution_date: str) -> None:
		"""
		Technically restores the water supply and reactivates the contract.
		"""
		self.check_permission("write")
		self.reload()
		self.validate_contract_status()
		current = frappe.db.get_value(self.doctype, self.name,
			["docstatus", "status", "execution_date"], as_dict=True, for_update=True)
		if not (frappe.flags.get("in_patch") or self.flags.get("_allow_legacy_migration")):
			frappe.throw(_LEGACY_MSG)
		if not current or current.docstatus != 1 or current.execution_date or current.status not in ["Paid", "Scheduled"]:
			frappe.throw(_("Cannot execute. Payment is required for this reconnection."))
		self.reload()
		if not execution_date or getdate(execution_date) < getdate(frappe.db.get_value("Service Suspension", self.service_suspension, "executed_date")):
			frappe.throw(_("The execution date cannot precede the technical suspension date."))
		if flt(self.reconnection_fee) > 0:
			debts = frappe.db.sql("""SELECT name, service_contract, entry_type, docstatus, status,
				outstanding_amount, amount FROM `tabDebt Ledger Entry`
				WHERE reference_doctype=%s AND reference_name=%s FOR UPDATE""", (self.doctype, self.name), as_dict=True)
			if (len(debts) != 1 or debts[0].service_contract != self.service_contract
				or debts[0].entry_type != "Reconnection Fee" or debts[0].docstatus == 2
				or debts[0].status != "Paid" or flt(debts[0].outstanding_amount) > 0.01
				or flt(debts[0].amount) != flt(self.reconnection_fee)):
				frappe.throw(_("The current reconnection obligation must be settled before execution."))

		self.initial_reading = flt(initial_reading)
		self.execution_date = execution_date
		self.status = "Executed"
		self.save()
		service_contract = frappe.get_doc("Service Suspension", self.service_suspension).service_contract
		contract_doc = frappe.get_doc("Service Contract", service_contract)
		frappe.db.set_value(
			"Service Contract",
			service_contract,
			{
				"status": "Active",
				"reactivation_date": self.execution_date,
				"suspended_since": None,
				"suspension_reason": "",
			},
			update_modified=False,
		)
		contract_doc.add_log_entry(
			change_type="Status Change",
			field="Service Reconnection",
			description=_("Service restored via technical order {0}").format(self.name),
			op_date=self.execution_date,
			reference_doctype=self.doctype,
			reference_name=self.name,
		)

		suspended_services = frappe.get_all(
			"Contract Service",
			filters={"service_contract": service_contract, "status": "Suspended"},
			pluck="name",
			order_by="creation asc, name asc",
		)
		if len(suspended_services) == 1:
			reconnect_service(
				contract_service=suspended_services[0],
				effective_date=self.execution_date,
				reference_doctype=self.doctype,
				reference_name=self.name,
				initial_reading=self.initial_reading,
				notes=self.remarks,
			)
		# Create meter reading if metered
		if self.billing_basis == "Metered":
			self.create_start_reading()

		self.run_method("on_technical_execution")

	def create_start_reading(self) -> None:
		"""Starts the new billing cycle with a fresh reading."""
		suspension = frappe.get_doc("Service Suspension", self.service_suspension)
		service_contract = suspension.service_contract
		reading = frappe.new_doc("Meter Reading")
		reading.service_contract = service_contract
		if getattr(self, "contract_service", None):
			reading.contract_service = self.contract_service
		elif getattr(suspension, "contract_service", None):
			reading.contract_service = suspension.contract_service
		else:
			metered_cs = frappe.get_all(
				"Contract Service",
				filters={"service_contract": service_contract, "billing_basis": "Metered"},
				pluck="name",
			)
			if len(metered_cs) == 1:
				reading.contract_service = metered_cs[0]
		reading.reading_type = "Reconnection Start"
		reading.reading_date = self.execution_date
		reading.current_reading = self.initial_reading
		reading.remarks = _("Start reading (Reconnection Order {0})").format(self.name)
		reading.insert(ignore_permissions=True)
		reading.submit()

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def on_trash(self):
		block_finalized_document_trash(self)


def on_debt_effect(doc, method=None) -> None:
	if doc.reference_doctype != "Service Reconnection" or not doc.reference_name or doc.docstatus == 2:
		return
	source = frappe.db.get_value(
		"Service Reconnection", doc.reference_name, ["docstatus", "status", "execution_date"], as_dict=True, for_update=True,
	)
	if source and source.docstatus == 1 and not source.execution_date and source.status != "Executed":
		status = "Paid" if doc.status == "Paid" else "Unpaid"
		if source.status != status:
			frappe.db.set_value("Service Reconnection", doc.reference_name, "status", status, update_modified=False)

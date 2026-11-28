# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Controlled FIFO advance operations: Application, Transfer, Refund, and Renunciation."""

from __future__ import annotations

import json
from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from qota.billing.doctype.service_charge.service_charge import (
	reverse_triggered_late_surcharges,
)
from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import (
	EXCEPTIONAL_ADVANCE_CONCEPTS,
	consume_advance_fifo,
	get_contract_advance_balance,
	plan_advance_allocations,
	record_advance_credit,
	reverse_advance_movements_for_reference,
)
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	apply_dle_settlement,
	get_uncovered_reconnection_obligations,
	validate_chronological_settlement,
)
from qota.collections.doctype.debt_refinancing.debt_refinancing import expire_overdue_proposals
from qota.collections.naming import next_advance_document_name
from qota.common.events import queue_domain_event
from qota.common.money import get_currency_quantum, to_decimal


OPERATION_TYPES = ("Application", "Transfer", "Refund", "Renunciation")


class AdvanceOperation(Document):
	"""Submittable coordinator for Application, Transfer, Refund, and Renunciation on contract advances."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF
		from qota.collections.doctype.advance_operation_allocation.advance_operation_allocation import (
			AdvanceOperationAllocation,
		)

		allocations: DF.Table[AdvanceOperationAllocation]
		amended_from: DF.Link | None
		amount: DF.Currency
		authorization_reference: DF.Data | None
		available_balance_snapshot: DF.Currency
		destination_contract: DF.Link | None
		destination_subscriber: DF.Link | None
		no_cash_outflow_acknowledged: DF.Check
		operation_type: DF.Literal["Application", "Transfer", "Refund", "Renunciation"]
		posting_date: DF.Date
		reason: DF.SmallText
		remaining_advance_balance: DF.Currency
		refund_mode: DF.Literal["", "Cash", "Bank Transfer", "Check"]
		service_contract: DF.Link
		status: DF.Literal["Draft", "Executed", "Cancelled"]
		subscriber: DF.Link | None
		treasury_reference: DF.Data | None
	# end: auto-generated types

	def autoname(self) -> None:
		self.name = next_advance_document_name(self)

	def validate(self) -> None:
		if self.operation_type not in OPERATION_TYPES:
			frappe.throw(_("Invalid Advance Operation type '{0}'.").format(self.operation_type))
		if not (self.reason or "").strip():
			frappe.throw(_("Reason is required for every Advance Operation."))

		submitting = cint(self.docstatus) == 1
		if submitting and self.operation_type == "Transfer":
			contracts = {self.service_contract: _("Service Contract"), self.destination_contract: _("Destination Contract")}
			for contract in sorted(contracts, key=lambda name: name or ""):
				self._validate_contract(contract, label=contracts[contract], for_update=True)
		else:
			self._validate_contract(self.service_contract, label=_("Service Contract"), for_update=submitting)
		if submitting:
			expire_overdue_proposals(self.service_contract)

		quantum, _prec = get_currency_quantum()
		if self.operation_type == "Application":
			self._validate_application(quantum)
		else:
			avail = get_contract_advance_balance(self.service_contract, lock=submitting)
			self.available_balance_snapshot = float(avail)
			if self.operation_type == "Transfer":
				self._validate_transfer(quantum, avail)
			elif self.operation_type == "Refund":
				self._validate_refund(quantum, avail)
			else:
				self._validate_renunciation(quantum, avail)

		if self.docstatus == 0:
			self.status = "Draft"

	def _validate_contract(self, contract_name: str | None, *, label: str, for_update: bool = False) -> None:
		if not contract_name:
			frappe.throw(_("{0} is required.").format(label))
		sc = frappe.db.get_value(
			"Service Contract",
			contract_name,
			["docstatus", "status", "subscriber"],
			as_dict=True,
			for_update=for_update,
		)
		if not sc or cint(sc.docstatus) != 1 or sc.status != "Active":
			frappe.throw(_("{0} {1} must be submitted and Active.").format(label, contract_name))

		if contract_name == self.service_contract:
			self.subscriber = sc.subscriber

	def _validate_application(self, quantum: Decimal) -> None:
		self.destination_contract = None
		self.destination_subscriber = None
		self.no_cash_outflow_acknowledged = 0

		if not (self.authorization_reference or "").strip():
			frappe.throw(_("Record the subscriber's authorization for this application."))
		if not self.allocations:
			frappe.throw(_("Select at least one obligation in Allocations for manual advance application."))

		seen: set[str] = set()
		by_concept: dict[str, dict[str, Decimal]] = {}
		total_req = Decimal("0").quantize(quantum)
		requests = []

		for row in self.allocations:
			if not row.debt_ledger_entry:
				frappe.throw(_("Debt Ledger Entry is required in every allocation row."))
			if row.debt_ledger_entry in seen:
				frappe.throw(_("Duplicate obligation {0} in Allocations.").format(row.debt_ledger_entry))
			seen.add(row.debt_ledger_entry)

			dle = frappe.db.get_value(
				"Debt Ledger Entry",
				row.debt_ledger_entry,
				[
					"name",
					"docstatus",
					"service_contract",
					"entry_type",
					"billing_period",
					"outstanding_amount",
					"is_reserved",
					"reserved_by_refinancing",
				],
				as_dict=True,
				for_update=cint(self.docstatus) == 1,
			)
			if not dle or cint(dle.docstatus) == 2 or dle.service_contract != self.service_contract:
				frappe.throw(_("Invalid Debt Ledger Entry {0} for this contract.").format(row.debt_ledger_entry))
			if cint(dle.is_reserved):
				frappe.throw(
					_("Obligation {0} is reserved by Debt Refinancing {1} and cannot receive advance applications.").format(
						dle.name, dle.reserved_by_refinancing
					)
				)
			if dle.entry_type not in EXCEPTIONAL_ADVANCE_CONCEPTS:
				frappe.throw(
					_("Obligation concept '{0}' cannot be settled with contract advances.").format(
						_(dle.entry_type)
					)
				)

			out_dec = to_decimal(dle.outstanding_amount, quantum)
			if out_dec < quantum:
				frappe.throw(_("Obligation {0} has no outstanding balance.").format(dle.name))

			app_dec = to_decimal(row.applied_amount, quantum)
			if app_dec < quantum:
				frappe.throw(_("Applied Amount must be greater than zero for {0}.").format(dle.name))
			if app_dec > out_dec:
				frappe.throw(
					_("Applied Amount ({0}) exceeds outstanding balance ({1}) on {2}.").format(
						app_dec, out_dec, dle.name
					)
				)

			row.entry_type = dle.entry_type
			row.billing_period = dle.billing_period
			row.outstanding_before = float(out_dec)
			row.outstanding_after = float(out_dec - app_dec)
			row.applied_amount = float(app_dec)

			total_req = (total_req + app_dec).quantize(quantum)
			by_concept.setdefault(dle.entry_type, {})[dle.name] = app_dec
			requests.append((dle.name, dle.entry_type, app_dec))

		for concept, payments in by_concept.items():
			validate_chronological_settlement(
				self.service_contract, concept, payments, quantum, for_update=cint(self.docstatus) == 1
			)
		requested_by_debt = {key: amount for key, _concept, amount in requests}
		for key in by_concept.get("Reconnection Fee", {}):
			cycle, uncovered = get_uncovered_reconnection_obligations(key, requested_by_debt, quantum)
			if uncovered:
				frappe.throw(_("Settle the captured obligations of {0} before paying the reconnection fee.").format(cycle))

		requests.sort(key=lambda request: request[1] == "Reconnection Fee")
		allocations, pool = plan_advance_allocations(
			self.service_contract, requests, lock=cint(self.docstatus) == 1
		)
		self.available_balance_snapshot = float(pool)
		for key, concept, amount in requests:
			if allocations[key] < amount:
				frappe.throw(
					_(
						"Insufficient eligible advance balance for {0}: requested {1}, eligible available {2}."
					).format(_(concept), amount, allocations[key])
				)

		self.amount = float(total_req)
		self.remaining_advance_balance = float(pool - total_req)

	def _validate_transfer(self, quantum: Decimal, avail: Decimal) -> None:
		self.allocations = []
		self.no_cash_outflow_acknowledged = 0
		if cint(self.docstatus) == 0:
			self._validate_contract(self.destination_contract, label=_("Destination Contract"))
		if self.destination_contract == self.service_contract:
			frappe.throw(_("Destination Contract must differ from source Service Contract."))
		if not (self.authorization_reference or "").strip():
			frappe.throw(_("Subscriber Authorization Reference is required for advance transfers."))
		amt = to_decimal(self.amount, quantum)
		if amt < quantum:
			frappe.throw(_("Transfer amount must be greater than zero."))
		if amt > avail:
			frappe.throw(
				_("Transfer amount ({0}) exceeds available advance balance ({1}).").format(amt, avail)
			)
		self.amount = float(amt)

	def _validate_refund(self, quantum: Decimal, avail: Decimal) -> None:
		self.allocations = []
		self.destination_contract = None
		self.destination_subscriber = None
		self.no_cash_outflow_acknowledged = 0
		if not (self.authorization_reference or "").strip():
			frappe.throw(_("Subscriber Authorization Reference is required for advance refunds."))
		amt = to_decimal(self.amount, quantum)
		if amt < quantum:
			frappe.throw(_("Refund amount must be greater than zero."))
		if amt > avail:
			frappe.throw(
				_("Refund amount ({0}) exceeds available advance balance ({1}).").format(amt, avail)
			)
		self.amount = float(amt)

	def _validate_renunciation(self, quantum: Decimal, avail: Decimal) -> None:
		self.allocations = []
		self.destination_contract = None
		self.destination_subscriber = None
		self.no_cash_outflow_acknowledged = 1
		if not (self.authorization_reference or "").strip():
			frappe.throw(_("Subscriber Authorization Reference is required for advance renunciation."))
		amt = to_decimal(self.amount, quantum)
		if amt < quantum:
			frappe.throw(_("Renunciation amount must be greater than zero."))
		if amt > avail:
			frappe.throw(
				_("Renunciation amount ({0}) exceeds available advance balance ({1}).").format(amt, avail)
			)
		self.amount = float(amt)

	def on_submit(self) -> None:
		quantum, _prec = get_currency_quantum()

		if self.operation_type == "Transfer":
			consumptions = consume_advance_fifo(
				self.service_contract,
				to_decimal(self.amount, quantum),
				movement_type="Transfer Out",
				reference_doctype="Advance Operation",
				reference_name=self.name,
				counterparty_contract=self.destination_contract,
				reason=self.reason,
			)
			for c in consumptions:
				eligible_list = None
				if c.get("eligible_concepts_json"):
					try:
						eligible_list = json.loads(c["eligible_concepts_json"])
					except (TypeError, ValueError):
						eligible_list = None
				record_advance_credit(
					self.destination_contract,
					c["amount"],
					movement_type="Transfer In",
					reference_doctype="Advance Operation",
					reference_name=self.name,
					authorized_destination=c.get("authorized_destination") or "Monthly Fee Only",
					eligible_concepts=eligible_list,
					origin_payment_receipt=c.get("origin_payment_receipt"),
					counterparty_contract=self.service_contract,
					reason=self.reason,
				)
			event_name = "advance_transferred"
			event_payload = {
				"service_contract": self.service_contract,
				"destination_contract": self.destination_contract,
				"advance_operation": self.name,
				"amount": float(self.amount),
			}

		elif self.operation_type == "Application":
			for row in sorted(self.allocations, key=lambda row: row.entry_type == "Reconnection Fee"):
				app_dec = to_decimal(row.applied_amount, quantum)
				consume_advance_fifo(
					self.service_contract,
					app_dec,
					movement_type="Manual Application",
					reference_doctype="Advance Operation",
					reference_name=self.name,
					concept=row.entry_type,
					debt_ledger_entry=row.debt_ledger_entry,
					reason=self.reason,
				)
				apply_dle_settlement(
					row.debt_ledger_entry,
					advance_delta=app_dec,
					trigger={"doctype": "Advance Operation", "name": self.name},
				)
			event_name = "advance_applied"
			event_payload = {
				"service_contract": self.service_contract,
				"advance_operation": self.name,
				"amount": float(self.amount),
				"mode": "Manual",
			}

		elif self.operation_type == "Refund":
			consume_advance_fifo(
				self.service_contract,
				to_decimal(self.amount, quantum),
				movement_type="Refund",
				reference_doctype="Advance Operation",
				reference_name=self.name,
				reason=self.reason,
			)
			event_name = "advance_refunded"
			event_payload = {
				"service_contract": self.service_contract,
				"advance_operation": self.name,
				"amount": float(self.amount),
				"refund_mode": self.refund_mode,
			}

		else:
			# Renunciation: zero cash outflow
			consume_advance_fifo(
				self.service_contract,
				to_decimal(self.amount, quantum),
				movement_type="Renunciation",
				reference_doctype="Advance Operation",
				reference_name=self.name,
				reason=self.reason,
			)
			event_name = "advance_renounced"
			event_payload = {
				"service_contract": self.service_contract,
				"advance_operation": self.name,
				"amount": float(self.amount),
				"cash_outflow": 0.0,
			}

		self.db_set("status", "Executed")
		queue_domain_event(
			event_name,
			event_payload,
			source_doctype="Advance Operation",
			source_name=self.name,
		)

	def before_cancel(self) -> None:
		contracts = {self.service_contract}
		if self.operation_type == "Transfer" and self.destination_contract:
			contracts.add(self.destination_contract)
		statuses = {
			contract: frappe.db.get_value("Service Contract", contract, "status", for_update=True)
			for contract in sorted(contracts)
		}
		sc_status = statuses[self.service_contract]
		if sc_status == "Closed":
			frappe.throw(_("Cannot cancel Advance Operation on a Closed Service Contract."))
		if self.operation_type == "Transfer" and self.destination_contract:
			dest_status = statuses[self.destination_contract]
			if dest_status == "Closed":
				frappe.throw(_("Cannot cancel Transfer because Destination Contract is Closed."))

		if self.operation_type == "Application":
			quantum, _prec = get_currency_quantum()
			for row in self.allocations or []:
				dle = frappe.db.get_value(
					"Debt Ledger Entry",
					row.debt_ledger_entry,
					["refinanced_amount", "is_reserved", "entry_type", "reference_doctype", "reference_name"],
					as_dict=True,
					for_update=True,
				)
				if not dle:
					continue
				if to_decimal(dle.refinanced_amount, quantum) >= quantum or cint(dle.is_reserved):
					frappe.throw(
						_("Cannot cancel Advance Operation {0} because obligation {1} is refinanced or reserved.").format(
							self.name, row.debt_ledger_entry
						)
					)
				if dle.reference_doctype == "Service Status Cycle":
					ssc_status = frappe.db.get_value("Service Status Cycle", dle.reference_name, "status")
					if ssc_status in ("Reconnection Scheduled", "Completed"):
						frappe.throw(
							_("Cannot cancel Advance Operation {0} because reconnection {1} is already scheduled or completed.").format(
								self.name, dle.reference_name
							)
						)

	def on_cancel(self) -> None:
		quantum, _prec = get_currency_quantum()
		if self.operation_type == "Application":
			for row in self.allocations or []:
				app_dec = to_decimal(row.applied_amount, quantum)
				if app_dec >= quantum:
					apply_dle_settlement(row.debt_ledger_entry, advance_delta=-app_dec)
			reverse_triggered_late_surcharges("Advance Operation", self.name)

		reverse_advance_movements_for_reference(
			"Advance Operation",
			self.name,
			actor_user=frappe.session.user,
			reason=_("Cancellation of Advance Operation {0}").format(self.name),
		)
		self.db_set("status", "Cancelled")


@frappe.whitelist(methods=["GET", "POST"])
def get_advance_operation_balance(service_contract: str) -> float:
	"""Return a read-only balance for the draft operation."""
	frappe.has_permission("Advance Operation", "create", throw=True)
	frappe.has_permission("Service Contract", "read", doc=service_contract, throw=True)
	return float(get_contract_advance_balance(service_contract))

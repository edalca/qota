# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Authorized conversion, transfer, refund, and renunciation of contract balances."""

from __future__ import annotations

from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import cint, getdate

from qota.billing.doctype.service_charge.service_charge import reverse_triggered_late_surcharges
from qota.collections.doctype.bank_account.bank_account import (
	clean_bank_statement_reference,
	get_authorized_bank_account,
)
from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import (
	AVAILABLE_CREDIT,
	BALANCE_TYPES,
	MONTHLY_ADVANCE,
	consume_advance_fifo,
	get_contract_balance_breakdown,
	get_contract_cash_refundable_breakdown,
	record_available_credit,
	reverse_advance_movements_for_reference,
)
from qota.collections.doctype.collections_settings.collections_settings import get_collections_settings
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import apply_dle_settlement
from qota.service_management.doctype.service_contract.service_contract import lock_service_contracts
from qota.service_management.doctype.service_status_cycle.service_status_cycle import (
	assert_reconnection_not_completed_for_obligation,
)
from qota.common.dates import local_today
from qota.common.naming import next_document_name
from qota.common.events import queue_domain_event
from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.common.money import to_decimal
from qota.treasury.doctype.cash_session.cash_session import (
	get_and_lock_active_cash_session,
	get_operator_cash_session_status,
)
from qota.treasury.doctype.treasury_account.treasury_account import get_authorized_treasury_account
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import (
	get_container_balances,
	validate_movement_time,
	record_treasury_movement,
)
from qota.treasury.doctype.treasury_opening_balance.treasury_opening_balance import (
	get_confirmed_bank_opening_balance,
)
from qota.treasury.doctype.treasury_settings.treasury_settings import (
	assert_treasury_enabled,
	is_treasury_enabled,
)
from qota.common.transactions import DocumentWithProtectedChildren, block_document_rename, block_finalized_document_trash, validate_child_row_provenance


OPERATION_TYPES = ("Conversion", "Transfer", "Refund", "Renunciation")
BOTH_BALANCES = "Both Balances"
OUT_MOVEMENTS = {"Conversion": "Conversion Out", "Transfer": "Transfer Out", "Refund": "Refund", "Renunciation": "Renunciation"}
EVENTS = {"Conversion": "advance_converted", "Transfer": "advance_transferred", "Refund": "advance_refunded", "Renunciation": "advance_renounced"}


class AdvanceOperation(DocumentWithProtectedChildren):
	_execution_issuer = object()

	"""Submittable coordinator of authorized balance movements and their reversals."""

	def autoname(self) -> None:
		self.name = next_document_name(self)

	def load_doc_before_save(self, *, raise_exception: bool = False):
		is_treasury_enabled(for_financial_operation=True)
		if cint(self.docstatus) in (1, 2):
			lock_service_contracts([self.service_contract, self.destination_contract])
		return super().load_doc_before_save(raise_exception=raise_exception)

	def validate(self) -> None:
		validate_child_row_provenance(self, 'allocations', 'Advance Operation Allocation', frozen=self.docstatus in (1, 2))
		if self.operation_type == "Application":
			frappe.throw(_("Convert monthly advances to available credit and use a Payment Receipt to pay obligations."))
		if self.operation_type not in OPERATION_TYPES:
			frappe.throw(_("Invalid Advance Operation type '{0}'.").format(self.operation_type))
		if not (self.reason or "").strip():
			frappe.throw(_("Reason is required for every Advance Operation."))
		if not (self.authorization_reference or "").strip():
			frappe.throw(_("Record the subscriber's authorization for this balance operation."))

		submitting = cint(self.docstatus) == 1
		source = self._validate_contract(self.service_contract, _("Service Contract"), for_update=submitting)
		self.subscriber = source.subscriber
		settings = get_collections_settings()
		self.allocations = []
		self.no_cash_outflow_acknowledged = int(self.operation_type == "Renunciation")
		if self.operation_type == "Transfer":
			self._validate_transfer(settings, for_update=submitting)
			self.source_balance_type = BOTH_BALANCES
		else:
			self.destination_contract = None
			self.destination_subscriber = None
			if self.operation_type == "Conversion":
				self.source_balance_type = MONTHLY_ADVANCE
			elif not self.source_balance_type:
				self.source_balance_type = BOTH_BALANCES
		if self.source_balance_type not in (*BALANCE_TYPES, BOTH_BALANCES):
			frappe.throw(_("Select a valid source balance."))
		if self.operation_type == "Refund" and self.refund_mode not in (
			"Cash",
			"Bank Transfer",
			"Bank Deposit",
			"Card",
			"Check",
		):
			frappe.throw(_("Select how the refund was paid."))

		quantum, _precision = get_currency_quantum()
		balances = get_contract_balance_breakdown(self.service_contract, lock=submitting)
		available = sum(balances[k] for k in BALANCE_TYPES) if self.source_balance_type == BOTH_BALANCES else balances[self.source_balance_type]
		amount = to_decimal(self.amount, quantum)
		if amount < quantum:
			frappe.throw(_("Advance Operation amount must be greater than zero."))
		if amount > available:
			frappe.throw(_("Requested amount ({0}) exceeds the eligible balance ({1}).").format(amount, available))
		if self.operation_type == "Refund" and self.refund_mode == "Cash":
			cash_refundable = get_contract_cash_refundable_breakdown(self.service_contract, lock=submitting)
			cash_eligible = (
				sum(cash_refundable[k] for k in BALANCE_TYPES)
				if self.source_balance_type == BOTH_BALANCES
				else cash_refundable[self.source_balance_type]
			)
			if amount > cash_eligible:
				frappe.throw(
					_(
						"Requested cash refund ({0}) exceeds the cash-refundable balance ({1}). Balances originating from Card payments cannot be refunded in cash."
					).format(amount, cash_eligible)
				)
		if self.operation_type == "Transfer" and not cint(settings.allow_partial_balance_transfer):
			if balances[None] >= quantum:
				frappe.throw(_("Reconcile the unclassified historical balance before transferring the total balance."))
			if amount != available:
				frappe.throw(_("Partial transfers are disabled. Transfer the full available balance of {0}.").format(available))

		if submitting:
			self._check_draft_balances(balances, quantum)
		self._validate_treasury_refund_source(amount, submitting=submitting)
		self.amount = float(amount)
		self.available_balance_snapshot = float(available)
		self.monthly_advance_snapshot = float(balances[MONTHLY_ADVANCE])
		self.available_credit_snapshot = float(balances[AVAILABLE_CREDIT])
		self.unclassified_balance_snapshot = float(balances[None])
		self.remaining_advance_balance = float(available - amount)
		self.cash_outflow = self.amount if self.operation_type == "Refund" else 0
		if not submitting:
			self.status = "Draft"

	def _validate_treasury_refund_source(self, amount: Decimal, *, submitting: bool) -> None:
		if self.operation_type != "Refund" or not is_treasury_enabled(for_financial_operation=True):
			self.funding_source_type = None
			self.funding_source_name = None
			self.treasury_account = None
			self.bank_account = None
			self.collection_point = None
			self.cash_session = None
			return

		src_type = (self.funding_source_type or "").strip()
		src_name = (self.funding_source_name or "").strip()
		if not src_type and self.refund_mode == "Cash":
			status_info = get_operator_cash_session_status()
			if status_info.get("state") == "open_valid" and status_info.get("session"):
				src_type = "Collection Point"
				src_name = status_info["session"]["collection_point"]
				self.funding_source_type = src_type
				self.funding_source_name = src_name

		if src_type not in ("Collection Point", "Treasury Account", "Bank Account") or not src_name:
			frappe.throw(
				_("Specify Funding Source Type and Funding Source to process an Advance Refund while Treasury is enabled.")
			)

		if src_type == "Collection Point":
			if self.refund_mode != "Cash":
				frappe.throw(_("Non-cash refunds cannot be disbursed from a Collection Point."))
			frappe.has_permission("Collection Point", "read", doc=src_name, throw=True)
			self.collection_point = src_name
			self.treasury_account = None
			self.bank_account = None
			if submitting:
				session_doc = get_and_lock_active_cash_session(collection_point=src_name, require_current_day=True)
				self.cash_session = session_doc.name
				cp_balances = get_container_balances("Collection Point", src_name)
				if cp_balances["available_balance"] < amount:
					frappe.throw(
						_("Insufficient available cash in Collection Point {0} ({1} < {2}) for refund.").format(
							src_name, cp_balances["available_balance"], amount
						)
					)
		elif src_type == "Bank Account":
			if self.refund_mode == "Cash":
				frappe.throw(_("Cash refunds cannot be disbursed from a Bank Account."))
			get_authorized_bank_account(src_name, ptype="read", require_enabled=True, for_update=submitting)
			self.treasury_reference = clean_bank_statement_reference(self.treasury_reference)
			self.bank_account = src_name
			self.treasury_account = None
			self.collection_point = None
			self.cash_session = None
			if submitting:
				active_cycle = assert_treasury_enabled(lock_mode="SHARE")
				tob = get_confirmed_bank_opening_balance(src_name, active_cycle["name"], lock_mode="SHARE")
				if not tob:
					frappe.throw(
						_("Bank Account {0} requires a confirmed Treasury Opening Balance before disbursing refunds.").format(
							src_name
						)
					)
				if getdate(self.posting_date) < getdate(tob["cutoff_date"]):
					frappe.throw(
						_("Posting Date ({0}) precedes the confirmed opening cutoff date ({1}) for Bank Account {2}.").format(
							getdate(self.posting_date), getdate(tob["cutoff_date"]), src_name
						)
					)
				ba_balances = get_container_balances("Bank Account", src_name)
				if ba_balances["available_balance"] < amount:
					frappe.throw(
						_("Insufficient available balance in Bank Account {0} ({1} < {2}) for refund.").format(
							src_name, ba_balances["available_balance"], amount
						)
					)
		else:
			acc = get_authorized_treasury_account(src_name, ptype="read", require_enabled=True, for_update=submitting)
			if self.refund_mode != "Cash":
				frappe.throw(
					_("Treasury Account {0} supports only Cash refunds. Select Bank Account for {1} refunds.").format(
						src_name, _(self.refund_mode)
					)
				)
			self.treasury_account = src_name
			self.bank_account = None
			self.collection_point = None
			self.cash_session = None
			if submitting:
				ta_balances = get_container_balances("Treasury Account", src_name)
				if ta_balances["available_balance"] < amount:
					frappe.throw(
						_("Insufficient available balance in Treasury Account {0} ({1} < {2}) for refund.").format(
							src_name, ta_balances["available_balance"], amount
						)
					)

		if submitting:
			day = getdate(self.posting_date)
			if day > local_today():
				frappe.throw(_("Posting Date cannot be in the future."))
			validate_movement_time(
				assert_treasury_enabled(), src_type, src_name, day, session=self.cash_session,
			)

	def _check_draft_balances(self, balances: dict, quantum: Decimal) -> None:
		previous = self.get_doc_before_save()
		if not previous:
			return
		for balance_type, field in (
			(MONTHLY_ADVANCE, "monthly_advance_snapshot"),
			(AVAILABLE_CREDIT, "available_credit_snapshot"),
			(None, "unclassified_balance_snapshot"),
		):
			if balances[balance_type] != to_decimal(previous.get(field), quantum):
				frappe.throw(_("Available balances changed. Save and review the draft before submitting it again."))

	def _validate_contract(self, contract: str, label: str, *, for_update: bool):
		if not contract:
			frappe.throw(_("{0} is required.").format(label))
		row = frappe.db.get_value(
			"Service Contract", contract, ["docstatus", "status", "subscriber"],
			as_dict=True, for_update=for_update,
		)
		if not row or cint(row.docstatus) != 1 or row.status not in ("Active", "Suspended"):
			frappe.throw(_("{0} {1} must be a valid, open Service Contract.").format(label, contract))
		frappe.has_permission("Service Contract", "read", doc=contract, throw=True)
		return row

	def _validate_transfer(self, settings, *, for_update: bool) -> None:
		if not cint(settings.allow_balance_transfer):
			frappe.throw(_("Balance transfers are disabled in Collections Settings."))
		if self.destination_contract == self.service_contract:
			frappe.throw(_("Destination Contract must differ from source Service Contract."))
		destination = self._validate_contract(
			self.destination_contract, _("Destination Contract"), for_update=for_update
		)
		self.destination_subscriber = destination.subscriber
		own = self.destination_subscriber == self.subscriber
		if not cint(settings.allow_own_contract_transfer if own else settings.allow_third_party_transfer):
			frappe.throw(_("Balance transfers to the selected destination are not authorized."))

	def _post_refund(self, **movement):
		from qota.common.transactions import authorized_execution_plan

		action = "cancel" if movement.get("is_reversal") else "submit"
		previous = self.get_doc_before_save()
		if not previous or self._action != action or cint(previous.docstatus) != int(action == "cancel"):
			raise frappe.PermissionError
		with authorized_execution_plan(
			self, issuer=AdvanceOperation._execution_issuer, operation="advance_refund", action=action,
			payload=(movement["idempotency_key"], movement["amount"]),
		):
			return record_treasury_movement(receipt=self, **movement)

	def on_submit(self) -> None:
		operation = self.operation_type
		moves = consume_advance_fifo(
			self.service_contract,
			self.amount,
			movement_type=OUT_MOVEMENTS[operation],
			reference_doctype="Advance Operation",
			reference_name=self.name,
			balance_type=None if self.source_balance_type == BOTH_BALANCES else self.source_balance_type,
			counterparty_contract=self.destination_contract,
			reason=self.reason,
			exclude_cash_refund_prohibited=(operation == "Refund" and self.refund_mode == "Cash"),
		)
		if operation in ("Conversion", "Transfer"):
			for move in moves:
				record_available_credit(
					self.destination_contract if operation == "Transfer" else self.service_contract,
					move["amount"],
					movement_type="Transfer In" if operation == "Transfer" else "Conversion In",
					reference_doctype="Advance Operation",
					reference_name=self.name,
					source_credit_entry=move["source_credit_entry"],
					origin_payment_receipt=move["origin_payment_receipt"],
					origin_item=move["debit_entry"],
					counterparty_contract=self.service_contract if operation == "Transfer" else None,
					reason=self.reason,
					cash_refund_prohibited=cint(move.get("cash_refund_prohibited")),
				)
		if operation == "Refund" and is_treasury_enabled(for_financial_operation=True):
			quantum, _prec = get_currency_quantum()
			amt_dec = to_decimal(self.amount, quantum)
			tle = self._post_refund(
				container_type=self.funding_source_type,
				container_name=self.funding_source_name,
				movement_category="Refund",
				movement_type="Subscriber Advance Refund",
				posting_date=self.posting_date,
				amount=amt_dec,
				physical_delta=-amt_dec,
				reference_doctype="Advance Operation",
				reference_name=self.name,
				idempotency_key=f"ADV-REFUND:{self.name}",
				cash_session=self.cash_session if self.funding_source_type == "Collection Point" else None,
				remarks=self.reason,
			)
			self.db_set("treasury_ledger_entry", tle.name)

		self.db_set("status", "Executed")
		queue_domain_event(
			EVENTS[operation],
			{
				"service_contract": self.service_contract,
				"destination_contract": self.destination_contract,
				"advance_operation": self.name,
				"amount": float(self.amount),
				"cash_outflow": float(self.cash_outflow),
				"refund_mode": self.refund_mode if operation == "Refund" else None,
			},
			source_doctype="Advance Operation",
			source_name=self.name,
		)

	def before_cancel(self) -> None:
		original = self.get_doc_before_save()
		for field in self.meta.fields:
			if field.fieldname in self.meta.get_valid_columns():
				self.set(field.fieldname, original.get(field.fieldname))
		contracts = {self.service_contract}
		if self.operation_type == "Transfer" and self.destination_contract:
			contracts.add(self.destination_contract)
		statuses = {
			contract: frappe.db.get_value("Service Contract", contract, "status", for_update=True)
			for contract in sorted(contracts)
		}
		sc_status = statuses[self.service_contract]
		if sc_status in ("Closed", "Cancelled"):
			frappe.throw(_("Cannot cancel Advance Operation on a Closed or Cancelled Service Contract."))
		if self.operation_type == "Transfer" and self.destination_contract:
			dest_status = statuses[self.destination_contract]
			if dest_status in ("Closed", "Cancelled"):
				frappe.throw(_("Cannot cancel Transfer because Destination Contract is Closed or Cancelled."))

		if self.operation_type == "Refund" and self.treasury_ledger_entry:
			if not is_treasury_enabled(for_financial_operation=True):
				frappe.throw(_("Cannot cancel a Treasury-disbursed Advance Refund while Treasury is disabled."))
			if self.funding_source_type == "Treasury Account":
				get_authorized_treasury_account(
					self.funding_source_name, ptype="read", require_enabled=True, for_update=True
				)
			elif self.funding_source_type == "Bank Account":
				get_authorized_bank_account(
					self.funding_source_name, ptype="read", require_enabled=True, for_update=True
				)
			elif self.funding_source_type == "Collection Point":
				frappe.has_permission("Collection Point", "read", doc=self.funding_source_name, throw=True)
				session_doc = get_and_lock_active_cash_session(
					collection_point=self.funding_source_name,
					require_current_day=True,
				)
				self.flags._reversal_cash_session = session_doc.name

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
				assert_reconnection_not_completed_for_obligation(row.debt_ledger_entry, self.name)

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
		if self.operation_type == "Refund" and self.treasury_ledger_entry and is_treasury_enabled(for_financial_operation=True):
			amt_dec = to_decimal(self.amount, quantum)
			rev_tle = self._post_refund(
				container_type=self.funding_source_type,
				container_name=self.funding_source_name,
				movement_category="Refund",
				movement_type="Subscriber Advance Refund Reversal",
				amount=amt_dec,
				physical_delta=amt_dec,
				reference_doctype="Advance Operation",
				reference_name=self.name,
				idempotency_key=f"ADV-REFUND-REV:{self.name}",
				cash_session=(
					self.flags.get("_reversal_cash_session")
					if self.funding_source_type == "Collection Point"
					else None
				),
				is_reversal=1,
				reverses_entry=self.treasury_ledger_entry,
				remarks=_("Cancellation of Advance Operation {0}").format(self.name),
			)
			self.db_set("reversal_ledger_entry", rev_tle.name)
		self.db_set("status", "Cancelled")

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def on_trash(self):
		block_finalized_document_trash(self)

	def before_update_after_submit(self):
		validate_child_row_provenance(self, 'allocations', 'Advance Operation Allocation', frozen=self.docstatus in (1, 2))


@frappe.whitelist(methods=["GET"])
def get_advance_operation_context(service_contract: str | None = None) -> dict:
	if not (frappe.has_permission("Advance Operation", "create") or frappe.has_permission("Advance Operation", "write")):
		frappe.throw(_("Not permitted to manage Advance Operations."), frappe.PermissionError)
	settings = get_collections_settings()
	session_status = get_operator_cash_session_status()
	totals = {
		"allow_balance_transfer": cint(settings.allow_balance_transfer),
		"allow_own_contract_transfer": cint(settings.allow_own_contract_transfer),
		"allow_third_party_transfer": cint(settings.allow_third_party_transfer),
		"allow_partial_balance_transfer": cint(settings.allow_partial_balance_transfer),
		"treasury_enabled": bool(session_status.get("treasury_enabled")),
		"active_collection_point": (
			session_status["session"]["collection_point"]
			if session_status.get("state") == "open_valid" and session_status.get("session")
			else None
		),
	}
	if service_contract:
		frappe.has_permission("Service Contract", "read", doc=service_contract, throw=True)
		balances = get_contract_balance_breakdown(service_contract)
		totals.update({
			"subscriber": frappe.db.get_value("Service Contract", service_contract, "subscriber"),
			"monthly_advance_snapshot": float(balances[MONTHLY_ADVANCE]),
			"available_credit_snapshot": float(balances[AVAILABLE_CREDIT]),
			"unclassified_balance_snapshot": float(balances[None]),
		})
	return totals


def on_bank_account_trash(doc, method=None) -> None:
	"""Veto deleting a Bank Account referenced by any Advance Operation."""
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabAdvance Operation`
		WHERE funding_source_type = 'Bank Account' AND funding_source_name = %s
		LIMIT 1 LOCK IN SHARE MODE
		""",
		(doc.name,),
	)
	if rows:
		frappe.throw(
			_("Cannot delete Bank Account {0} because it is referenced by Advance Operation {1}.").format(
				doc.name, rows[0][0]
			)
		)


def on_treasury_transition_validation(doc, method=None, *, active_cycle_name=None, seal):
	count = frappe.db.sql(
		"""SELECT COUNT(*) FROM `tabAdvance Operation`
		WHERE docstatus = 0 AND operation_type = 'Refund'
		LOCK IN SHARE MODE""",
	)[0][0]
	reason = _("Pending subscriber refunds ({0})").format(count)
	seal.record("Advance Operation", ok=not count, reason=reason)

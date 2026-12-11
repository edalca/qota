# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from decimal import Decimal
from hashlib import sha256

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, getdate

from qota.common.dates import local_now, local_today
from qota.common.files import validate_private_supporting_attachment
from qota.common.money import to_decimal
from qota.treasury.doctype.cash_session.cash_session import get_and_lock_active_cash_session
from qota.treasury.doctype.fund_advance.fund_advance import (
	create_complementary_advance,
	exact_positive_amount,
	get_complementary_advance_name,
	get_fund_advance,
	lock_fund_beneficiary,
	lock_fund_origin_headers,
)
from qota.treasury.doctype.treasury_account.treasury_account import get_authorized_treasury_account
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import lock_enablement_transition
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import (
	ALLOWED_CONTAINER_TYPES,
	_P08_POSTING_AUTH,
	record_treasury_movement,
)
from qota.treasury.doctype.treasury_period_lock.treasury_period_lock import assert_period_open
from qota.treasury.doctype.treasury_settings.treasury_settings import assert_treasury_enabled
from qota.treasury.naming import next_treasury_document_name

_RETURN_CONFIRMED = object()


class FundSettlement(Document):
	def autoname(self):
		self.name = next_treasury_document_name(self)

	def check_if_latest(self):
		# Acquire parent financial locks before the native save reads this
		# settlement and its children FOR UPDATE.
		self._lock_scope(operating=cint(self.docstatus) in (1, 2))
		return super().check_if_latest()

	def _lock_scope(self, *, operating):
		lock_enablement_transition(shared=True)
		advance = get_fund_advance(self.fund_advance)
		self._lock_cash_origins(advance, operating=operating)
		lock_fund_beneficiary(advance.treasury_beneficiary)
		return get_fund_advance(self.fund_advance, for_update=True)

	def _lock_cash_origins(self, advance, *, operating):
		# Settlement and reversal change outstanding capacity at the original
		# disbursement origins, even when cash is received somewhere else.
		origins = {(advance.origin_type, advance.origin_name)}
		complement = frappe.db.get_value(self.doctype, self.name, "complementary_advance")
		if complement:
			disbursement = frappe.db.get_value(
				"Fund Advance", {"name": complement, "docstatus": 1}, ["origin_type", "origin_name"],
			)
			if disbursement:
				origins.add(disbursement)
		self.flags.locked_advance_origins = origins.copy()
		confirmation = self.flags.return_confirmation
		has_destination = self.return_destination_type and self.return_destination_name
		receiving = operating and has_destination and (
			cint(self.docstatus) == 2 or confirmation and confirmation[0] is _RETURN_CONFIRMED
		)
		if has_destination:
			origins.add((self.return_destination_type, self.return_destination_name))
		if receiving and self.return_destination_type == "Collection Point":
			self.flags.return_cash_session = get_and_lock_active_cash_session(
				self.return_destination_name,
				additional_points={name for kind, name in origins if kind == "Collection Point"},
				treasury_accounts={name for kind, name in origins if kind == "Treasury Account"},
				current=True,
			)
		else:
			lock_fund_origin_headers(origins, lock_operator=self.return_destination_type == "Collection Point")
			if receiving:
				if self.return_destination_type != "Treasury Account":
					frappe.throw(_("Select an authorized return destination."))
				get_authorized_treasury_account(
					self.return_destination_name, for_update=True,
					expected_account_types=("Main Cash",) if cint(self.docstatus) == 1 else None,
				)

	def validate(self):
		previous = self.get_doc_before_save()
		if previous and previous.fund_advance != self.fund_advance:
			frappe.throw(_("The Fund Advance of a saved settlement is immutable."))
		advance = self._lock_scope(operating=cint(self.docstatus) == 1)
		cycle = assert_treasury_enabled()
		if advance.enablement_cycle != cycle.name:
			frappe.throw(_("The Fund Advance belongs to a closed Treasury enablement cycle."))
		self.enablement_cycle = cycle.name
		self.currency = cycle.currency
		self.currency_precision = cint(cycle.currency_precision)
		self.treasury_beneficiary = advance.treasury_beneficiary
		self.posting_date = getdate(self.posting_date or local_today())
		if not getdate(advance.posting_date) <= self.posting_date <= getdate(local_today()):
			frappe.throw(_("Settlement Posting Date must be between the Fund Advance date and today."))
		self._calculate_amounts(advance)

		self.status = "Draft"
		self.advance_applied = self.settled_by = None
		self.return_session = self.return_received_by = self.return_received_at = None
		self.return_claim_key = self.return_ledger_entry = self.return_reversal_entry = None
		self.cancellation_reason = None
		if self.return_amount:
			self._validate_return_destination()
		else:
			self.return_destination_type = self.return_destination_name = None
			self.return_reference = self.return_attachment = None

	def _calculate_amounts(self, advance):
		quantum = Decimal(1).scaleb(-self.currency_precision)
		pending = to_decimal(advance.pending_amount, quantum)
		if cint(advance.docstatus) != 1 or not advance.treasury_ledger_entry or advance.complement_for or pending <= 0:
			frappe.throw(_("Choose a disbursed Fund Advance with a pending balance."))
		if self.settlement_type == "Total":
			self.settlement_amount = pending
		elif self.settlement_type == "Partial":
			self.settlement_amount = exact_positive_amount(self.settlement_amount, quantum)
			if self.settlement_amount >= pending:
				frappe.throw(_("A partial settlement must be less than the pending Fund Advance balance."))
		else:
			frappe.throw(_("Settlement Type must be Total or Partial."))

		complement_name = get_complementary_advance_name(self.name) if not self.is_new() else None
		self.expense_total = self._expense_total(quantum, complement_name)
		self.complement_required = max(Decimal(0), self.expense_total - self.settlement_amount)
		self.return_amount = max(Decimal(0), self.settlement_amount - self.expense_total)
		if complement_name:
			complement = get_fund_advance(complement_name, for_update=True)
			if self.complement_required != to_decimal(complement.amount, quantum):
				frappe.throw(_("The settlement must match the amount of its complementary advance."))
		self.complementary_advance = complement_name

	def _expense_total(self, quantum, complement_name):
		rows = self.get("expenses", [])
		names = [row.expense_receipt for row in rows]
		if not all(names) or len(set(names)) != len(names):
			frappe.throw(_("Each Expense Receipt may appear once in the settlement."))
		total = Decimal(0)
		advances = (self.fund_advance, complement_name) if complement_name else (self.fund_advance,)
		for row in sorted(rows, key=lambda row: row.expense_receipt):
			receipt = frappe.get_doc("Expense Receipt", row.expense_receipt, for_update=True)
			receipt.check_permission("read")
			if (
				cint(receipt.docstatus) != 1 or receipt.funding_source_type != "Fund Advance"
				or receipt.fund_advance not in advances or receipt.fund_settlement
				or receipt.treasury_beneficiary != self.treasury_beneficiary
				or receipt.enablement_cycle != self.enablement_cycle or receipt.currency != self.currency
				or getdate(receipt.posting_date) > getdate(self.posting_date)
			):
				frappe.throw(_("Expense Receipt {0} is not available for this Fund Settlement.").format(receipt.name))
			amount = exact_positive_amount(receipt.amount, quantum)
			row.currency = self.currency
			row.amount = amount
			total += amount
		return total

	def _validate_return_destination(self):
		if self.return_destination_type or self.return_destination_name:
			if self.return_destination_type not in ALLOWED_CONTAINER_TYPES or not self.return_destination_name:
				frappe.throw(_("Select an authorized return destination."))
			if self.return_destination_type == "Treasury Account":
				get_authorized_treasury_account(
					self.return_destination_name, expected_account_types=("Main Cash",),
				)
			else:
				frappe.has_permission(
					"Collection Point", "read", doc=self.return_destination_name, throw=True,
				)
		self.return_reference = (self.return_reference or "").strip() or None
		self.return_attachment = validate_private_supporting_attachment(self.return_attachment)

	def before_submit(self):
		self.check_permission("submit")
		assert_period_open(self.posting_date)
		previous = self.get_doc_before_save()
		quantum = Decimal(1).scaleb(-self.currency_precision)
		if not previous or to_decimal(previous.settlement_amount, quantum) != self.settlement_amount:
			frappe.throw(_("The pending balance has changed. Review and save the Fund Settlement before submitting."))

		if self.complement_required:
			if not self.complementary_advance:
				frappe.throw(_("Create and disburse the complementary Fund Advance before submitting."))
			complement = get_fund_advance(self.complementary_advance, for_update=True)
			if (
				cint(complement.docstatus) != 1 or not complement.treasury_ledger_entry
				or complement.treasury_beneficiary != self.treasury_beneficiary
				or complement.enablement_cycle != self.enablement_cycle
				or to_decimal(complement.pending_amount, quantum) != self.complement_required
				or getdate(complement.posting_date) > self.posting_date
			):
				frappe.throw(_("The complementary Fund Advance must be fully disbursed before submitting the settlement."))
			if (complement.origin_type, complement.origin_name) not in self.flags.locked_advance_origins:
				frappe.throw(_("The complementary disbursement has changed. Reload the Fund Settlement."))
			self.complementary_advance = complement.name
		if self.return_amount:
			self._confirm_return(previous, quantum)

		self.advance_applied = self.settlement_amount
		self.settled_by = frappe.session.user
		self.status = "Submitted"

	def _confirm_return(self, previous, quantum):
		confirmation = self.flags.return_confirmation
		if not confirmation or confirmation[0] is not _RETURN_CONFIRMED:
			frappe.throw(_("Use Receive Return and Submit to confirm the funds were received."))
		if (
			exact_positive_amount(confirmation[1], quantum) != self.return_amount
			or to_decimal(previous.return_amount, quantum) != self.return_amount
		):
			frappe.throw(_("The amount received must match the exact return required."))
		if not self.return_destination_name or not self.return_reference:
			frappe.throw(_("Return Destination and Return Reference are required."))
		now = local_now()
		if self.posting_date != getdate(now):
			frappe.throw(_("The settlement posting date must match the date the return is received."))
		self.return_received_at = now
		self.return_received_by = frappe.session.user
		session = self.flags.return_cash_session
		self.return_session = session.name if session else None
		parts = (self.enablement_cycle, self.return_destination_type, self.return_destination_name, self.return_reference.casefold())
		self.return_claim_key = sha256(frappe.as_json(parts).encode()).hexdigest()
		if frappe.db.exists(self.doctype, {"return_claim_key": self.return_claim_key}):
			frappe.throw(_("This return reference is already recorded for the destination."))

	def on_submit(self):
		if self.return_amount:
			# The ledger references the now-submitted settlement. Its pointer is
			# persisted in the same transaction together with the settled balances.
			self.db_set("return_ledger_entry", self._record_return().name)
		self._apply_settlement()

	def before_cancel(self):
		self.check_permission("cancel")
		previous = self.get_doc_before_save()
		reason = (self.cancellation_reason or "").strip()
		if not reason:
			frappe.throw(_("Cancellation Reason is required."))
		if any(self.get(field) != previous.get(field) for field in ("fund_advance", "return_destination_type", "return_destination_name")):
			frappe.throw(_("The advance and return destination of a submitted Fund Settlement are immutable."))
		cycle = assert_treasury_enabled()
		if previous.enablement_cycle != cycle.name:
			frappe.throw(_("The Fund Settlement belongs to a closed Treasury enablement cycle."))
		assert_period_open(previous.posting_date)
		assert_period_open(local_today())
		for field in self.meta.fields:
			self.set(field.fieldname, previous.get(field.fieldname))
		self.docstatus = 2
		self.status = "Cancelled"
		self.cancellation_reason = reason
		# The append-only ledger and a linked complement retain their audit links.
		# Both Fund Advances are reopened atomically below.
		self.ignore_linked_doctypes = ("Treasury Ledger Entry", "Fund Advance")

	def on_cancel(self):
		if self.return_ledger_entry:
			self.db_set("return_reversal_entry", self._record_return(reversing=True).name)
		self._apply_settlement(reversing=True)

	def before_update_after_submit(self):
		frappe.throw(_("Submitted Fund Settlements are immutable."))

	def _record_return(self, *, reversing=False):
		amount = to_decimal(self.return_amount, Decimal(1).scaleb(-self.currency_precision))
		session = self.flags.return_cash_session
		return record_treasury_movement(
			enablement_cycle=self.enablement_cycle,
			container_type=self.return_destination_type, container_name=self.return_destination_name,
			movement_type="Fund Settlement Return Reversal" if reversing else "Fund Settlement Return",
			amount=amount, physical_delta=-amount if reversing else amount,
			posting_date=local_today() if reversing else self.posting_date,
			reference_doctype=self.doctype, reference_name=self.name,
			idempotency_key=f"FSET-{'CANCEL' if reversing else 'SUBMIT'}:{self.name}",
			cash_session=session.name if session else None,
			counterparty_type="Treasury Beneficiary", counterparty_name=self.treasury_beneficiary,
			is_reversal=int(reversing), reverses_entry=self.return_ledger_entry if reversing else None,
			remarks=self.cancellation_reason if reversing else self.return_reference, posting_authority=_P08_POSTING_AUTH,
		)

	def _apply_settlement(self, *, reversing=False):
		quantum = Decimal(1).scaleb(-self.currency_precision)
		allocations = {self.fund_advance: to_decimal(self.advance_applied, quantum)}
		if self.complementary_advance:
			allocations[self.complementary_advance] = to_decimal(self.complement_required, quantum)
		for name, amount in sorted(allocations.items()):
			advance = frappe.get_doc("Fund Advance", name, for_update=True)
			advance.apply_settlement_delta(self, amount, reversing=reversing)
		for row in sorted(self.expenses, key=lambda row: row.expense_receipt):
			receipt = frappe.get_doc("Expense Receipt", row.expense_receipt, for_update=True)
			receipt.apply_fund_settlement(self, reversing=reversing)


@frappe.whitelist(methods=["POST"])
def request_complementary_advance(settlement_name):
	settlement = frappe.get_doc("Fund Settlement", settlement_name)
	settlement.check_permission("write")
	settlement._lock_scope(operating=False)
	settlement = frappe.get_doc("Fund Settlement", settlement_name, for_update=True)
	settlement.check_permission("write")
	existing = get_complementary_advance_name(settlement.name)
	if existing:
		frappe.has_permission("Fund Advance", "read", doc=existing, throw=True)
		return existing
	if cint(settlement.docstatus) != 0:
		frappe.throw(_("Only draft Fund Settlements can request a complementary advance."))
	settlement.save()
	if not settlement.complement_required:
		frappe.throw(_("This settlement does not require a complementary advance."))
	return create_complementary_advance(settlement).name


@frappe.whitelist(methods=["POST"])
def receive_return_and_submit(settlement_name, received_amount):
	settlement = frappe.get_doc("Fund Settlement", settlement_name)
	settlement.check_permission("submit")
	if cint(settlement.docstatus) == 0 and settlement.return_amount:
		form_version = settlement.modified
		settlement.flags.return_confirmation = (_RETURN_CONFIRMED, received_amount)
		settlement._lock_scope(operating=True)
		settlement = frappe.get_doc("Fund Settlement", settlement_name, for_update=True)
		settlement.check_permission("submit")
		if cint(settlement.docstatus) == 0 and settlement.modified != form_version:
			frappe.throw(_("The Fund Settlement has changed. Review the return before confirming receipt."))
	if cint(settlement.docstatus) == 1 and settlement.return_ledger_entry:
		frappe.has_permission(settlement.return_destination_type, "read", doc=settlement.return_destination_name, throw=True)
		if exact_positive_amount(received_amount, Decimal(1).scaleb(-settlement.currency_precision)) != to_decimal(
			settlement.return_amount, Decimal(1).scaleb(-settlement.currency_precision)
		):
			frappe.throw(_("The amount received must match the exact return required."))
		return settlement.name
	if cint(settlement.docstatus) != 0 or not settlement.return_amount:
		frappe.throw(_("Only a draft Fund Settlement requiring a return can receive funds."))
	settlement.flags.return_confirmation = (_RETURN_CONFIRMED, received_amount)
	settlement.submit()
	return settlement.name


@frappe.whitelist(methods=["POST"])
def cancel_fund_settlement(settlement_name, reason):
	settlement = frappe.get_doc("Fund Settlement", settlement_name)
	settlement.check_permission("cancel")
	settlement.cancellation_reason = reason
	settlement.cancel()
	return settlement.name

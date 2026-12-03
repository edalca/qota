# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Institutional expense receipt compatible with native Frappe Workflow (Draft -> Submitted)."""

from __future__ import annotations

from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, getdate

from qota.common.dates import local_today
from qota.common.files import validate_private_supporting_attachment
from qota.common.money import to_decimal
from qota.treasury.doctype.treasury_account.treasury_account import get_authorized_treasury_account
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import (
	get_container_balances,
	record_treasury_movement,
)
from qota.treasury.doctype.treasury_settings.treasury_settings import assert_treasury_enabled
from qota.treasury.naming import next_treasury_document_name

ALLOWED_PAYMENT_METHODS: tuple[str, ...] = (
	"Cash",
	"Bank Transfer",
	"Bank Deposit",
	"Card",
	"Check",
)


class ExpenseReceipt(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		amended_from: DF.Link | None
		amount: DF.Currency
		cancellation_reason: DF.SmallText | None
		currency: DF.Link | None
		currency_precision: DF.Int
		description: DF.SmallText
		enablement_cycle: DF.Link | None
		expense_category: DF.Link
		funding_source_type: DF.Literal["Treasury Account", "Fund Advance"]
		has_invoice: DF.Check
		invoice_date: DF.Date | None
		invoice_number: DF.Data | None
		is_historical_migrated: DF.Check
		legacy_expense_voucher: DF.Link | None
		legacy_payee: DF.Data | None
		legacy_payment_method: DF.Data | None
		payment_method: DF.Literal["Cash", "Bank Transfer", "Bank Deposit", "Card", "Check"]
		posting_date: DF.Date
		reference_no: DF.Data | None
		reversal_ledger_entry: DF.Link | None
		status: DF.Literal["Draft", "Submitted", "Cancelled"]
		supporting_attachment: DF.Attach | None
		treasury_account: DF.Link | None
		treasury_beneficiary: DF.Link
		treasury_ledger_entry: DF.Link | None
	# end: auto-generated types

	def autoname(self) -> None:
		self.name = next_treasury_document_name(self)

	def validate(self) -> None:
		if not frappe.flags.get("in_patch") and (
			cint(self.is_historical_migrated) or self.legacy_expense_voucher
		):
			frappe.throw(_("Historical migration fields cannot be set manually on Expense Receipt."))

		submitting = cint(self.docstatus) == 1
		self.treasury_ledger_entry = None
		self.reversal_ledger_entry = None
		self.cancellation_reason = None
		self.status = "Draft"

		self.posting_date = getdate(self.posting_date or local_today())
		if self.posting_date > getdate(local_today()):
			frappe.throw(_("Posting Date cannot be in the future."))

		if not self.expense_category:
			frappe.throw(_("Expense Category is required."))
		cat_active = frappe.db.get_value("Expense Category", self.expense_category, "is_active")
		if cat_active is None:
			frappe.throw(_("Expense Category {0} does not exist.").format(self.expense_category))
		if not cint(cat_active):
			frappe.throw(_("Expense Category {0} is inactive.").format(self.expense_category))

		if not self.treasury_beneficiary:
			frappe.throw(_("Beneficiary is required."))
		ben_enabled = frappe.db.get_value("Treasury Beneficiary", self.treasury_beneficiary, "enabled")
		if ben_enabled is None:
			frappe.throw(_("Treasury Beneficiary {0} does not exist.").format(self.treasury_beneficiary))
		if not cint(ben_enabled):
			frappe.throw(_("Treasury Beneficiary {0} is disabled.").format(self.treasury_beneficiary))

		funding_type = (self.funding_source_type or "Treasury Account").strip()
		if funding_type == "Collection Point":
			frappe.throw(
				_("Direct institutional expenses cannot be paid from a Collection Point. Use an active Treasury Account.")
			)
		if funding_type == "Fund Advance":
			frappe.throw(
				_("Fund Advance expense settlement is not enabled yet. Select Treasury Account for direct expenses.")
			)
		if funding_type != "Treasury Account":
			frappe.throw(_("Invalid Funding Source Type '{0}'.").format(funding_type))
		self.funding_source_type = "Treasury Account"

		if not self.treasury_account:
			frappe.throw(_("Paying Treasury Account is required."))
		if frappe.db.exists("Collection Point", self.treasury_account):
			frappe.throw(
				_("Direct institutional expenses cannot be paid from a Collection Point. Use an active Treasury Account.")
			)

		acc = get_authorized_treasury_account(
			self.treasury_account,
			ptype="read",
			require_enabled=True,
			for_update=submitting,
		)

		active_cycle = assert_treasury_enabled(lock_mode="SHARE")
		self.enablement_cycle = active_cycle["name"]
		self.currency = active_cycle["currency"]
		self.currency_precision = cint(active_cycle["currency_precision"])

		pm = (self.payment_method or "").strip()
		if pm not in ALLOWED_PAYMENT_METHODS:
			frappe.throw(_("Invalid Payment Method '{0}'.").format(pm))
		self.payment_method = pm

		clean_ref = (self.reference_no or "").strip() or None
		if pm == "Cash":
			if acc.get("account_type") != "Main Cash":
				frappe.throw(
					_("Paying Treasury Account {0} must be of type Main Cash for Cash expenses.").format(
						self.treasury_account
					)
				)
			self.reference_no = None
		else:
			if acc.get("account_type") != "Bank":
				frappe.throw(
					_("Paying Treasury Account {0} must be of type Bank for {1} expenses.").format(
						self.treasury_account, _(pm)
					)
				)
			if not clean_ref:
				frappe.throw(_("Reference / Check No. is required for {0}.").format(_(pm)))
			self.reference_no = clean_ref

		if cint(self.has_invoice):
			self.invoice_number = (self.invoice_number or "").strip()
			if not self.invoice_number or not self.invoice_date:
				frappe.throw(_("Invoice Number and Invoice Date are required when Has Supplier Invoice is checked."))
			if getdate(self.invoice_date) > getdate(local_today()):
				frappe.throw(_("Invoice Date cannot be in the future."))
		else:
			self.invoice_number = None
			self.invoice_date = None

		quantum = Decimal(1).scaleb(-self.currency_precision)
		amt_dec = to_decimal(self.amount, quantum)
		if amt_dec < quantum:
			frappe.throw(_("Expense Receipt amount must be greater than zero."))
		self.amount = float(amt_dec)

		self.description = (self.description or "").strip()
		if not self.description:
			frappe.throw(_("Description is required."))

		if self.supporting_attachment:
			self.supporting_attachment = validate_private_supporting_attachment(
				self.supporting_attachment,
				field_label=_("Supporting Attachment"),
			)

		# Financial funds validation and ledger posting occur strictly on submission (docstatus == 1),
		# so saving drafts or traversing intermediate native Frappe Workflow states produces zero financial movements.
		if submitting:
			balances = get_container_balances(
				"Treasury Account", self.treasury_account, self.enablement_cycle, for_update=True
			)
			if balances["available_balance"] < amt_dec:
				frappe.throw(
					_(
						"Insufficient available balance in Treasury Account {0} ({1} < {2}) to confirm this expense."
					).format(self.treasury_account, balances["available_balance"], amt_dec)
				)

	def on_submit(self) -> None:
		quantum = Decimal(1).scaleb(-self.currency_precision)
		amt_dec = to_decimal(self.amount, quantum)
		tle = record_treasury_movement(
			enablement_cycle=self.enablement_cycle,
			container_type="Treasury Account",
			container_name=self.treasury_account,
			movement_category="Expense",
			movement_type="Direct Expense",
			amount=amt_dec,
			physical_delta=-amt_dec,
			posting_date=self.posting_date,
			reference_doctype="Expense Receipt",
			reference_name=self.name,
			idempotency_key=f"ERC-SUBMIT:{self.name}",
			remarks=self.description,
		)
		self.db_set("treasury_ledger_entry", tle.name)
		self.db_set("status", "Submitted")

	def before_cancel(self) -> None:
		if not (self.cancellation_reason or "").strip():
			frappe.throw(_("Cancellation Reason is required to cancel an Expense Receipt."))

		get_authorized_treasury_account(
			self.treasury_account,
			ptype="read",
			require_enabled=True,
			for_update=True,
		)
		assert_treasury_enabled(lock_mode="SHARE")

	def on_cancel(self) -> None:
		quantum = Decimal(1).scaleb(-self.currency_precision)
		amt_dec = to_decimal(self.amount, quantum)
		rev_tle = record_treasury_movement(
			enablement_cycle=self.enablement_cycle,
			container_type="Treasury Account",
			container_name=self.treasury_account,
			movement_category="Expense",
			movement_type="Direct Expense Reversal",
			amount=amt_dec,
			physical_delta=amt_dec,
			reference_doctype="Expense Receipt",
			reference_name=self.name,
			idempotency_key=f"ERC-CANCEL:{self.name}",
			is_reversal=1,
			reverses_entry=self.treasury_ledger_entry,
			remarks=self.cancellation_reason,
		)
		self.db_set("reversal_ledger_entry", rev_tle.name)
		self.db_set("cancellation_reason", (self.cancellation_reason or "").strip())
		self.db_set("status", "Cancelled")


@frappe.whitelist(methods=["POST"])
def cancel_expense_receipt_with_reason(receipt_name: str, cancellation_reason: str) -> dict:
	"""Controlled Desk cancellation helper recording mandatory cancellation_reason."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	clean_reason = (cancellation_reason or "").strip()
	if not clean_reason:
		frappe.throw(_("Cancellation Reason is required."))
	doc = frappe.get_doc("Expense Receipt", receipt_name, for_update=True)
	doc.check_permission("cancel")
	doc.cancellation_reason = clean_reason
	doc.cancel()
	return {"name": doc.name, "status": doc.status}

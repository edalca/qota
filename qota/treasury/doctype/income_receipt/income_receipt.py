# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Non-contractual institutional income receipt recorded directly into an active Treasury Account."""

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


class IncomeReceipt(Document):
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
		income_category: DF.Link
		payment_method: DF.Literal["Cash", "Bank Transfer", "Bank Deposit", "Card", "Check"]
		posting_date: DF.Date
		reference_no: DF.Data | None
		reversal_ledger_entry: DF.Link | None
		status: DF.Literal["Draft", "Submitted", "Cancelled"]
		supporting_attachment: DF.Attach | None
		treasury_account: DF.Link
		treasury_beneficiary: DF.Link | None
		treasury_ledger_entry: DF.Link | None
	# end: auto-generated types

	def autoname(self) -> None:
		self.name = next_treasury_document_name(self)

	def validate(self) -> None:
		submitting = cint(self.docstatus) == 1
		self.treasury_ledger_entry = None
		self.reversal_ledger_entry = None
		self.cancellation_reason = None
		self.status = "Draft"

		self.posting_date = getdate(self.posting_date or local_today())
		if self.posting_date > getdate(local_today()):
			frappe.throw(_("Posting Date cannot be in the future."))

		if not self.income_category:
			frappe.throw(_("Income Category is required."))
		cat_active = frappe.db.get_value("Income Category", self.income_category, "is_active")
		if cat_active is None:
			frappe.throw(_("Income Category {0} does not exist.").format(self.income_category))
		if not cint(cat_active):
			frappe.throw(_("Income Category {0} is inactive.").format(self.income_category))

		if self.treasury_beneficiary:
			ben_enabled = frappe.db.get_value("Treasury Beneficiary", self.treasury_beneficiary, "enabled")
			if ben_enabled is None:
				frappe.throw(_("Treasury Beneficiary {0} does not exist.").format(self.treasury_beneficiary))
			if not cint(ben_enabled):
				frappe.throw(_("Treasury Beneficiary {0} is disabled.").format(self.treasury_beneficiary))

		if not self.treasury_account:
			frappe.throw(_("Destination Account is required."))
		if frappe.db.exists("Collection Point", self.treasury_account):
			frappe.throw(
				_("Direct institutional income must be deposited into a Treasury Account, not a Collection Point.")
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
			self.reference_no = None
		else:
			if not clean_ref:
				frappe.throw(_("Reference / Check No. is required for {0}.").format(_(pm)))
			self.reference_no = clean_ref

		if pm in ("Bank Transfer", "Bank Deposit", "Card") and acc.get("account_type") != "Bank":
			frappe.throw(
				_("Destination Account {0} must be of type Bank for {1}.").format(self.treasury_account, _(pm))
			)

		quantum = Decimal(1).scaleb(-self.currency_precision)
		amt_dec = to_decimal(self.amount, quantum)
		if amt_dec < quantum:
			frappe.throw(_("Income Receipt amount must be greater than zero."))
		self.amount = float(amt_dec)

		self.description = (self.description or "").strip()
		if not self.description:
			frappe.throw(_("Description is required."))

		if self.supporting_attachment:
			self.supporting_attachment = validate_private_supporting_attachment(
				self.supporting_attachment,
				field_label=_("Supporting Attachment"),
			)

	def on_submit(self) -> None:
		quantum = Decimal(1).scaleb(-self.currency_precision)
		amt_dec = to_decimal(self.amount, quantum)
		tle = record_treasury_movement(
			enablement_cycle=self.enablement_cycle,
			container_type="Treasury Account",
			container_name=self.treasury_account,
			movement_category="Income",
			movement_type="Direct Income",
			amount=amt_dec,
			physical_delta=amt_dec,
			posting_date=self.posting_date,
			reference_doctype="Income Receipt",
			reference_name=self.name,
			idempotency_key=f"IRC-SUBMIT:{self.name}",
			remarks=self.description,
		)
		self.db_set("treasury_ledger_entry", tle.name)
		self.db_set("status", "Submitted")

	def before_cancel(self) -> None:
		if not (self.cancellation_reason or "").strip():
			frappe.throw(_("Cancellation Reason is required to cancel an Income Receipt."))

		get_authorized_treasury_account(
			self.treasury_account,
			ptype="read",
			require_enabled=True,
			for_update=True,
		)
		assert_treasury_enabled(lock_mode="SHARE")
		quantum = Decimal(1).scaleb(-self.currency_precision)
		amt_dec = to_decimal(self.amount, quantum)
		balances = get_container_balances(
			"Treasury Account", self.treasury_account, self.enablement_cycle, for_update=True
		)
		if balances["available_balance"] < amt_dec:
			frappe.throw(
				_(
					"Cannot cancel Income Receipt {0}: available balance in {1} ({2}) is less than {3}."
				).format(self.name, self.treasury_account, balances["available_balance"], amt_dec)
			)

	def on_cancel(self) -> None:
		quantum = Decimal(1).scaleb(-self.currency_precision)
		amt_dec = to_decimal(self.amount, quantum)
		rev_tle = record_treasury_movement(
			enablement_cycle=self.enablement_cycle,
			container_type="Treasury Account",
			container_name=self.treasury_account,
			movement_category="Income",
			movement_type="Direct Income Reversal",
			amount=amt_dec,
			physical_delta=-amt_dec,
			reference_doctype="Income Receipt",
			reference_name=self.name,
			idempotency_key=f"IRC-CANCEL:{self.name}",
			is_reversal=1,
			reverses_entry=self.treasury_ledger_entry,
			remarks=self.cancellation_reason,
		)
		self.db_set("reversal_ledger_entry", rev_tle.name)
		self.db_set("cancellation_reason", (self.cancellation_reason or "").strip())
		self.db_set("status", "Cancelled")


@frappe.whitelist(methods=["POST"])
def cancel_income_receipt_with_reason(receipt_name: str, cancellation_reason: str) -> dict:
	"""Controlled Desk cancellation helper recording mandatory cancellation_reason."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	clean_reason = (cancellation_reason or "").strip()
	if not clean_reason:
		frappe.throw(_("Cancellation Reason is required."))
	doc = frappe.get_doc("Income Receipt", receipt_name, for_update=True)
	doc.check_permission("cancel")
	doc.cancellation_reason = clean_reason
	doc.cancel()
	return {"name": doc.name, "status": doc.status}

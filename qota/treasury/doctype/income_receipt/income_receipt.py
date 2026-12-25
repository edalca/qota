# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Non-contractual institutional income receipt recorded into an active Treasury Account or Bank Account."""

from __future__ import annotations

from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, getdate

from qota.collections.doctype.bank_account.bank_account import (
	clean_bank_statement_reference,
	get_authorized_bank_account,
	lock_bank_accounts,
	normalize_bank_statement_reference,
)
from qota.collections.doctype.bank_deposit.bank_deposit import assert_bank_reference_available
from qota.common.transactions import validate_cancellation_content
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import validate_effective_time
from qota.common.dates import local_today
from qota.common.files import validate_private_supporting_attachment
from qota.common.money import to_decimal
from qota.common.naming import next_document_name
from qota.treasury.doctype.treasury_account.treasury_account import (
	get_authorized_treasury_account,
	lock_treasury_accounts,
)
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import (
	lock_active_enablement_cycle,
	lock_enablement_transition,
)
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import (
	validate_movement_time,
	get_container_balances,
	record_income_receipt_movement,
)
from qota.treasury.doctype.treasury_opening_balance.treasury_opening_balance import (
	get_confirmed_bank_opening_balance,
)
from qota.treasury.doctype.treasury_period_lock.treasury_period_lock import (
	assert_period_open,
	lock_period_sentinel_shared,
)
from qota.treasury.doctype.treasury_settings.treasury_settings import assert_treasury_enabled
from qota.common.transactions import block_document_rename, block_finalized_document_trash

ALLOWED_DESTINATION_TYPES: tuple[str, ...] = ("Treasury Account", "Bank Account")
ALLOWED_INCOME_PURPOSES: tuple[str, ...] = ("General Institutional Income", "POS Settlement Credit")
ALLOWED_PAYMENT_METHODS: tuple[str, ...] = (
	"Cash",
	"Bank Transfer",
	"Bank Deposit",
	"Card",
	"Check",
)


def _validate_bank_cutoff_for_receipt(
	bank_account: str,
	enablement_cycle: str,
	posting_date,
	same_day_classification: str | None,
	cutoff_note: str | None,
	*,
	require_opening: bool,
) -> tuple[str, str | None]:
	"""Validate Bank Account opening cutoff rules for Income/Expense Receipt posting dates."""
	tob = get_confirmed_bank_opening_balance(bank_account, enablement_cycle, lock_mode="SHARE")
	if not tob:
		if require_opening:
			frappe.throw(
				_("Bank Account {0} requires a confirmed Treasury Opening Balance before posting.").format(
					bank_account
				)
			)
		return (same_day_classification or "").strip(), (cutoff_note or "").strip() or None
	cutoff_date = getdate(tob["cutoff_date"])
	pdate = getdate(posting_date)
	if pdate < cutoff_date:
		frappe.throw(
			_(
				"Posting Date ({0}) precedes the confirmed opening cutoff date ({1}) for Bank Account {2}."
			).format(pdate, cutoff_date, bank_account)
		)
	if pdate == cutoff_date:
		cls_val = (same_day_classification or "").strip()
		note_val = (cutoff_note or "").strip()
		if cls_val != "After Cutoff" or not note_val:
			frappe.throw(
				_(
					"Transactions dated on the Bank Account opening cutoff date ({0}) require Same-Day Opening Cutoff Classification 'After Cutoff' and a Cutoff Determination Note."
				).format(cutoff_date)
			)
		return cls_val, note_val
	return "", None


def on_bank_account_trash(doc, method=None) -> None:
	"""Veto deleting a Bank Account referenced by any Income Receipt (including cancelled)."""
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabIncome Receipt`
		WHERE bank_account = %s
		LIMIT 1 LOCK IN SHARE MODE
		""",
		(doc.name,),
	)
	if rows:
		frappe.throw(
			_("Cannot delete Bank Account {0} because it is referenced by Income Receipt {1}.").format(
				doc.name, rows[0][0]
			)
		)


class IncomeReceipt(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		active_bank_reference_key: DF.Data | None
		amended_from: DF.Link | None
		amount: DF.Currency
		bank_account: DF.Link | None
		cancellation_reason: DF.SmallText | None
		currency: DF.Link | None
		currency_precision: DF.Int
		cutoff_determination_note: DF.SmallText | None
		description: DF.SmallText
		destination_type: DF.Literal["Treasury Account", "Bank Account"]
		enablement_cycle: DF.Link | None
		income_category: DF.Link
		payment_method: DF.Literal["Cash", "Bank Transfer", "Bank Deposit", "Card", "Check"]
		posting_date: DF.Date
		reference_no: DF.Data | None
		reversal_ledger_entry: DF.Link | None
		same_day_cutoff_classification: DF.Literal["", "After Cutoff"]
		status: DF.Literal["Draft", "Submitted", "Cancelled"]
		supporting_attachment: DF.Attach | None
		treasury_account: DF.Link | None
		treasury_beneficiary: DF.Link | None
		treasury_ledger_entry: DF.Link | None
	# end: auto-generated types

	def before_insert(self):
		from qota.common.transactions import reject_direct_submitted_insert

		reject_direct_submitted_insert(self)
		self._prelock_upstream()

	def autoname(self) -> None:
		self.name = next_document_name(self)

	def _prelock_upstream(self, *, use_db_state: bool = False) -> None:
		"""Acquire canonical L0 -> L0b -> L0c -> L11a/L13 -> L14b locks before locking Income Receipt (`L16c`)."""
		lock_enablement_transition(shared=True)
		lock_period_sentinel_shared()
		active_cycle = lock_active_enablement_cycle("SHARE")
		if use_db_state and self.name:
			stored = frappe.db.get_value(
				self.doctype,
				self.name,
				["docstatus", "destination_type", "bank_account", "treasury_account"],
				as_dict=True,
			)
			# REST loads the old draft before applying the proposed destination.
			# Only submitted receipts own a financial effect in the stored account.
			if stored and not cint(stored.docstatus):
				return
			dest_type = ((stored or {}).get("destination_type") or "Treasury Account").strip()
			bank_acc = (stored or {}).get("bank_account")
			treas_acc = (stored or {}).get("treasury_account")
		else:
			dest_type = (self.destination_type or "Treasury Account").strip()
			bank_acc = self.bank_account
			treas_acc = self.treasury_account
		if dest_type == "Bank Account" and bank_acc:
			lock_bank_accounts([bank_acc])
			if active_cycle:
				get_confirmed_bank_opening_balance(bank_acc, active_cycle["name"], lock_mode="SHARE")
		elif treas_acc:
			lock_treasury_accounts([treas_acc])

	def load_from_db(self):
		if self.flags.for_update:
			self._prelock_upstream(use_db_state=True)
		return super().load_from_db()

	def check_if_latest(self):
		if self.name and not self.is_new() and cint(self.docstatus) != 2:
			self._prelock_upstream(use_db_state=True)
			frappe.db.get_value(self.doctype, self.name, "name", for_update=True)
		# Cancellation must never lock a participant chosen in the cancellation payload.
		self._prelock_upstream(use_db_state=cint(self.docstatus) == 2)
		return super().check_if_latest()

	def validate(self) -> None:
		submitting = cint(self.docstatus) == 1
		self.treasury_ledger_entry = None
		self.reversal_ledger_entry = None
		self.cancellation_reason = None
		self.active_bank_reference_key = None
		self.status = "Draft"

		self.posting_date = getdate(self.posting_date or local_today())
		if self.posting_date > getdate(local_today()):
			frappe.throw(_("Posting Date cannot be in the future."))
		if submitting:
			assert_period_open(self.posting_date)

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

		dest_type = (self.destination_type or "Treasury Account").strip()
		if dest_type not in ALLOWED_DESTINATION_TYPES:
			frappe.throw(_("Invalid Destination Type '{0}'.").format(dest_type))
		self.destination_type = dest_type

		purpose = (self.income_purpose or "General Institutional Income").strip()
		if purpose not in ALLOWED_INCOME_PURPOSES:
			frappe.throw(_("Invalid Income Purpose '{0}'.").format(purpose))
		self.income_purpose = purpose
		if purpose == "POS Settlement Credit" and dest_type != "Bank Account":
			frappe.throw(_("POS Settlement Credit must be posted into a Bank Account."))

		active_cycle = assert_treasury_enabled(lock_mode="SHARE")
		previous = self.get_doc_before_save()
		if previous and previous.enablement_cycle and previous.enablement_cycle != active_cycle.name:
			frappe.throw(_("This receipt belongs to a closed Treasury cycle."))
		validate_effective_time(active_cycle, self.posting_date)
		self.enablement_cycle = active_cycle["name"]
		self.currency = active_cycle["currency"]
		self.currency_precision = cint(active_cycle["currency_precision"])

		pm = (self.payment_method or "").strip()
		if pm not in ALLOWED_PAYMENT_METHODS:
			frappe.throw(_("Invalid Payment Method '{0}'.").format(pm))
		self.payment_method = pm

		if dest_type == "Bank Account":
			self.treasury_account = None
			if not self.bank_account:
				frappe.throw(_("Destination Bank Account is required."))
			if pm == "Cash":
				frappe.throw(_("Cash payments cannot be posted directly into a Bank Account."))
			get_authorized_bank_account(
				self.bank_account,
				ptype="read",
				require_enabled=True,
				for_update=submitting,
			)
			self.reference_no = clean_bank_statement_reference(self.reference_no)
			cls_val, note_val = _validate_bank_cutoff_for_receipt(
				self.bank_account,
				self.enablement_cycle,
				self.posting_date,
				self.same_day_cutoff_classification,
				self.cutoff_determination_note,
				require_opening=submitting,
			)
			self.same_day_cutoff_classification = cls_val
			self.cutoff_determination_note = note_val
			if submitting:
				canonical_ref = assert_bank_reference_available(self.bank_account, self.reference_no)
				dup = frappe.db.sql(
					"""
					SELECT name
					FROM `tabIncome Receipt`
					WHERE active_bank_reference_key = %s
					  AND name != %s
					LIMIT 1 FOR UPDATE
					""",
					(canonical_ref, self.name or ""),
				)
				if dup:
					frappe.throw(
						_("Bank reference is already active on Income Receipt {0}.").format(dup[0][0])
					)
				self.active_bank_reference_key = canonical_ref
		else:
			self.bank_account = None
			self.same_day_cutoff_classification = ""
			self.cutoff_determination_note = None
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
			if pm != "Cash":
				frappe.throw(
					_("Treasury Account {0} accepts only Cash income. Select Bank Account for {1}.").format(
						self.treasury_account, _(pm)
					)
				)
			self.reference_no = None

		if submitting:
			validate_movement_time(
				active_cycle, dest_type, self.bank_account if dest_type == "Bank Account" else self.treasury_account,
				self.posting_date,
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
		dest_type = (self.destination_type or "Treasury Account").strip()
		canonical_ref = (
			normalize_bank_statement_reference(self.bank_account, self.reference_no)
			if dest_type == "Bank Account"
			else None
		)
		tle = record_income_receipt_movement(self.name, canonical_ref=canonical_ref, reversing=False)
		self.db_set("treasury_ledger_entry", tle.name)
		if canonical_ref:
			self.db_set("active_bank_reference_key", canonical_ref)
		self.db_set("status", "Submitted")

	def before_cancel(self) -> None:
		validate_cancellation_content(self, allowed_fields=("cancellation_reason",))
		if not (self.cancellation_reason or "").strip():
			frappe.throw(_("Cancellation Reason is required to cancel an Income Receipt."))

		dest_type = (self.destination_type or "Treasury Account").strip()
		if dest_type == "Bank Account":
			get_authorized_bank_account(
				self.bank_account,
				ptype="read",
				require_enabled=True,
				for_update=True,
			)
			container_type = "Bank Account"
			container_name = self.bank_account
		else:
			get_authorized_treasury_account(
				self.treasury_account,
				ptype="read",
				require_enabled=True,
				for_update=True,
			)
			container_type = "Treasury Account"
			container_name = self.treasury_account

		assert_treasury_enabled(lock_mode="SHARE")
		quantum = Decimal(1).scaleb(-self.currency_precision)
		amt_dec = to_decimal(self.amount, quantum)
		balances = get_container_balances(
			container_type, container_name, self.enablement_cycle, for_update=True
		)
		if balances["available_balance"] < amt_dec:
			frappe.throw(
				_(
					"Cannot cancel Income Receipt {0}: available balance in {1} ({2}) is less than {3}."
				).format(self.name, container_name, balances["available_balance"], amt_dec)
			)

	def on_cancel(self) -> None:
		self.db_set("cancellation_reason", (self.cancellation_reason or "").strip(), update_modified=False)
		rev_tle = record_income_receipt_movement(self.name, reversing=True)
		self.db_set("reversal_ledger_entry", rev_tle.name)
		self.db_set("active_bank_reference_key", None)
		self.db_set("status", "Cancelled")

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def on_trash(self):
		block_finalized_document_trash(self)


@frappe.whitelist(methods=["POST"])
def cancel_income_receipt_with_reason(
	receipt_name: str,
	cancellation_reason: str,
	request_id: str | None = None,
) -> dict:
	"""Controlled Desk cancellation helper recording mandatory cancellation_reason idempotently."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	clean_reason = (cancellation_reason or "").strip()
	if not clean_reason:
		frappe.throw(_("Cancellation Reason is required."))
	meta_row = frappe.db.get_value(
		"Income Receipt",
		receipt_name,
		["destination_type", "treasury_account", "bank_account"],
		as_dict=True,
	)
	if meta_row:
		lock_enablement_transition(shared=True)
		lock_period_sentinel_shared()
		active_cycle = lock_active_enablement_cycle("SHARE")
		if meta_row.destination_type == "Bank Account" and meta_row.bank_account:
			lock_bank_accounts([meta_row.bank_account])
			if active_cycle:
				get_confirmed_bank_opening_balance(meta_row.bank_account, active_cycle["name"], lock_mode="SHARE")
		elif meta_row.treasury_account:
			lock_treasury_accounts([meta_row.treasury_account])
	doc = frappe.get_doc("Income Receipt", receipt_name, for_update=True)
	doc.check_permission("cancel")
	if cint(doc.docstatus) == 2:
		if (doc.cancellation_reason or "").strip() == clean_reason:
			return {"name": doc.name, "status": doc.status, "idempotent_replay": True}
		frappe.throw(_("Income Receipt {0} is already cancelled.").format(doc.name))
	doc.cancellation_reason = clean_reason
	doc.cancel()
	return {"name": doc.name, "status": doc.status}


def on_bank_deposit_validate_reference(doc, method=None, *, canonical_ref: str | None = None) -> None:
	"""Veto activating a Bank Deposit whose reference is already recognized by an active Income Receipt."""
	key = (canonical_ref or "").strip()
	if not key:
		return
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabIncome Receipt`
		WHERE active_bank_reference_key = %s
		  AND docstatus = 1
		LIMIT 1 FOR UPDATE
		""",
		(key,),
	)
	if rows:
		frappe.throw(
			_("Bank reference is already recognized on active Income Receipt {0}.").format(rows[0][0])
		)


def on_treasury_transition_validation(doc, method=None, *, active_cycle_name=None, seal):
	count = frappe.db.sql(
		"""SELECT COUNT(*) FROM `tabIncome Receipt`
		WHERE docstatus = 0 AND enablement_cycle = %s
		LOCK IN SHARE MODE""", (active_cycle_name,),
	)[0][0]
	reason = _("Income receipts awaiting execution ({0})").format(count)
	seal.record("Income Receipt", ok=not count, reason=reason)

# Copyright (c) 2026, Edwin Carrillo and Contributors
# For license information, please see license.txt

"""Document a comparison between the Treasury ledger and observed funds."""

from __future__ import annotations

from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, getdate

from qota.common.dates import local_now, local_today
from qota.common.files import validate_private_supporting_attachment
from qota.common.naming import next_document_name
from qota.common.transactions import (
	DocumentWithProtectedChildren,
	block_document_rename,
	block_finalized_document_trash,
	validate_child_row_provenance,
)
from qota.treasury.doctype.currency_denomination.currency_denomination import (
	validate_and_compute_denomination_rows,
)
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import (
	lock_enablement_transition,
)
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import (
	get_container_registered_balance_at_date,
)
from qota.treasury.doctype.treasury_period_lock.treasury_period_lock import assert_period_open
from qota.treasury.doctype.treasury_reconciliation_item.treasury_reconciliation_item import (
	ALLOWED_CONTAINER_TYPES,
	can_read_reconciliation_containers,
	exact_reconciliation_amount,
	reconciliation_container_conditions,
)
from qota.treasury.doctype.treasury_settings.treasury_settings import (
	assert_treasury_enabled,
	get_cash_count_mode,
)

_CONTAINER_FIELDS = (("target_type", "target_name", False),)
_REFERENCE_DOCTYPES = {
	"Income Receipt",
	"Expense Receipt",
	"Bank Deposit",
	"Bank Deposit Refund",
	"Treasury Transfer",
	"Treasury Reconciliation Item",
	"Treasury Reconciliation Operation",
}


def get_permission_query_conditions(user=None):
	return reconciliation_container_conditions("Treasury Account Reconciliation", _CONTAINER_FIELDS, user)


def has_permission(doc, user=None, permission_type=None, **kwargs):
	return can_read_reconciliation_containers(doc, _CONTAINER_FIELDS, user)


class TreasuryAccountReconciliation(DocumentWithProtectedChildren):
	def check_if_latest(self):
		lock_enablement_transition(shared=True)
		return super().check_if_latest()

	def autoname(self):
		self.name = next_document_name(self)

	def validate(self):
		validate_child_row_provenance(self, 'denominations', 'Cash Count Denomination', frozen=self.docstatus in (1, 2))
		validate_child_row_provenance(self, 'items', 'Treasury Account Reconciliation Item', frozen=self.docstatus in (1, 2))
		previous = self.get_doc_before_save()
		if previous:
			previous.check_permission("write")

		self.status = "Draft"
		self.reconciled_by = self.reconciled_at = None
		self.cancelled_by = self.cancelled_at = self.cancellation_reason = None
		self.posting_date = getdate(self.posting_date or local_today())
		if self.posting_date > getdate(local_today()):
			frappe.throw(_("Posting Date cannot be in the future."))

		self._authorize_target()
		lock_enablement_transition(shared=True)
		fields = ["account_type"] if self.target_type == "Treasury Account" else ["name"]
		container = frappe.db.get_value(self.target_type, self.target_name, fields, as_dict=True, for_update=True)
		if not container:
			frappe.throw(_("Container name is required."))
		cycle = assert_treasury_enabled()
		if previous and previous.enablement_cycle != cycle["name"]:
			frappe.throw(_("This document belongs to a previous Treasury Enablement Cycle."))
		self.enablement_cycle = cycle["name"]
		self.currency = cycle["currency"]
		self.currency_precision = cint(cycle["currency_precision"])
		quantum = Decimal(1).scaleb(-self.currency_precision)

		frappe.has_permission("Treasury Ledger Entry", "read", throw=True)
		registered = get_container_registered_balance_at_date(
			self.target_type, self.target_name, self.enablement_cycle, self.posting_date, for_update=True
		)
		if registered is None:
			frappe.throw(_("A confirmed Treasury Opening Balance is required on or before the Posting Date."))

		is_bank = self.target_type == "Bank Account"
		self._validate_evidence(quantum, is_bank=is_bank)
		self.registered_balance = registered
		self.difference = self.observed_balance - registered
		self.result = "Matched" if self.difference == 0 else "Discrepancy Identified"
		self._validate_items(quantum)

	def before_submit(self):
		assert_period_open(self.posting_date)
		self.status = "Reconciled"
		self.reconciled_by = frappe.session.user
		self.reconciled_at = local_now()

	def before_cancel(self):
		reason = (self.cancellation_reason or "").strip()
		if not reason:
			frappe.throw(_("Cancellation Reason is required."))

		previous = self.get_doc_before_save()
		previous.check_permission("cancel")
		for field in self.meta.get_valid_columns():
			if field not in {"docstatus", "modified", "modified_by", "cancellation_reason"}:
				self.set(field, previous.get(field))
		for table in ("denominations", "items"):
			self.set(table, [dict(row.as_dict(), docstatus=self.docstatus) for row in previous.get(table)])

		self._authorize_target()
		lock_enablement_transition(shared=True)
		cycle = assert_treasury_enabled()
		if self.enablement_cycle != cycle["name"]:
			frappe.throw(_("This document belongs to a previous Treasury Enablement Cycle."))
		assert_period_open(self.posting_date)
		assert_period_open(local_today())
		self.status = "Cancelled"
		self.cancellation_reason = reason
		self.cancelled_by = frappe.session.user
		self.cancelled_at = local_now()

	def update_child_table(self, fieldname, df=None):
		# Frappe writes the parent first, then deletes omitted rows before calling child.db_update.
		if fieldname == "denominations" and frappe.db.get_value(self.doctype, self.name, "docstatus"):
			validate_child_row_provenance(self, fieldname, "Cash Count Denomination", frozen=True)
		return super().update_child_table(fieldname, df)

	def _authorize_target(self):
		if self.target_type not in ALLOWED_CONTAINER_TYPES or not self.target_name:
			frappe.throw(_("Select a Treasury container."))
		frappe.has_permission(self.target_type, "read", doc=self.target_name, throw=True)
		self.treasury_account = self.target_name if self.target_type == "Treasury Account" else None
		self.bank_account = self.target_name if self.target_type == "Bank Account" else None
		self.collection_point = self.target_name if self.target_type == "Collection Point" else None

	def _validate_evidence(self, quantum, *, is_bank):
		self.reference_no = (self.reference_no or "").strip() or None
		self.remarks = (self.remarks or "").strip() or None
		if self.supporting_attachment:
			self.supporting_attachment = validate_private_supporting_attachment(
				self.supporting_attachment, field_label=_("Supporting Attachment")
			)
		if is_bank and not (self.reference_no or self.supporting_attachment):
			frappe.throw(_("Provide a bank statement reference or supporting attachment."))

		self.count_mode = _count_mode_for_target(self.target_type, current=True)
		if self.count_mode == "By Denomination":
			self.observed_balance = validate_and_compute_denomination_rows(
				self.denominations, self.currency, "Reconciliation", quantum, allow_empty_zero=True
			)
		else:
			if self.denominations:
				frappe.throw(_("Denomination rows are only allowed for cash counts by denomination."))
			self.observed_balance = exact_reconciliation_amount(self.observed_balance, quantum)
		if self.observed_balance < 0:
			frappe.throw(_("Observed Balance cannot be negative."))

	def _validate_items(self, quantum):
		references = set()
		for row in self.items:
			row.description = (row.description or "").strip()
			if not row.description:
				frappe.throw(_("Row {0}: Description is required.").format(row.idx))
			row.currency = self.currency
			if row.amount not in (None, ""):
				row.amount = exact_reconciliation_amount(row.amount, quantum)

			if not row.reference_doctype and not row.reference_name:
				continue
			key = (row.reference_doctype, row.reference_name)
			if row.reference_doctype not in _REFERENCE_DOCTYPES or not row.reference_name:
				frappe.throw(_("Row {0}: Select an allowed reconciliation reference.").format(row.idx))
			if key in references:
				frappe.throw(_("A reconciliation reference can only be entered once per document."))
			references.add(key)

			reference = frappe.get_doc(*key)
			reference.check_permission("read")
			if not self._reference_belongs_to_target(reference):
				frappe.throw(_("Row {0}: The reference does not match this Treasury container and cycle.").format(row.idx))

	def _reference_belongs_to_target(self, reference):
		target = (self.target_type, self.target_name)
		cycle = self.enablement_cycle
		match reference.doctype:
			case "Treasury Reconciliation Item":
				return reference.enablement_cycle == cycle and target == (reference.container_type, reference.container_name)
			case "Treasury Reconciliation Operation":
				return cint(reference.docstatus) == 1 and reference.status == "Submitted" and reference.enablement_cycle == cycle and target in {
					(reference.container_type, reference.container_name),
					(reference.recovery_destination_type, reference.recovery_destination_name),
				}
			case "Treasury Transfer":
				for kind, name in (
					(reference.origin_type, reference.origin_name),
					(reference.destination_type, reference.destination_name),
				):
					if kind not in ALLOWED_CONTAINER_TYPES or not name:
						return False
					frappe.has_permission(kind, "read", doc=name, throw=True)
				return cint(reference.docstatus) == 1 and reference.status in ("Pending Receipt", "Received") and reference.enablement_cycle == cycle and target in {
					(reference.origin_type, reference.origin_name),
					(reference.destination_type, reference.destination_name),
				}
			case "Income Receipt" | "Expense Receipt" | "Bank Deposit" | "Bank Deposit Refund":
				if cint(reference.docstatus) != 1:
					return False

		# An approved reference must have affected this target in this cycle.
		return bool(frappe.db.exists(
			"Treasury Ledger Entry",
			{
				"enablement_cycle": cycle,
				"container_type": self.target_type,
				"container_name": self.target_name,
				"reference_doctype": reference.doctype,
				"reference_name": reference.name,
				"is_reversal": 0,
			},
		))

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def on_trash(self):
		block_finalized_document_trash(self)

	def before_update_after_submit(self):
		validate_child_row_provenance(self, 'denominations', 'Cash Count Denomination', frozen=self.docstatus in (1, 2))
		validate_child_row_provenance(self, 'items', 'Treasury Account Reconciliation Item', frozen=self.docstatus in (1, 2))


@frappe.whitelist(methods=["POST"])
def cancel_account_reconciliation_with_reason(reconciliation_name: str, cancellation_reason: str) -> dict:
	doc = frappe.get_doc("Treasury Account Reconciliation", reconciliation_name)
	doc.check_permission("cancel")
	doc.cancellation_reason = cancellation_reason
	doc.cancel()
	return {"name": doc.name, "status": doc.status}


def on_treasury_transition_validation(doc, method=None, *, active_cycle_name=None, seal):
	count = frappe.db.sql(
		"""SELECT COUNT(*) FROM `tabTreasury Account Reconciliation`
		WHERE docstatus = 0 AND enablement_cycle = %s
		LOCK IN SHARE MODE""", (active_cycle_name,),
	)[0][0]
	reason = _("Pending account reconciliations ({0})").format(count)
	seal.record("Treasury Account Reconciliation", ok=not count, reason=reason)


def on_bank_account_trash(doc, method=None) -> None:
	"""Veto deleting a Bank Account referenced by any Treasury Account Reconciliation."""
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabTreasury Account Reconciliation`
		WHERE target_type = 'Bank Account' AND target_name = %s
		LIMIT 1 LOCK IN SHARE MODE
		""",
		(doc.name,),
	)
	if rows:
		frappe.throw(
			_("Cannot delete Bank Account {0} because it is referenced by Treasury Account Reconciliation {1}.").format(
				doc.name, rows[0][0]
			)
		)


def _count_mode_for_target(target_type, *, current=False):
	return "Total Amount" if target_type == "Bank Account" else get_cash_count_mode(current=current)


@frappe.whitelist(methods=["GET"])
def get_reconciliation_count_mode(target_type: str, target_name: str) -> str:
	frappe.has_permission("Treasury Account Reconciliation", "read", throw=True)
	if target_type not in ALLOWED_CONTAINER_TYPES:
		raise frappe.PermissionError
	frappe.has_permission(target_type, "read", doc=target_name, throw=True)
	return _count_mode_for_target(target_type)

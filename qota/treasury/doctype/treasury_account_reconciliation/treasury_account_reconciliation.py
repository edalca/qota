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
from qota.treasury.doctype.currency_denomination.currency_denomination import (
	validate_and_compute_denomination_rows,
)
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import lock_enablement_transition
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import get_container_registered_balance_at_date
from qota.treasury.doctype.treasury_period_lock.treasury_period_lock import assert_period_open
from qota.treasury.doctype.treasury_reconciliation_item.treasury_reconciliation_item import (
	ALLOWED_CONTAINER_TYPES,
	can_read_reconciliation_containers,
	exact_reconciliation_amount,
	reconciliation_container_conditions,
)
from qota.treasury.doctype.treasury_settings.treasury_settings import assert_treasury_enabled, get_cash_count_mode
from qota.treasury.naming import next_treasury_document_name

_CONTAINER_FIELDS = (("target_type", "target_name", False),)
_REFERENCE_DOCTYPES = {
	"Income Receipt",
	"Expense Receipt",
	"Payment Verification",
	"Treasury Transfer",
	"Treasury Reconciliation Item",
	"Treasury Reconciliation Operation",
}


def get_permission_query_conditions(user=None):
	return reconciliation_container_conditions("Treasury Account Reconciliation", _CONTAINER_FIELDS, user)


def has_permission(doc, user=None, permission_type=None, **kwargs):
	return can_read_reconciliation_containers(doc, _CONTAINER_FIELDS, user)


class TreasuryAccountReconciliation(Document):
	def autoname(self):
		self.name = next_treasury_document_name(self)

	def validate(self):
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

		self._validate_evidence(quantum, is_bank=container.get("account_type") == "Bank")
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
			self.set(table, [row.as_dict() for row in previous.get(table)])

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

	def _authorize_target(self):
		if self.target_type not in ALLOWED_CONTAINER_TYPES or not self.target_name:
			frappe.throw(_("Select a Treasury container."))
		frappe.has_permission(self.target_type, "read", doc=self.target_name, throw=True)
		self.treasury_account = self.target_name if self.target_type == "Treasury Account" else None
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

		self.count_mode = "Total Amount" if is_bank else get_cash_count_mode(current=True)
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
			case "Payment Verification":
				if reference.status != "Approved":
					return False
			case "Income Receipt" | "Expense Receipt":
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


@frappe.whitelist(methods=["POST"])
def cancel_account_reconciliation_with_reason(reconciliation_name: str, cancellation_reason: str) -> dict:
	doc = frappe.get_doc("Treasury Account Reconciliation", reconciliation_name)
	doc.check_permission("cancel")
	doc.cancellation_reason = cancellation_reason
	doc.cancel()
	return {"name": doc.name, "status": doc.status}

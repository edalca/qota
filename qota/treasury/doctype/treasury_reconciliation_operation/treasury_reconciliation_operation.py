# Copyright (c) 2026, Edwin Carrillo and Contributors
# For license information, please see license.txt

"""Resolve individually recorded Treasury discrepancies."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, getdate

from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import validate_movement_time
from qota.common.dates import local_now, local_today
from qota.common.files import validate_private_supporting_attachment
from qota.common.money import to_decimal
from qota.collections.doctype.bank_account.bank_account import lock_bank_accounts
from qota.treasury.doctype.cash_session.cash_session import get_and_lock_active_cash_session
from qota.collections.doctype.collection_point.collection_point import lock_collection_points
from qota.treasury.doctype.treasury_account.treasury_account import lock_treasury_accounts
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import lock_enablement_transition
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import (
	get_container_balances,
	record_reconciliation_operation_movement,
)
from qota.treasury.doctype.treasury_period_lock.treasury_period_lock import assert_period_open
from qota.treasury.doctype.treasury_reconciliation_item.treasury_reconciliation_item import (
	ALLOWED_CONTAINER_TYPES,
	apply_reconciliation_resolution,
	can_read_reconciliation_containers,
	exact_reconciliation_amount,
	lock_reconciliation_items,
	reconciliation_container_conditions,
)
from qota.treasury.doctype.treasury_settings.treasury_settings import assert_treasury_enabled
from qota.common.naming import next_document_name
from qota.common.transactions import DocumentWithProtectedChildren, block_document_rename, block_finalized_document_trash, validate_child_row_provenance

_CONTAINER_FIELDS = (
	("container_type", "container_name", False),
	("recovery_destination_type", "recovery_destination_name", True),
)
_ITEM_TYPES = {
	"Recovery": {"Cash Shortage"},
	"Surplus Recognition": {"Cash Surplus"},
	"Compensation": {"Cash Shortage", "Cash Surplus"},
	"Write-off": {"Cash Shortage"},
	"Reinstatement": {"Rejected Transfer"},
}
def get_permission_query_conditions(user=None):
	return reconciliation_container_conditions("Treasury Reconciliation Operation", _CONTAINER_FIELDS, user)


def has_permission(doc, user=None, permission_type=None, **kwargs):
	return can_read_reconciliation_containers(doc, _CONTAINER_FIELDS, user)


class TreasuryReconciliationOperation(DocumentWithProtectedChildren):
	def check_if_latest(self):
		lock_enablement_transition(shared=True)
		return super().check_if_latest()

	def autoname(self):
		self.name = next_document_name(self)

	def validate(self):
		validate_child_row_provenance(self, 'allocations', 'Treasury Reconciliation Allocation', frozen=self.docstatus in (1, 2))
		previous = self.get_doc_before_save()
		if previous:
			previous.check_permission("write")

		self.status = "Draft"
		self.resolved_by = self.resolved_at = None
		self.cancelled_by = self.cancelled_at = self.cancellation_reason = None
		self.cash_session = self.reversal_cash_session = None

		self.operation_type = (self.operation_type or "").strip()
		if self.operation_type not in _ITEM_TYPES:
			frappe.throw(_("Select a valid reconciliation operation type."))
		self.reason = (self.reason or "").strip()
		if not self.reason:
			frappe.throw(_("Reason is required."))
		self.reference_no = (self.reference_no or "").strip() or None
		if self.supporting_attachment:
			self.supporting_attachment = validate_private_supporting_attachment(
				self.supporting_attachment, field_label=_("Supporting Attachment")
			)
		if self.operation_type == "Reinstatement" and not (self.reference_no or self.supporting_attachment):
			frappe.throw(_("Document the actual return of funds before reinstating a historical transfer."))

		self.posting_date = getdate(self.posting_date or local_today())
		if self.posting_date > getdate(local_today()):
			frappe.throw(_("Posting Date cannot be in the future."))

		self._authorize_containers()
		for row in self.allocations:
			row.treasury_ledger_entry = row.reversal_ledger_entry = None
			row.resolution_applied = 0
		self._prepare(execute=cint(self.docstatus) == 1)

	def before_submit(self):
		self.status = "Submitted"
		self.resolved_by = frappe.session.user
		self.resolved_at = local_now()

	def on_submit(self):
		self._apply_prepared()

	def before_cancel(self):
		reason = (self.cancellation_reason or "").strip()
		if not reason:
			frappe.throw(_("Cancellation Reason is required."))

		previous = self.get_doc_before_save()
		previous.check_permission("cancel")
		for field in self.meta.get_valid_columns():
			if field not in {"docstatus", "modified", "modified_by", "cancellation_reason"}:
				self.set(field, previous.get(field))
		self.set("allocations", [row.as_dict() for row in previous.allocations])
		self.cancellation_reason = reason
		self._authorize_containers()
		self._prepare(execute=True, reversal=True)
		self.status = "Cancelled"
		self.cancelled_at = local_now()
		self.cancelled_by = frappe.session.user

	def on_cancel(self):
		self._apply_prepared(reversal=True)

	def _authorize_containers(self):
		if not self.container_name or self.container_type not in ALLOWED_CONTAINER_TYPES:
			frappe.throw(_("Select the container of the reconciliation items."))
		if self.operation_type == "Recovery":
			if self.recovery_destination_type not in ALLOWED_CONTAINER_TYPES or not self.recovery_destination_name:
				frappe.throw(_("Select the container that received the recovered funds."))
		elif self.recovery_destination_type or self.recovery_destination_name:
			frappe.throw(_("A recovery destination is only allowed for Recovery."))

		for type_field, name_field, _optional in _CONTAINER_FIELDS:
			container_type, container_name = self.get(type_field), self.get(name_field)
			if container_type:
				frappe.has_permission(container_type, "read", doc=container_name, throw=True)
		self.treasury_account = self.container_name if self.container_type == "Treasury Account" else None
		self.bank_account = self.container_name if self.container_type == "Bank Account" else None
		self.collection_point = self.container_name if self.container_type == "Collection Point" else None
		self.recovery_treasury_account = (
			self.recovery_destination_name if self.recovery_destination_type == "Treasury Account" else None
		)
		self.recovery_bank_account = (
			self.recovery_destination_name if self.recovery_destination_type == "Bank Account" else None
		)
		self.recovery_collection_point = (
			self.recovery_destination_name if self.recovery_destination_type == "Collection Point" else None
		)

	def _prepare(self, *, execute: bool, reversal: bool = False):
		names = [row.reconciliation_item for row in self.allocations]
		if not names or None in names or "" in names or len(set(names)) != len(names):
			frappe.throw(_("Select at least one reconciliation item and allocate each item only once."))

		lock_enablement_transition(shared=True)
		movement_type, movement_name = self._lock_containers(execute, reversal)
		reinstating = self.operation_type == "Reinstatement" and execute and not reversal
		historical_transfers = self._lock_historical_transfers(names) if reinstating else {}
		if sorted(names) != lock_reconciliation_items(names):
			frappe.throw(_("One or more reconciliation items do not exist."))

		cycle = assert_treasury_enabled()
		previous = self.get_doc_before_save()
		if previous and previous.enablement_cycle != cycle["name"]:
			frappe.throw(_("This document belongs to a previous Treasury Enablement Cycle."))
		self.enablement_cycle = cycle["name"]
		self.currency = cycle["currency"]
		self.currency_precision = cint(cycle["currency_precision"])
		quantum = Decimal(1).scaleb(-self.currency_precision)
		effective_date = getdate(local_today()) if reversal else self.posting_date

		totals = defaultdict(Decimal)
		prepared = []
		for row in sorted(self.allocations, key=lambda allocation: allocation.reconciliation_item):
			item = frappe.get_doc("Treasury Reconciliation Item", row.reconciliation_item, for_update=True)
			item.check_permission("read")
			amount = self._validate_item(item, row, cycle, quantum, reversal)
			if reinstating:
				self._validate_historical_debit(item, historical_transfers.get(item.reference_name), quantum)
			totals[item.item_type] += amount
			prepared.append((row, item, amount))

		if self.operation_type == "Compensation" and totals["Cash Shortage"] != totals["Cash Surplus"]:
			frappe.throw(_("Compensation must allocate the same total to cash shortages and cash surpluses."))

		if not execute:
			return
		if reversal:
			assert_period_open(self.posting_date)
		assert_period_open(effective_date)
		if self.operation_type != "Write-off":
			validate_movement_time(
				cycle, movement_type, movement_name, effective_date,
				session=self.reversal_cash_session if reversal else self.cash_session,
			)
			balances = get_container_balances(
				movement_type, movement_name, self.enablement_cycle, for_update=True
			)
			if not balances["has_opening_balance"]:
				frappe.throw(_("A confirmed Treasury Opening Balance is required."))
			movement_total = sum(amount for _, item, amount in prepared if self._posts_movement(item))
			if reversal and balances["available_balance"] < movement_total:
				frappe.throw(_("Available funds are insufficient to reverse this reconciliation operation."))
			if not reversal and balances["surplus_reserved"] < totals["Cash Surplus"]:
				frappe.throw(_("The container's cash surplus reserve is insufficient for this operation."))

		self.flags.prepared_reconciliation = (prepared, movement_type, movement_name, effective_date)

	def _lock_containers(self, execute, reversal):
		container = (self.container_type, self.container_name)
		destination = (
			(self.recovery_destination_type, self.recovery_destination_name)
			if self.operation_type == "Recovery" else container
		)
		points = {name for kind, name in (container, destination) if kind == "Collection Point"}
		bank_accounts = {name for kind, name in (container, destination) if kind == "Bank Account"}
		accounts = {name for kind, name in (container, destination) if kind == "Treasury Account"}
		has_physical_movement = self.operation_type in ("Recovery", "Reinstatement")
		if execute and has_physical_movement and destination[0] == "Collection Point":
			if not reversal and self.posting_date != getdate(local_today()):
				frappe.throw(_("Use today's Posting Date for recovery or reinstatement at a Collection Point."))
			session = get_and_lock_active_cash_session(
				destination[1], additional_points=points - {destination[1]},
				bank_accounts=bank_accounts,
				treasury_accounts=accounts, current=True,
			)
			if reversal:
				self.reversal_cash_session = session.name
			else:
				self.cash_session = session.name
		else:
			if (
				lock_collection_points(points) != sorted(points)
				or lock_bank_accounts(bank_accounts) != sorted(bank_accounts)
				or lock_treasury_accounts(accounts) != sorted(accounts)
			):
				frappe.throw(_("A selected Treasury container does not exist."))
		if execute and self.operation_type != "Write-off" and not cint(
			frappe.db.get_value(*destination, "enabled", for_update=True)
		):
			frappe.throw(_("Treasury container {0} is disabled.").format(destination[1]))
		return destination

	def _validate_item(self, item, row, cycle, quantum, reversal):
		if (item.container_type, item.container_name) != (self.container_type, self.container_name):
			frappe.throw(_("All allocations must belong to the selected reconciliation container."))
		if (item.enablement_cycle, item.currency, cint(item.currency_precision)) != (
			cycle["name"], cycle["currency"], self.currency_precision
		):
			frappe.throw(_("The reconciliation item must belong to the same enablement cycle and currency."))
		if item.item_type not in _ITEM_TYPES[self.operation_type]:
			frappe.throw(_("Reconciliation item {0} is incompatible with this operation type.").format(item.name))
		origin_date = frappe.db.get_value("Treasury Ledger Entry", item.treasury_ledger_entry, "posting_date")
		if not origin_date or getdate(origin_date) > self.posting_date:
			frappe.throw(_("The reconciliation date cannot precede the original movement."))
		amount = exact_reconciliation_amount(row.amount, quantum)
		limit = item.resolved_amount if reversal else item.pending_amount
		if amount <= 0 or amount > to_decimal(limit, quantum):
			frappe.throw(_("The amount exceeds the balance of reconciliation item {0}.").format(item.name))
		row.amount = amount
		row.currency = item.currency
		return amount

	def _lock_historical_transfers(self, names):
		references = frappe.db.get_values(
			"Treasury Reconciliation Item",
			filters={"name": ("in", names), "item_type": "Rejected Transfer", "reference_doctype": "Treasury Transfer"},
			fieldname="reference_name", pluck=True,
		)
		return {
			name: frappe.db.get_value(
				"Treasury Transfer", name,
				["name", "status", "enablement_cycle", "origin_type", "origin_name", "origin_entry", "reservation_entry"],
				as_dict=True, for_update=True,
			)
			for name in sorted(set(references))
		}

	def _validate_historical_debit(self, item, transfer, quantum):
		error = _(
			"Reinstatement requires a rejected historical transfer with an outstanding physical or bank debit."
		)
		# A pending request carries a reservation and rejecting it has no physical debit.
		if (
			not transfer or transfer.status != "Rejected" or transfer.reservation_entry
			or item.origin_stage != "Transfer Rejection" or item.reference_doctype != "Treasury Transfer"
			or (transfer.enablement_cycle, transfer.origin_type, transfer.origin_name, transfer.origin_entry) != (
				item.enablement_cycle, item.container_type, item.container_name, item.treasury_ledger_entry
			)
		):
			frappe.throw(error)
		frappe.has_permission("Treasury Transfer", "read", doc=transfer.name, throw=True)
		debit = frappe.get_doc("Treasury Ledger Entry", item.treasury_ledger_entry, for_update=True)
		if (
			(debit.reference_doctype, debit.reference_name, debit.movement_type) != (
				item.reference_doctype, item.reference_name, "Transfer Out"
			)
			or (debit.enablement_cycle, debit.container_type, debit.container_name, debit.currency, cint(debit.currency_precision)) != (
				item.enablement_cycle, item.container_type, item.container_name, item.currency, cint(item.currency_precision)
			)
			or to_decimal(debit.physical_delta, quantum) != -to_decimal(item.original_amount, quantum)
			or to_decimal(debit.transfer_reserve_delta, quantum) != 0 or cint(debit.is_reversal)
			or frappe.db.get_value("Treasury Ledger Entry", {"reverses_entry": debit.name}, "name", for_update=True)
		):
			frappe.throw(error)
		related_items = frappe.db.get_values(
			"Treasury Reconciliation Item",
			filters={"treasury_ledger_entry": debit.name, "item_type": "Rejected Transfer"},
			fieldname="name", pluck=True, for_update=True,
		)
		if related_items != [item.name]:
			frappe.throw(error)

	def _posts_movement(self, item):
		return self.operation_type != "Write-off" and (
			self.operation_type != "Compensation" or item.item_type == "Cash Surplus"
		)

	def _apply_prepared(self, *, reversal=False):
		prepared, container_type, container_name, date = self.flags.prepared_reconciliation
		for row, item, amount in prepared:
			if bool(row.resolution_applied) != reversal:
				continue
			if self._posts_movement(item):
				entry = self._post_movement(row, item, amount, container_type, container_name, date, reversal)
				# The ledger link is available after Frappe persists the submitted
				# source. Publish it without reentering the parent's lifecycle.
				fieldname = "reversal_ledger_entry" if reversal else "treasury_ledger_entry"
				self._persist_child_fields(row, {fieldname: entry.name})
			apply_reconciliation_resolution(item, amount, reversal=reversal)
			self._persist_child_fields(row, {"resolution_applied": int(not reversal)})

	def _post_movement(self, row, item, amount, container_type, container_name, date, reversal):
		return record_reconciliation_operation_movement(self.name, row.name, reversing=reversal)

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def on_trash(self):
		block_finalized_document_trash(self)

	def before_update_after_submit(self):
		validate_child_row_provenance(self, 'allocations', 'Treasury Reconciliation Allocation', frozen=self.docstatus in (1, 2))


@frappe.whitelist(methods=["POST"])
def cancel_reconciliation_operation_with_reason(operation_name: str, cancellation_reason: str) -> dict:
	doc = frappe.get_doc("Treasury Reconciliation Operation", operation_name)
	doc.check_permission("cancel")
	doc.cancellation_reason = cancellation_reason
	doc.cancel()
	return {"name": doc.name, "status": doc.status}


def on_treasury_transition_validation(doc, method=None, *, active_cycle_name=None, seal):
	count = frappe.db.sql(
		"""SELECT COUNT(*) FROM `tabTreasury Reconciliation Operation`
		WHERE docstatus = 0 AND enablement_cycle = %s
		LOCK IN SHARE MODE""", (active_cycle_name,),
	)[0][0]
	reason = _("Pending reconciliation operations ({0})").format(count)
	seal.record("Treasury Reconciliation Operation", ok=not count, reason=reason)


def on_bank_account_trash(doc, method=None) -> None:
	"""Veto deleting a Bank Account referenced by any Treasury Reconciliation Operation."""
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabTreasury Reconciliation Operation`
		WHERE (container_type = 'Bank Account' AND container_name = %s)
		   OR (recovery_destination_type = 'Bank Account' AND recovery_destination_name = %s)
		LIMIT 1 LOCK IN SHARE MODE
		""",
		(doc.name, doc.name),
	)
	if rows:
		frappe.throw(
			_("Cannot delete Bank Account {0} because it is referenced by Treasury Reconciliation Operation {1}.").format(
				doc.name, rows[0][0]
			)
		)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def search_allocatable_items(doctype, txt, searchfield, start, page_len, filters):
	frappe.has_permission("Treasury Reconciliation Operation", "read", throw=True)
	filters = frappe.parse_json(filters) if isinstance(filters, str) else (filters or {})
	types = _ITEM_TYPES.get(filters.get("operation_type"))
	if not types or not filters.get("container_name"):
		return []
	return frappe.get_list(
		"Treasury Reconciliation Item", filters={
			"name": ["like", f"%{txt}%"], "container_name": filters["container_name"],
			"container_type": filters.get("container_type"), "item_type": ["in", sorted(types)],
			"pending_amount": [">", 0],
		},
		fields=["name", "item_type", "pending_amount"], as_list=True, start=start, page_length=page_len,
		order_by="name",
	)

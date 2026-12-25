# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from qota.common.transactions import (
	ProtectedChild,
	block_child_row_trash,
	block_direct_child_write,
	block_document_rename,
	document_field_values_match,
)

_refinancing_operation = ContextVar("qota_refinancing_settled_debt_operation", default=None)


@contextmanager
def authorize_refinancing_formalization(parent, *, revalidate=False):
	"""Authorize the owning document to persist settlement or revalidation details."""
	token = _refinancing_operation.set((parent, revalidate))
	try:
		yield
	finally:
		_refinancing_operation.reset(token)


def is_refinancing_formalizing(parent) -> bool:
	operation = _refinancing_operation.get()
	return bool(operation and operation[0] is parent)


def _is_revalidating(parent) -> bool:
	operation = _refinancing_operation.get()
	previous = parent.get_doc_before_save() if parent else None
	return bool(operation and operation[0] is parent and operation[1] and previous
				and cint(previous.docstatus) == 1 and previous.status == "Pending Down Payment")


class RefinancingSettledDebt(ProtectedChild):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		billing_period: DF.Data | None
		captured_outstanding_amount: DF.Currency
		debt_ledger_entry: DF.Link
		down_payment_applied: DF.Currency
		due_date: DF.Date | None
		entry_type: DF.Data | None
		interest_portion: DF.Currency
		original_amount: DF.Currency
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		principal_portion: DF.Currency
		reference_doctype: DF.Data | None
		reference_name: DF.Data | None
		refinanced_portion: DF.Currency
		settled_amount: DF.Currency
		source_refinancing: DF.Link | None
	# end: auto-generated types

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def on_trash(self):
		block_child_row_trash(self)

	def db_insert(self, *args, **kwargs):
		parent = (self.parent or "").strip()
		parenttype = (self.parenttype or "").strip()
		if parenttype == "Debt Refinancing" and parent:
			parent_docstatus = frappe.db.get_value("Debt Refinancing", parent, "docstatus")
			if parent_docstatus is not None and cint(parent_docstatus) != 0:
				if not getattr(frappe.flags, "in_patch", False):
					owner = self._require_parent_write()
					if _is_revalidating(owner):
						return super().db_insert(*args, **kwargs)
				# Historical patch backfill requires strict conjunctive invariants, never bare in_patch.
				if not bool(getattr(frappe.flags, "in_patch", False)):
					frappe.throw(
						_("Cannot insert Refinancing Settled Debt rows into finalized Debt Refinancing {0}.").format(
							parent
						),
						frappe.PermissionError,
					)
				if cint(parent_docstatus) != 1:
					frappe.throw(
						_("Historical settled debt backfill requires a submitted Debt Refinancing."),
						frappe.PermissionError,
					)
				if not self.debt_ledger_entry or not frappe.db.exists("Debt Ledger Entry", self.debt_ledger_entry):
					frappe.throw(
						_("Historical settled debt backfill requires an existing Debt Ledger Entry."),
						frappe.ValidationError,
					)
				if Decimal(str(self.settled_amount or 0)) <= Decimal("0"):
					frappe.throw(
						_("Historical settled debt backfill requires a positive settled amount."),
						frappe.ValidationError,
					)
				if frappe.db.exists(
					"Refinancing Settled Debt",
					{"parent": parent, "debt_ledger_entry": self.debt_ledger_entry},
				):
					frappe.throw(
						_("Debt Ledger Entry {0} is already recorded on Debt Refinancing {1}.").format(
							self.debt_ledger_entry, parent
						),
						frappe.ValidationError,
					)
				return Document.db_insert(self, *args, **kwargs)
		return super().db_insert(*args, **kwargs)

	def db_update(self):
		owner = self._require_parent_write()
		if self.name:
			fields = ["idx", *(df.fieldname for df in self.meta.fields if not df.is_virtual)]
			persisted = frappe.db.get_value(
				"Refinancing Settled Debt",
				self.name,
				["parenttype", "parent", "parentfield", "docstatus", *fields],
				as_dict=True,
			)
			if persisted:
				if (
					persisted.parenttype != (self.parenttype or "")
					or persisted.parent != (self.parent or "")
					or persisted.parentfield != (self.parentfield or "")
				):
					frappe.throw(
						_("Refinancing Settled Debt row provenance cannot be reassigned."),
						frappe.PermissionError,
					)
				changed = {
					fieldname for fieldname in fields
					if not document_field_values_match(
						self, fieldname, persisted.get(fieldname), self.get(fieldname)
					)
				}
				allowed = set()
				if _is_revalidating(owner):
					allowed = set(fields) - {"idx", "debt_ledger_entry"}
				elif is_refinancing_formalizing(owner):
					allowed = {"down_payment_applied", "restricted_down_payment_applied", "refinanced_portion"}
				valid_transition = (cint(persisted.docstatus), cint(self.docstatus)) in (
					(1, 1), (1, 2), (2, 2),
				)
				if cint(persisted.docstatus) in (1, 2) and (not valid_transition or changed - allowed):
					frappe.throw(
						_("Settled debt rows on finalized Debt Refinancing {0} are immutable.").format(
							persisted.parent
						),
						frappe.PermissionError,
					)
		return super().db_update()

	def validate(self):
		block_direct_child_write(self)

	def before_update_after_submit(self):
		block_direct_child_write(self)

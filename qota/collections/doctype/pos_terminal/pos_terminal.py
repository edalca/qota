# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Simple catalog of institutional POS Terminals bound to Bank Accounts."""

from __future__ import annotations

from collections.abc import Iterable

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from qota.collections.doctype.bank_account.bank_account import (
	clean_bank_statement_reference,
	get_authorized_bank_account,
	lock_bank_accounts,
)
from qota.common.transactions import block_document_rename


def lock_pos_terminals(names: Iterable[str]) -> list[str]:
	"""Lock POS Terminal header rows in ascending name order (`L11b`)."""
	unique_names = sorted({str(name).strip() for name in names if name and str(name).strip()})
	if not unique_names:
		return []
	return list(
		frappe.db.get_values(
			"POS Terminal",
			filters={"name": ("in", unique_names)},
			fieldname="name",
			order_by="name asc",
			for_update=True,
			pluck=True,
		)
		or ()
	)


def normalize_terminal_key(bank_account: str, raw_identifier: str | None) -> tuple[str, str]:
	"""Return `(cleaned_identifier, length_prefixed_unique_key)` for a POS Terminal."""
	ba = (bank_account or "").strip()
	if not ba:
		frappe.throw(_("Bank Account is required for a POS Terminal."))
	cleaned = clean_bank_statement_reference(raw_identifier)
	return cleaned, f"{len(ba)}:{ba}|{cleaned}"


class POSTerminal(Document):
	"""Catalog of POS card terminals associated with an institutional Bank Account."""

	def before_rename(self, *args, **kwargs):
		block_document_rename(self)

	def validate(self) -> None:
		self.terminal_name = " ".join((self.terminal_name or "").split())
		if not self.terminal_name:
			frappe.throw(_("Terminal Name is required."))
		if not self.bank_account:
			frappe.throw(_("Bank Account is required."))

		cleaned_id, norm_key = normalize_terminal_key(self.bank_account, self.terminal_identifier)
		self.terminal_identifier = cleaned_id
		self.normalized_terminal_key = norm_key
		self.notes = (self.notes or "").strip() or None

		require_enabled = bool(cint(self.enabled)) or self.is_new()
		get_authorized_bank_account(
			self.bank_account,
			ptype="read",
			require_enabled=require_enabled,
			for_update=False,
		)

		if not self.is_new():
			previous = frappe.db.get_value(
				"POS Terminal",
				self.name,
				["bank_account", "terminal_identifier"],
				as_dict=True,
			)
			if previous and (
				previous.bank_account != self.bank_account
				or previous.terminal_identifier != self.terminal_identifier
			):
				# Owners referencing this terminal veto mutating its bound bank_account or identifier.
				self.run_method("validate_identity_change")

	def on_trash(self) -> None:
		if self.bank_account:
			lock_bank_accounts([self.bank_account])
		lock_pos_terminals([self.name])
		self.run_method("validate_trash")


def validate_active_terminal_for_payment(
	terminal_name: str,
	*,
	lock: bool = False,
	user: str | None = None,
) -> dict:
	"""Verify that `terminal_name` and its Bank Account are enabled and accessible (`L11a -> L11b`)."""
	clean_name = (terminal_name or "").strip()
	if not clean_name:
		frappe.throw(_("POS Terminal is required for Card payments."))

	probe = frappe.db.get_value(
		"POS Terminal",
		clean_name,
		["name", "bank_account"],
		as_dict=True,
	)
	if not probe:
		frappe.throw(_("POS Terminal {0} does not exist.").format(clean_name))

	if lock and probe.bank_account:
		lock_bank_accounts([probe.bank_account])
		lock_pos_terminals([clean_name])

	row = frappe.db.get_value(
		"POS Terminal",
		clean_name,
		["name", "terminal_name", "terminal_identifier", "bank_account", "enabled"],
		as_dict=True,
		for_update=lock,
	)
	if not row:
		frappe.throw(_("POS Terminal {0} does not exist.").format(clean_name))
	if lock and row.bank_account != probe.bank_account:
		frappe.throw(_("POS Terminal {0} changed concurrently. Please retry.").format(clean_name))

	frappe.has_permission("POS Terminal", "read", doc=clean_name, user=user, throw=True)
	if not cint(row["enabled"]):
		frappe.throw(_("POS Terminal {0} is disabled.").format(clean_name))

	get_authorized_bank_account(
		row["bank_account"],
		user=user,
		ptype="read",
		require_enabled=True,
		for_update=lock,
	)
	return row


def on_bank_account_trash(doc, method=None) -> None:
	"""Veto deleting a Bank Account referenced by any POS Terminal."""
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabPOS Terminal`
		WHERE bank_account = %s
		LIMIT 1 LOCK IN SHARE MODE
		""",
		(doc.name,),
	)
	if rows:
		frappe.throw(
			_("Cannot delete Bank Account {0} because it is referenced by POS Terminal {1}.").format(
				doc.name, rows[0][0]
			)
		)

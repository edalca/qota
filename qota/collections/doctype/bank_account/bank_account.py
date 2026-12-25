# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Institutional Bank Account catalog owned by Collections and shared with Treasury."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Iterable

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from qota.billing.doctype.billing_settings.billing_settings import (
	get_institutional_currency,
)
from qota.common.transactions import block_document_rename

ALLOWED_BANK_ACCOUNT_TYPES: tuple[str, ...] = ("Checking", "Savings")
_LEDGER_HEAD_AUTH = object()
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
MAX_RAW_REFERENCE_LEN = 120


def lock_bank_accounts(names: Iterable[str] | None = None) -> list[str]:
	"""Lock Bank Account header rows in ascending name order (`L11a`)."""
	if names is None:
		return list(
			frappe.db.get_values(
				"Bank Account",
				filters={},
				fieldname="name",
				order_by="name asc",
				for_update=True,
				pluck=True,
			)
			or ()
		)
	unique_names = sorted({str(name).strip() for name in names if name and str(name).strip()})
	if not unique_names:
		return []
	return list(
		frappe.db.get_values(
			"Bank Account",
			filters={"name": ("in", unique_names)},
			fieldname="name",
			order_by="name asc",
			for_update=True,
			pluck=True,
		)
		or ()
	)


def clean_bank_statement_reference(raw_ref: str | None) -> str:
	"""Normalize a bank statement reference using NFKC, collapsed whitespace, and casefold-upper.

	Preserves leading zeros and rejects empty, control-character, or over-length inputs.
	"""
	if raw_ref is None:
		frappe.throw(_("Bank reference is required."))
	raw_str = str(raw_ref)
	if _CONTROL_CHAR_RE.search(raw_str):
		frappe.throw(_("Bank reference contains invalid control characters."))
	normalized = unicodedata.normalize("NFKC", raw_str)
	collapsed = " ".join(normalized.split()).casefold().upper()
	if not collapsed:
		frappe.throw(_("Bank reference is required."))
	if len(collapsed) > MAX_RAW_REFERENCE_LEN:
		frappe.throw(
			_("Bank reference cannot exceed {0} characters after normalization.").format(
				MAX_RAW_REFERENCE_LEN
			)
		)
	return collapsed


def normalize_bank_statement_reference(bank_account: str, raw_ref: str | None) -> str:
	"""Return a collision-free length-prefixed canonical key for `(bank_account, raw_ref)`."""
	ba = (bank_account or "").strip()
	if not ba:
		frappe.throw(_("Bank Account is required to normalize a bank statement reference."))
	norm_ref = clean_bank_statement_reference(raw_ref)
	return f"{len(ba)}:{ba}|{norm_ref}"


def _bank_identity(bank, number):
	# Keep account numbers textual and case-sensitive, independently of the site collation.
	bank = unicodedata.normalize("NFC", " ".join(bank.split()).casefold())
	number = " ".join(number.split())
	return hashlib.sha256(json.dumps([bank, number]).encode()).hexdigest()


def synchronize_bank_identities():
	"""Backfill only the derived key. Fail before writing if existing identities conflict."""
	accounts = frappe.db.get_values(
		"Bank Account",
		{},
		["name", "bank_name", "account_number", "identity_key"],
		order_by="name",
		as_dict=True,
		for_update=True,
	)
	seen = {}
	pending = {}
	for row in accounts:
		key = _bank_identity(row.bank_name, row.account_number)
		if key in seen:
			frappe.throw(
				_(
					"Bank Accounts {0} and {1} have the same bank and account number. Review both records before migrating."
				).format(seen[key], row.name)
			)
		seen[key] = row.name
		if row.identity_key != key:
			pending[row.name] = key
	for name, key in pending.items():
		frappe.db.set_value("Bank Account", name, "identity_key", key, update_modified=False)


class BankAccount(Document):
	"""Institutional bank account autonomous of Treasury enablement."""

	def get_valid_dict(self, *args, **kwargs):
		values = super().get_valid_dict(*args, **kwargs)
		values.pop("ledger_head", None)
		return values

	def before_rename(self, *args, **kwargs):
		block_document_rename(self)

	def validate(self) -> None:
		self.account_name = " ".join((self.account_name or "").split())
		self.bank_name = " ".join((self.bank_name or "").split())
		self.account_number = " ".join((self.account_number or "").split())
		if not self.account_name:
			frappe.throw(_("Account Name is required."))
		if not self.bank_name:
			frappe.throw(_("Bank Name is required."))
		if not self.account_number:
			frappe.throw(_("Account Number is required."))
		if self.account_type not in ALLOWED_BANK_ACCOUNT_TYPES:
			frappe.throw(_("Account Type must be Checking or Savings."))

		self.identity_key = _bank_identity(self.bank_name, self.account_number)
		existing = frappe.db.get_value("Bank Account", {"identity_key": self.identity_key})
		if existing and (self.is_new() or existing != self.name):
			frappe.throw(
				_("This bank and account number are already registered."), frappe.UniqueValidationError
			)

		inst_currency = get_institutional_currency()
		if self.is_new():
			self.currency = inst_currency
		else:
			self._validate_identity_immutability(
				self.bank_name,
				self.account_number,
				self.currency or inst_currency,
			)
			if not cint(self.enabled):
				self._assert_can_disable()

	def db_insert(self, *args, **kwargs):
		self.identity_key = _bank_identity(self.bank_name, self.account_number)
		return super().db_insert(*args, **kwargs)

	def db_update(self):
		self.identity_key = _bank_identity(self.bank_name, self.account_number)
		self._validate_identity_immutability(self.bank_name, self.account_number, self.currency)
		if not cint(self.enabled):
			self._assert_can_disable()
		return super().db_update()

	def db_set(self, fieldname, value=None, *args, **kwargs):
		values = fieldname if isinstance(fieldname, dict) else {fieldname: value}
		if "identity_key" in values:
			raise frappe.PermissionError
		if "ledger_head" in values and self.flags.get("_ledger_head_auth") is not _LEDGER_HEAD_AUTH:
			frappe.throw(
				_("The Treasury ledger head is maintained by Treasury operations."),
				frappe.PermissionError,
			)
		if any(k in values for k in ("bank_name", "account_number", "currency")):
			self._validate_identity_immutability(
				values.get("bank_name", self.bank_name),
				values.get("account_number", self.account_number),
				values.get("currency", self.currency),
			)
		if "enabled" in values and not cint(values["enabled"]):
			lock_bank_accounts([self.name])
			self._assert_can_disable()
		return super().db_set(fieldname, value, *args, **kwargs)

	def _validate_identity_immutability(
		self,
		requested_bank: str | None,
		requested_number: str | None,
		requested_currency: str | None,
	) -> None:
		previous = frappe.db.get_value(
			"Bank Account",
			self.name,
			["bank_name", "account_number", "currency"],
			as_dict=True,
			for_update=True,
		)
		if not previous:
			frappe.throw(_("Bank Account {0} does not exist.").format(self.name))
		if " ".join((requested_bank or "").split()) != " ".join((previous.bank_name or "").split()):
			frappe.throw(_("Bank Name cannot be modified after the Bank Account is created."))
		if " ".join((requested_number or "").split()) != " ".join((previous.account_number or "").split()):
			frappe.throw(_("Account Number cannot be modified after the Bank Account is created."))
		if (requested_currency or "") != (previous.currency or ""):
			frappe.throw(_("Currency cannot be modified after the Bank Account is created."))

	def _assert_can_disable(self) -> None:
		# Veto hooks owned by Treasury/Collections participants (e.g. TLE reserves, TRI open items, BD/PT).
		self.run_method("validate_disable")

	def on_trash(self) -> None:
		lock_bank_accounts([self.name])


def get_authorized_bank_account(
	account_name: str,
	*,
	user: str | None = None,
	ptype: str = "read",
	for_update: bool = False,
	require_enabled: bool = True,
) -> dict:
	"""Lock (optional) and verify Bank Account status and native Frappe DocPerm / User Permissions."""
	clean_name = (account_name or "").strip()
	if not clean_name:
		frappe.throw(_("Bank Account is required."))
	if for_update:
		lock_bank_accounts([clean_name])
	row = frappe.db.get_value(
		"Bank Account",
		clean_name,
		["name", "account_name", "bank_name", "account_number", "account_type", "currency", "enabled"],
		as_dict=True,
		for_update=for_update,
	)
	if not row:
		frappe.throw(_("Bank Account {0} does not exist.").format(clean_name))
	frappe.has_permission("Bank Account", ptype, doc=clean_name, user=user, throw=True)
	if require_enabled and not cint(row["enabled"]):
		frappe.throw(_("Bank Account {0} is disabled.").format(clean_name))
	return row


assert_authorized_bank_account = get_authorized_bank_account


def advance_ledger_head(
	account_name: str,
	expected_prev_head: str | None,
	new_head: str,
) -> None:
	"""Owner CAS operation advancing Bank Account.ledger_head under L11a row lock."""
	clean_acc = (account_name or "").strip()
	clean_entry = (new_head or "").strip()
	clean_prev = (expected_prev_head or "").strip()
	if not clean_acc or not clean_entry:
		frappe.throw(_("Bank Account and Treasury Ledger Entry are required."))
	lock_bank_accounts([clean_acc])
	current = (frappe.db.get_value("Bank Account", clean_acc, "ledger_head", for_update=True) or "").strip()
	if current == clean_entry:
		return
	frappe.db.sql(
		"""
		UPDATE `tabBank Account`
		SET ledger_head = %s
		WHERE name = %s
		  AND COALESCE(ledger_head, '') = %s
		""",
		(clean_entry, clean_acc, clean_prev),
	)
	if cint(frappe.db.sql("SELECT ROW_COUNT()")[0][0]) != 1:
		frappe.throw(
			_("Bank Account {0} ledger head changed concurrently (expected '{1}', found '{2}').").format(
				clean_acc, clean_prev or _("None"), current or _("None")
			)
		)


def get_enabled_bank_account_names() -> list[str]:
	"""Return enabled Bank Account names in ascending order under shared lock."""
	return [
		row[0]
		for row in frappe.db.sql(
			"SELECT name FROM `tabBank Account` WHERE enabled = 1 ORDER BY name ASC LOCK IN SHARE MODE"
		)
	]

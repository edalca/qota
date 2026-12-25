# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Treasury-managed institutional Main Cash accounts governed by native Frappe permissions."""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.common.money import to_decimal
from qota.common.transactions import block_document_rename
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import (
	get_active_enablement_cycle,
)

ALLOWED_ACCOUNT_TYPES: tuple[str, ...] = ("Main Cash",)
_LEDGER_HEAD_AUTH = object()


def lock_treasury_accounts(names: Iterable[str] | None = None) -> list[str]:
	"""Lock Treasury Account header rows in ascending name order (`L12`)."""
	if names is None:
		return list(
			frappe.db.get_values(
				"Treasury Account",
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
			"Treasury Account",
			filters={"name": ("in", unique_names)},
			fieldname="name",
			order_by="name asc",
			for_update=True,
			pluck=True,
		)
		or ()
	)


class TreasuryAccount(Document):
	def get_valid_dict(self, *args, **kwargs):
		values = super().get_valid_dict(*args, **kwargs)
		# Only the ledger writer maintains this transactionally derived state.
		values.pop("ledger_head", None)
		return values

	def db_insert(self, *args, **kwargs):
		if self.account_type not in ALLOWED_ACCOUNT_TYPES:
			frappe.throw(_("Treasury Account supports only Main Cash. Use Bank Account for institutional bank accounts."))
		return super().db_insert(*args, **kwargs)

	def before_rename(self, *args, **kwargs):
		block_document_rename(self)

	def validate(self) -> None:
		self.account_name = (self.account_name or "").strip()
		if not self.account_name:
			frappe.throw(_("Account Name is required."))
		if self.account_type not in ALLOWED_ACCOUNT_TYPES:
			frappe.throw(_("Treasury Account supports only Main Cash. Use Bank Account for institutional bank accounts."))

		self._validate_fund_advance_policy()

	def _validate_fund_advance_policy(self) -> None:
		limit = Decimal(str(self.fund_advance_limit or 0))
		if not limit.is_finite() or limit < 0:
			frappe.throw(_("The outstanding fund advance limit must be zero or greater."))
		if self.account_type != "Main Cash":
			if cint(self.allow_fund_advances) or cint(self.allow_multiple_pending_fund_advances) or limit:
				frappe.throw(_("Fund advance policies apply only to cash origins."))
			return
		cycle = get_active_enablement_cycle()
		quantum = Decimal(1).scaleb(-cint(cycle.currency_precision)) if cycle else get_currency_quantum()[0]
		self.fund_advance_limit = float(to_decimal(limit, quantum))
		if cint(self.allow_fund_advances) and Decimal(str(self.fund_advance_limit)) <= 0:
			frappe.throw(_("Set a positive outstanding limit to allow fund advances."))

	def db_update(self):
		self._validate_account_type_immutability(self.account_type)
		if not cint(self.enabled):
			self._assert_can_disable()
		return super().db_update()

	def db_set(self, fieldname, value=None, *args, **kwargs):
		values = fieldname if isinstance(fieldname, dict) else {fieldname: value}
		if "ledger_head" in values and self.flags.get("_ledger_head_auth") is not _LEDGER_HEAD_AUTH:
			frappe.throw(
				_("The Treasury ledger head is maintained by Treasury operations."),
				frappe.PermissionError,
			)
		if "account_type" in values:
			self._validate_account_type_immutability(values["account_type"])
		if "enabled" in values and not cint(values["enabled"]):
			lock_treasury_accounts([self.name])
			self._assert_can_disable()
		return super().db_set(fieldname, value, *args, **kwargs)

	def _validate_account_type_immutability(self, requested_type: str) -> None:
		previous = frappe.db.get_value(
			"Treasury Account", self.name, ["account_type"], as_dict=True, for_update=True
		)
		if not previous:
			frappe.throw(_("Treasury Account {0} does not exist.").format(self.name))
		if requested_type != previous.account_type:
			frappe.throw(_("Account Type cannot be changed after the Treasury Account is created."))

	def _assert_can_disable(self) -> None:
		# Veto hooks owned by Treasury Reconciliation Item and Treasury Ledger Entry (zero TA -> TLE import).
		self.run_method("validate_disable")

	def on_trash(self) -> None:
		lock_treasury_accounts([self.name])
		for ref_doctype, query in (
			(
				"Treasury Opening Balance",
				"SELECT name FROM `tabTreasury Opening Balance` WHERE target_type = 'Treasury Account' AND target_name = %s LIMIT 1 LOCK IN SHARE MODE",
			),
			(
				"Treasury Ledger Entry",
				"SELECT name FROM `tabTreasury Ledger Entry` WHERE container_type = 'Treasury Account' AND container_name = %s LIMIT 1 LOCK IN SHARE MODE",
			),
			(
				"Treasury Reconciliation Item",
				"SELECT name FROM `tabTreasury Reconciliation Item` WHERE container_type = 'Treasury Account' AND container_name = %s LIMIT 1 LOCK IN SHARE MODE",
			),
			(
				"Income Receipt",
				"SELECT name FROM `tabIncome Receipt` WHERE treasury_account = %s LIMIT 1 LOCK IN SHARE MODE",
			),
			(
				"Expense Receipt",
				"SELECT name FROM `tabExpense Receipt` WHERE treasury_account = %s LIMIT 1 LOCK IN SHARE MODE",
			),
		):
			if frappe.db.exists("DocType", ref_doctype):
				rows = frappe.db.sql(query, (self.name,))
				if rows:
					frappe.throw(
						_(
							"Cannot delete Treasury Account {0} because it is referenced by {1} {2}."
						).format(self.name, _(ref_doctype), rows[0][0])
					)


def get_authorized_treasury_account(
	account_name: str,
	*,
	user: str | None = None,
	ptype: str = "read",
	for_update: bool = False,
	require_enabled: bool = True,
	expected_account_types: tuple[str, ...] | None = None,
) -> dict:
	"""Lock (optional) and verify Treasury Account status and native Frappe permissions / User Permissions."""
	account_name = (account_name or "").strip()
	if not account_name:
		frappe.throw(_("Treasury Account is required."))
	if for_update:
		lock_treasury_accounts([account_name])
	row = frappe.db.get_value(
		"Treasury Account",
		account_name,
		["name", "account_name", "account_type", "enabled"],
		as_dict=True,
		for_update=for_update,
	)
	if not row:
		frappe.throw(_("Treasury Account {0} does not exist.").format(account_name))
	frappe.has_permission("Treasury Account", ptype, doc=account_name, user=user, throw=True)
	if require_enabled and not cint(row["enabled"]):
		frappe.throw(_("Treasury Account {0} is disabled.").format(account_name))
	if expected_account_types and row["account_type"] not in expected_account_types:
		frappe.throw(
			_("Treasury Account {0} ({1}) is not allowed for this operation.").format(
				account_name, row["account_type"]
			)
		)
	return row


def advance_ledger_head(
	account_name: str,
	expected_prev_head: str | None,
	new_head: str,
) -> None:
	"""Owner CAS operation advancing Treasury Account.ledger_head under L13 row lock."""
	clean_acc = (account_name or "").strip()
	clean_entry = (new_head or "").strip()
	clean_prev = (expected_prev_head or "").strip()
	if not clean_acc or not clean_entry:
		frappe.throw(_("Treasury Account and Treasury Ledger Entry are required."))
	lock_treasury_accounts([clean_acc])
	current = (frappe.db.get_value("Treasury Account", clean_acc, "ledger_head", for_update=True) or "").strip()
	if current == clean_entry:
		return
	frappe.db.sql(
		"""
		UPDATE `tabTreasury Account`
		SET ledger_head = %s
		WHERE name = %s
		  AND COALESCE(ledger_head, '') = %s
		""",
		(clean_entry, clean_acc, clean_prev),
	)
	if cint(frappe.db.sql("SELECT ROW_COUNT()")[0][0]) != 1:
		frappe.throw(
			_("Treasury Account {0} ledger head changed concurrently (expected '{1}', found '{2}').").format(
				clean_acc, clean_prev or _("None"), current or _("None")
			)
		)


def get_enabled_treasury_account_names() -> list[str]:
	"""Return enabled Treasury Account names in ascending order under shared lock."""
	return [
		row[0]
		for row in frappe.db.sql(
			"SELECT name FROM `tabTreasury Account` WHERE enabled = 1 ORDER BY name ASC LOCK IN SHARE MODE"
		)
	]

# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Treasury-managed Main Cash and Bank accounts governed by native Frappe permissions."""

from __future__ import annotations

from collections.abc import Iterable

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import (
	lock_active_enablement_cycle,
)
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import get_container_balances
from qota.treasury.fund_advance_policy import validate_fund_advance_policy

ALLOWED_ACCOUNT_TYPES: tuple[str, ...] = ("Main Cash", "Bank")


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
			frappe.throw(_("Account Type must be Main Cash or Bank."))
		return super().db_insert(*args, **kwargs)

	def validate(self) -> None:
		self.account_name = (self.account_name or "").strip()
		if not self.account_name:
			frappe.throw(_("Account Name is required."))
		if self.account_type not in ALLOWED_ACCOUNT_TYPES:
			frappe.throw(_("Account Type must be Main Cash or Bank."))

		validate_fund_advance_policy(self)

		self.bank_name = (self.bank_name or "").strip()
		self.account_reference = (self.account_reference or "").strip()
		if self.account_type == "Bank" and not self.bank_name:
			frappe.throw(_("Bank Name is required for Bank accounts."))

	def db_update(self):
		self._validate_account_type_immutability(self.account_type)
		if not cint(self.enabled):
			self._assert_can_disable()
		return super().db_update()

	def db_set(self, fieldname, value=None, *args, **kwargs):
		values = fieldname if isinstance(fieldname, dict) else {fieldname: value}
		if "ledger_head" in values:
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
		pending = frappe.db.sql(
			"""
			SELECT name
			FROM `tabTreasury Reconciliation Item`
			WHERE container_type = 'Treasury Account'
				AND container_name = %s
				AND (status IN ('Open', 'Partially Resolved') OR pending_amount > 0)
			LIMIT 1 LOCK IN SHARE MODE
			""",
			(self.name,),
		)
		if pending:
			frappe.throw(
				_(
					"Cannot disable Treasury Account {0} while reconciliation item {1} is pending."
				).format(self.name, pending[0][0])
			)
		active_cycle = lock_active_enablement_cycle("SHARE")
		if active_cycle and get_container_balances(
			"Treasury Account", self.name, active_cycle.name, for_update=True
		)["encumbered_balance"] > 0:
			frappe.throw(
				_("Cannot disable Treasury Account {0} while active reserves exist in the current cycle.").format(
					self.name
				)
			)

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
			(
				"Payment Receipt Payment",
				"SELECT parent FROM `tabPayment Receipt Payment` WHERE destination_account = %s LIMIT 1 LOCK IN SHARE MODE",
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

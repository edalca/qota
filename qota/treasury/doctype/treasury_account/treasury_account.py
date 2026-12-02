# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Treasury-managed Main Cash and Bank accounts with per-user capability matrices."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import get_container_balances
from qota.treasury.locks import lock_active_enablement_cycle, lock_treasury_accounts
from qota.treasury.naming import next_treasury_document_name
from qota.treasury.permissions import (
	ACTIVE_ACCOUNT_CAPABILITIES,
	ALL_ACCOUNT_CAPABILITIES,
	assert_account_capability,
)

ALLOWED_ACCOUNT_TYPES: tuple[str, ...] = ("Main Cash", "Bank")
_INACTIVE_CAPABILITIES: tuple[str, ...] = tuple(
	cap for cap in ALL_ACCOUNT_CAPABILITIES if cap not in ACTIVE_ACCOUNT_CAPABILITIES
)


class TreasuryAccount(Document):
	def get_valid_dict(self, *args, **kwargs):
		values = super().get_valid_dict(*args, **kwargs)
		# Only the ledger writer maintains this transactionally derived state.
		values.pop("ledger_head", None)
		return values

	def autoname(self) -> None:
		self.name = next_treasury_document_name(self)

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

		self.bank_name = (self.bank_name or "").strip()
		self.account_reference = (self.account_reference or "").strip()
		if self.account_type == "Bank" and not self.bank_name:
			frappe.throw(_("Bank Name is required for Bank accounts."))

		self._validate_account_permissions()


	def db_update(self):
		self._validate_account_type_immutability(self.account_type)
		if not cint(self.enabled):
			self._assert_can_disable()
		return super().db_update()

	def db_set(self, fieldname, value=None, *args, **kwargs):
		values = fieldname if isinstance(fieldname, dict) else {fieldname: value}
		if "ledger_head" in values:
			frappe.throw(_("The Treasury ledger head is maintained by Treasury operations."), frappe.PermissionError)
		if "account_type" in values:
			self._validate_account_type_immutability(values["account_type"])
		if "enabled" in values and not cint(values["enabled"]):
			lock_treasury_accounts([self.name])
			self._assert_can_disable()
		return super().db_set(fieldname, value, *args, **kwargs)

	def _validate_account_permissions(self) -> None:
		seen_users: set[str] = set()
		for idx, row in enumerate(self.account_permissions or [], start=1):
			user = (row.user or "").strip()
			if not user or user == "Guest":
				frappe.throw(_("Row {0}: A valid authenticated User is required.").format(idx))
			if user in seen_users:
				frappe.throw(_("Row {0}: Duplicate permission entry for User {1}.").format(idx, user))
			seen_users.add(user)

			user_row = frappe.db.get_value("User", user, ["name", "enabled"], as_dict=True)
			if not user_row:
				frappe.throw(_("Row {0}: User {1} does not exist.").format(idx, user))

			for cap in _INACTIVE_CAPABILITIES:
				if cint(row.get(cap)):
					frappe.throw(
						_("Row {0}: Treasury account capability {1} is not active and cannot be enabled.").format(
							idx, cap
						)
					)

			if cint(row.can_initialize_balance):
				row.can_view = 1

			if cint(self.enabled) and (cint(row.can_view) or cint(row.can_initialize_balance)):
				if not cint(user_row["enabled"]):
					frappe.throw(
						_("Row {0}: Cannot grant active Treasury Account permissions to disabled User {1}.").format(
							idx, user
						)
					)

	def _validate_account_type_immutability(self, requested_type: str) -> None:
		previous = frappe.db.get_value("Treasury Account", self.name, ["account_type"], as_dict=True, for_update=True)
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
		if frappe.db.exists("DocType", "Treasury Opening Balance"):
			rows = frappe.db.sql(
				"""
				SELECT name
				FROM `tabTreasury Opening Balance`
				WHERE target_type = 'Treasury Account' AND target_name = %s
				LIMIT 1 LOCK IN SHARE MODE
				""",
				(self.name,),
			)
			if rows:
				frappe.throw(
					_(
						"Cannot delete Treasury Account {0} because it is referenced by Treasury Opening Balance {1}."
					).format(self.name, rows[0][0])
				)
		if frappe.db.exists("DocType", "Treasury Ledger Entry"):
			rows = frappe.db.sql(
				"""
				SELECT name
				FROM `tabTreasury Ledger Entry`
				WHERE container_type = 'Treasury Account' AND container_name = %s
				LIMIT 1 LOCK IN SHARE MODE
				""",
				(self.name,),
			)
			if rows:
				frappe.throw(
					_(
						"Cannot delete Treasury Account {0} because it is referenced by Treasury Ledger Entry {1}."
					).format(self.name, rows[0][0])
				)
		if frappe.db.exists("DocType", "Treasury Reconciliation Item"):
			rows = frappe.db.sql(
				"""
				SELECT name
				FROM `tabTreasury Reconciliation Item`
				WHERE container_type = 'Treasury Account' AND container_name = %s
				LIMIT 1 LOCK IN SHARE MODE
				""",
				(self.name,),
			)
			if rows:
				frappe.throw(
					_(
						"Cannot delete Treasury Account {0} because it is referenced by Treasury Reconciliation Item {1}."
					).format(self.name, rows[0][0])
				)


def assert_account_permission(
	account_name: str,
	capability: str,
	user: str | None = None,
	for_update: bool = False,
	require_enabled: bool = True,
) -> dict:
	"""Lock (optional) and verify Treasury Account status and explicit per-user capability."""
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
	if require_enabled and not cint(row["enabled"]):
		frappe.throw(_("Treasury Account {0} is disabled.").format(account_name))
	assert_account_capability(account_name, capability, user=user, for_update=for_update)
	return row

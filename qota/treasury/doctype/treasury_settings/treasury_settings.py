# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Single configuration and transactional enablement lifecycle coordinator for Treasury."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

import frappe
from qota.common.transactions import authorized_execution_plan
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from qota.billing.doctype.billing_settings.billing_settings import (
	get_currency_quantum,
	get_global_currency_current,
	get_settings_value_current,
	validate_institutional_currency_coherence,
)
from qota.collections.doctype.bank_account.bank_account import (
	get_enabled_bank_account_names,
	lock_bank_accounts,
)
from qota.collections.doctype.collection_point.collection_point import (
	has_operational_collection_point_ready,
	lock_collection_points,
)
from qota.collections.doctype.collection_user.collection_user import lock_collection_users
from qota.common.transactions import (
	ExecutionSeal,
	block_single_deletion,
	verify_mandatory_participants,
)
from qota.treasury.doctype.currency_denomination.currency_denomination import (
	assert_active_denominations_configured,
)
from qota.treasury.doctype.treasury_account.treasury_account import (
	get_enabled_treasury_account_names,
	lock_treasury_accounts,
)
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import (
	close_enablement_cycle,
	get_active_enablement_cycle,
	lock_active_enablement_cycle,
	lock_enablement_transition,
	open_enablement_cycle,
)

ALLOWED_CASH_COUNT_MODES: tuple[str, ...] = ("Total Amount", "By Denomination")
_TRANSITION_PARTICIPANTS: tuple[str, ...] = (
	"Income Receipt",
	"Bank Deposit",
	"Bank Deposit Refund",
	"Payment Receipt",
	"Advance Operation",
	"Cash Session",
	"Treasury Reconciliation Item",
	"Treasury Reconciliation Operation",
	"Treasury Account Reconciliation",
	"Fund Advance",
	"Expense Receipt",
	"Fund Settlement",
	"Treasury Transfer",
	"Treasury Ledger Entry",
)


class TreasurySettings(Document):
	_execution_issuer = object()

	def _save(self, *args, **kwargs):
		from qota.common.transactions import isolated_savepoint

		with isolated_savepoint("treasury_settings_transition"):
			self._saving_settings = self._execution_issuer
			try:
				return super()._save(*args, **kwargs)
			finally:
				self._saving_settings = None

	def load_from_db(self):
		if self.flags.for_update:
			lock_enablement_transition()
			lock_active_enablement_cycle(mode="UPDATE")
		return super().load_from_db()

	def check_if_latest(self):
		# Canonical order: L0 (transition) -> L0c (active cycle) -> L8..L13 (catalogs/sessions) -> L18 (Singleton).
		lock_enablement_transition()
		lock_active_enablement_cycle(mode="UPDATE")
		if cint(self.enable_treasury):
			if not self.current_enablement_cycle:
				lock_collection_users(None)
				lock_collection_points(None)
				lock_bank_accounts(None)
				lock_treasury_accounts(None)
		else:
			self._acquire_deactivation_locks()
		return super().check_if_latest()

	def validate(self) -> None:
		# Enforce native DocPerm / Custom DocPerm write authorization unconditionally,
		# even if an internal caller set flags.ignore_permissions.
		if not frappe.has_permission("Treasury Settings", "write", doc=self):
			frappe.throw(
				_("You do not have permission to modify Treasury Settings."),
				frappe.PermissionError,
			)

		if self.cash_count_mode not in ALLOWED_CASH_COUNT_MODES:
			frappe.throw(_("Cash Count Mode must be Total Amount or By Denomination."))

		want_enabled = bool(cint(self.enable_treasury))
		reason = (self.status_change_reason or "").strip() or None

		if not want_enabled:
			self._handle_disabled_state(reason)
		else:
			self._handle_enabled_state(reason)

	def _handle_disabled_state(self, reason: str | None) -> None:
		lock_enablement_transition()
		active_cycle = lock_active_enablement_cycle(mode="UPDATE")
		if active_cycle:
			if (self.current_enablement_cycle or "").strip() != active_cycle["name"]:
				frappe.throw(
					_(
						"Treasury was enabled concurrently in cycle {0}. Reload Treasury Settings before saving."
					).format(active_cycle["name"])
				)
			self._acquire_deactivation_locks()
			self._validate_transition(active_cycle["name"])
			if getattr(self, "_saving_settings", None) is not self._execution_issuer:
				raise frappe.PermissionError
			with authorized_execution_plan(
				self, issuer=TreasurySettings._execution_issuer, operation="treasury_settings", action="close", payload=(active_cycle["name"], reason),
			):
				close_enablement_cycle(active_cycle["name"], reason=reason, settings=self)
		elif (self.current_enablement_cycle or "").strip():
			frappe.throw(
				_("Treasury was already disabled concurrently. Reload Treasury Settings before saving.")
			)
		self.current_enablement_cycle = None
		self.status_change_reason = None

	def _handle_enabled_state(self, reason: str | None) -> None:
		lock_enablement_transition()
		active_cycle = lock_active_enablement_cycle(mode="UPDATE")

		inst_currency = validate_institutional_currency_coherence(current=True)
		precision = (
			cint(active_cycle["currency_precision"])
			if active_cycle
			else get_currency_quantum(inst_currency, current=True)[1]
		)
		if self.cash_count_mode == "By Denomination":
			assert_active_denominations_configured(inst_currency, precision)

		if active_cycle is None:
			if self.current_enablement_cycle:
				frappe.throw(_("Treasury was already disabled concurrently. Reload Treasury Settings before saving."))
			self._validate_transition(None)
			self._assert_operational_unit_ready()
			if getattr(self, "_saving_settings", None) is not self._execution_issuer:
				raise frappe.PermissionError
			with authorized_execution_plan(
				self, issuer=TreasurySettings._execution_issuer, operation="treasury_settings", action="open", payload=(inst_currency, precision, reason),
			):
				new_cycle = open_enablement_cycle(inst_currency, precision, reason=reason, settings=self)
			self.current_enablement_cycle = new_cycle.name
			self.status_change_reason = None
			return

		if (self.current_enablement_cycle or "").strip() != active_cycle["name"]:
			frappe.throw(
				_(
					"Treasury was already enabled concurrently in cycle {0}. Reload Treasury Settings before saving."
				).format(active_cycle["name"])
			)
		if active_cycle["currency"] != inst_currency:
			frappe.throw(
				_(
					"Institutional currency ({0}) does not match active Treasury Enablement Cycle {1} ({2})."
				).format(inst_currency, active_cycle["name"], active_cycle["currency"])
			)
		self.current_enablement_cycle = active_cycle["name"]

	def _acquire_deactivation_locks(self) -> None:
		# After L0 and L0c, acquire L8 -> L9 -> L10 (via owner hook) -> L11a -> L13.
		lock_collection_users(None)
		lock_collection_points(None)
		self.run_method("before_deactivation_account_locks")
		lock_bank_accounts(None)
		lock_treasury_accounts(None)

	def _validate_transition(self, active_cycle_name: str | None) -> None:
		seal = ExecutionSeal(
			doctype=self.doctype,
			name=self.doctype,
			action="disable_treasury" if active_cycle_name else "enable_treasury",
			version=str(self.modified or ""),
		)
		self.run_method(
			"validate_treasury_transition",
			active_cycle_name=active_cycle_name,
			seal=seal,
		)
		ok, blockers = verify_mandatory_participants(seal, _TRANSITION_PARTICIPANTS)
		if not ok:
			title = _("Cannot disable Treasury") if active_cycle_name else _("Cannot enable Treasury")
			frappe.throw(
				[blocker["message"] for blocker in blockers] + [_("Resolve pending operations before continuing.")],
				title=title, as_list=True,
			)

	def _assert_operational_unit_ready(self) -> None:
		enabled_accounts = get_enabled_treasury_account_names()
		enabled_banks = get_enabled_bank_account_names()
		if enabled_accounts or enabled_banks:
			candidate_users = [
				row[0]
				for row in frappe.db.sql(
					"""
					SELECT name
					FROM `tabUser`
					WHERE enabled = 1 AND name NOT IN ('Guest')
					ORDER BY name ASC
					"""
				)
			]
			for ta_name in enabled_accounts:
				if any(
					frappe.has_permission("Treasury Opening Balance", "create", user=u)
					and frappe.has_permission("Treasury Account", "read", doc=ta_name, user=u)
					for u in candidate_users
				):
					return
			for ba_name in enabled_banks:
				if any(
					frappe.has_permission("Treasury Opening Balance", "create", user=u)
					and frappe.has_permission("Bank Account", "read", doc=ba_name, user=u)
					for u in candidate_users
				):
					return

		if has_operational_collection_point_ready():
			return

		frappe.throw(
			_(
				"Before enabling Treasury, configure at least one enabled Treasury Account or Bank Account accessible to an authorized user, or one enabled Collection Point with an enabled Collection User."
			)
		)

	def on_trash(self):
		block_single_deletion(self)


def is_treasury_enabled(*, for_financial_operation: bool = False) -> bool:
	"""Read the current setting under a shared transition lock for financial decisions."""
	if for_financial_operation:
		lock_enablement_transition(shared=True)
		# The setting and active cycle change together under the exclusive transition lock.
		return bool(cint(get_settings_value_current("Treasury Settings", "enable_treasury")))
	if not cint(frappe.db.get_single_value("Treasury Settings", "enable_treasury") or 0):
		return False
	return get_active_enablement_cycle(lock_mode=None) is not None


def assert_treasury_enabled(lock_mode: Literal["SHARE", "UPDATE"] = "SHARE") -> dict:
	"""Lock and return the Active Treasury Enablement Cycle, or throw when Treasury is disabled."""
	lock_enablement_transition(shared=True)
	active_cycle = lock_active_enablement_cycle(mode=lock_mode)
	if not active_cycle or not cint(
		get_settings_value_current("Treasury Settings", "enable_treasury")
	):
		frappe.throw(_("Treasury is not enabled. Enable Treasury in Treasury Settings first."))
	return active_cycle


def get_cash_count_mode(*, current: bool = False) -> str:
	"""Return the configured Cash Count Mode from Treasury Settings."""
	mode = (
		get_settings_value_current("Treasury Settings", "cash_count_mode")
		if current
		else frappe.db.get_single_value("Treasury Settings", "cash_count_mode")
	)
	mode = (mode or "").strip()
	return mode if mode in ALLOWED_CASH_COUNT_MODES else "Total Amount"


class InstitutionalCurrencySettings:
	"""Acquire the transition lock before Frappe locks the existing Singleton."""

	def check_if_latest(self):
		if frappe.db.table_exists("Treasury Enablement Cycle"):
			lock_enablement_transition()
			lock_active_enablement_cycle(mode="UPDATE")
		return super().check_if_latest()


def assert_active_cycle_currency(active_cycle: dict) -> None:
	currency = validate_institutional_currency_coherence(current=True)
	if active_cycle["currency"] != currency:
		frappe.throw(
			_(
				"Institutional currency ({0}) does not match active Treasury Enablement Cycle {1} ({2})."
			).format(currency, active_cycle["name"], active_cycle["currency"])
		)


def validate_currency_configuration_change(doc, method=None) -> None:
	"""Serialize active Treasury Enablement Cycle currency check with configuration saves."""
	if not frappe.db.table_exists("Treasury Enablement Cycle"):
		return

	lock_enablement_transition()
	active = lock_active_enablement_cycle(mode="UPDATE")
	candidate_currency = doc.currency if doc.doctype == "System Settings" else doc.default_currency
	currency = validate_institutional_currency_coherence(
		candidate_doctype=doc.doctype,
		candidate_currency=candidate_currency,
		current=True,
	)
	if active and currency != active["currency"]:
		frappe.throw(
			_(
				"Institutional currency ({0}) does not match active Treasury Enablement Cycle {1} ({2})."
			).format(currency, active["name"], active["currency"])
		)

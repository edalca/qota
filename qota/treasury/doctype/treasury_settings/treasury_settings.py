# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Single configuration and transactional enablement lifecycle coordinator for Treasury."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from qota.common.money import (
	get_currency_quantum,
	get_global_currency_current,
	get_settings_value_current,
	validate_institutional_currency_coherence,
)
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import (
	close_enablement_cycle,
	get_active_enablement_cycle,
	open_enablement_cycle,
)
from qota.treasury.locks import (
	lock_active_enablement_cycle,
	lock_cash_sessions,
	lock_collection_points,
	lock_collection_users,
	lock_enablement_coordinator,
	lock_reconciliation_items,
	lock_treasury_accounts,
)
from qota.treasury.permissions import is_treasury_supervisor

ALLOWED_CASH_COUNT_MODES: tuple[str, ...] = ("Total Amount", "By Denomination")


class TreasurySettings(Document):
	def check_if_latest(self):
		# Frappe locks the previous Singleton document before running validate.
		if cint(self.enable_treasury):
			if not self.current_enablement_cycle:
				# Lock the readiness catalogs before taking the cycle lock.
				lock_collection_users(None)
				lock_collection_points(None)
				lock_treasury_accounts(None)
			lock_enablement_coordinator()
		else:
			self._acquire_deactivation_locks()
		lock_active_enablement_cycle(mode="UPDATE")
		return super().check_if_latest()

	def validate(self) -> None:
		if not is_treasury_supervisor():
			frappe.throw(
				_("Only System Manager or Treasury Manager can modify Treasury Settings."),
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
		active_cycle = lock_active_enablement_cycle(mode="UPDATE")
		if active_cycle:
			if (self.current_enablement_cycle or "").strip() != active_cycle["name"]:
				frappe.throw(
					_(
						"Treasury was enabled concurrently in cycle {0}. Reload Treasury Settings before saving."
					).format(active_cycle["name"])
				)
			self._assert_can_disable_treasury(active_cycle["name"])
			close_enablement_cycle(active_cycle["name"], reason=reason)
		elif (self.current_enablement_cycle or "").strip():
			frappe.throw(
				_("Treasury was already disabled concurrently. Reload Treasury Settings before saving.")
			)
		self.current_enablement_cycle = None
		self.status_change_reason = None

	def _handle_enabled_state(self, reason: str | None) -> None:
		lock_enablement_coordinator()
		active_cycle = lock_active_enablement_cycle(mode="UPDATE")

		inst_currency = validate_institutional_currency_coherence(current=True)
		precision = (
			cint(active_cycle["currency_precision"])
			if active_cycle
			else get_currency_quantum(inst_currency, current=True)[1]
		)
		if self.cash_count_mode == "By Denomination":
			self._assert_active_denominations_exist(inst_currency, precision)

		if active_cycle is None:
			self._assert_operational_unit_ready()
			new_cycle = open_enablement_cycle(inst_currency, precision, reason=reason)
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
		# Acquire locks strictly in canonical hierarchy: L10 -> L11 -> L12 -> L14 -> L15.
		cp_names = [row[0] for row in frappe.db.sql("SELECT name FROM `tabCollection Point`")]
		lock_collection_points(cp_names)

		if frappe.db.exists("DocType", "Cash Session"):
			session_names = [
				row[0]
				for row in frappe.db.sql(
					"SELECT name FROM `tabCash Session` WHERE docstatus = 1 AND status = 'Open'"
				)
			]
			lock_cash_sessions(session_names)

		account_names = [row[0] for row in frappe.db.sql("SELECT name FROM `tabTreasury Account`")]
		lock_treasury_accounts(account_names)

		if frappe.db.exists("DocType", "Treasury Reconciliation Item"):
			item_names = [
				row[0]
				for row in frappe.db.sql(
					"""
					SELECT name
					FROM `tabTreasury Reconciliation Item`
					WHERE status IN ('Open', 'Partially Resolved') OR pending_amount > 0
					"""
				)
			]
			lock_reconciliation_items(item_names)

		lock_enablement_coordinator()

	def _assert_can_disable_treasury(self, active_cycle_name: str) -> None:
		if frappe.db.exists("DocType", "Cash Session"):
			open_sessions = frappe.db.sql(
				"""
				SELECT name
				FROM `tabCash Session`
				WHERE docstatus = 1 AND status = 'Open'
				ORDER BY name ASC
				LIMIT 1
				FOR UPDATE
				"""
			)
			if open_sessions:
				frappe.throw(
					_("Cannot disable Treasury while Cash Session {0} is Open.").format(open_sessions[0][0])
				)

		if frappe.db.exists("DocType", "Treasury Reconciliation Item"):
			pending_items = frappe.db.sql(
				"""
				SELECT name
				FROM `tabTreasury Reconciliation Item`
				WHERE status IN ('Open', 'Partially Resolved') OR pending_amount > 0
				ORDER BY name ASC
				LIMIT 1
				FOR UPDATE
				"""
			)
			if pending_items:
				frappe.throw(
					_("Cannot disable Treasury while Treasury Reconciliation Item {0} is pending.").format(
						pending_items[0][0]
					)
				)

		if frappe.db.exists("DocType", "Treasury Ledger Entry"):
			reserves = frappe.db.sql(
				"""
				SELECT
					container_type,
					container_name,
					COALESCE(SUM(verification_reserve_delta), 0) AS verif,
					COALESCE(SUM(custodial_reserve_delta), 0) AS cust,
					COALESCE(SUM(surplus_reserve_delta), 0) AS surplus,
					COALESCE(SUM(expense_hold_delta), 0) AS exp_hold
				FROM `tabTreasury Ledger Entry`
				WHERE enablement_cycle = %s
				GROUP BY container_type, container_name
				FOR UPDATE
				""",
				(active_cycle_name,),
				as_dict=True,
			)
			for row in reserves:
				if any(
					Decimal(str(row[key] or 0)) > Decimal("0")
					for key in ("verif", "cust", "surplus", "exp_hold")
				):
					frappe.throw(
						_("Cannot disable Treasury while active reserves exist on {0} {1}.").format(
							row["container_type"], row["container_name"]
						)
					)

		if frappe.db.exists("DocType", "Treasury Transfer"):
			pending_transfers = frappe.db.sql(
				"""
				SELECT name
				FROM `tabTreasury Transfer`
				WHERE docstatus = 1 AND status = 'Pending Receipt'
				LIMIT 1
				"""
			)
			if pending_transfers:
				frappe.throw(
					_("Cannot disable Treasury while Treasury Transfer {0} is Pending Receipt.").format(
						pending_transfers[0][0]
					)
				)

		if frappe.db.exists("DocType", "Fund Advance"):
			open_advances = frappe.db.sql(
				"""
				SELECT name
				FROM `tabFund Advance`
				WHERE docstatus = 1 AND pending_amount > 0
				LIMIT 1
				"""
			)
			if open_advances:
				frappe.throw(
					_("Cannot disable Treasury while Fund Advance {0} has a pending balance.").format(
						open_advances[0][0]
					)
				)

		if frappe.db.exists("DocType", "Payment Verification"):
			pending_verif = frappe.db.sql(
				"""
				SELECT name
				FROM `tabPayment Verification`
				WHERE status = 'Pending'
				LIMIT 1
				"""
			)
			if pending_verif:
				frappe.throw(
					_("Cannot disable Treasury while Payment Verification {0} is Pending.").format(
						pending_verif[0][0]
					)
				)

	def _assert_active_denominations_exist(self, currency: str, precision: int) -> None:
		rows = frappe.db.sql(
			"""
			SELECT denomination_value
			FROM `tabCurrency Denomination`
			WHERE currency = %s AND is_active = 1
			LOCK IN SHARE MODE
			""",
			(currency,),
		)
		quantum = Decimal(1).scaleb(-precision)
		if not any(Decimal(str(value)) > 0 and Decimal(str(value)) % quantum == 0 for (value,) in rows):
			frappe.throw(
				_(
					"At least one active Currency Denomination for {0} must be configured before using By Denomination mode."
				).format(currency)
			)

	def _assert_operational_unit_ready(self) -> None:
		ready_account = frappe.db.sql(
			"""
			SELECT ta.name
			FROM `tabTreasury Account` ta
			INNER JOIN `tabTreasury Account Permission` tap
				ON tap.parent = ta.name
				AND tap.parenttype = 'Treasury Account'
				AND tap.parentfield = 'account_permissions'
			INNER JOIN `tabUser` u ON u.name = tap.user
			WHERE ta.enabled = 1
				AND u.enabled = 1
				AND (tap.can_view = 1 OR tap.can_initialize_balance = 1)
			LIMIT 1 LOCK IN SHARE MODE
			"""
		)
		if ready_account:
			return

		ready_open_point = frappe.db.sql(
			"""
			SELECT cp.name
			FROM `tabCollection Point` cp
			WHERE cp.enabled = 1
				AND cp.access_mode = 'Open Access'
				AND EXISTS (
					SELECT 1
					FROM `tabCollection User` cu
					INNER JOIN `tabUser` u ON u.name = cu.user
					WHERE cu.enabled = 1 AND u.enabled = 1
					LOCK IN SHARE MODE
				)
			LIMIT 1 LOCK IN SHARE MODE
			"""
		)
		if ready_open_point:
			return

		ready_restricted_point = frappe.db.sql(
			"""
			SELECT cp.name
			FROM `tabCollection Point` cp
			INNER JOIN `tabCollection Point Assignment` cpa
				ON cpa.parent = cp.name
				AND cpa.parenttype = 'Collection Point'
				AND cpa.parentfield = 'assigned_users'
			INNER JOIN `tabCollection User` cu ON cu.name = cpa.collection_user
			INNER JOIN `tabUser` u ON u.name = cu.user
			WHERE cp.enabled = 1
				AND cp.access_mode = 'Restricted Access'
				AND cu.enabled = 1
				AND u.enabled = 1
			LIMIT 1 LOCK IN SHARE MODE
			"""
		)
		if ready_restricted_point:
			return

		frappe.throw(
			_(
				"Before enabling Treasury, configure at least one enabled Treasury Account with user permissions or one enabled Collection Point with an enabled Collection User."
			)
		)


def is_treasury_enabled() -> bool:
	"""Return True when Treasury Settings is enabled and an Active enablement cycle exists."""
	if not cint(frappe.db.get_single_value("Treasury Settings", "enable_treasury") or 0):
		return False
	return get_active_enablement_cycle(lock_mode=None) is not None


def assert_treasury_enabled(lock_mode: Literal["SHARE", "UPDATE"] = "SHARE") -> dict:
	"""Lock and return the Active Treasury Enablement Cycle, or throw when Treasury is disabled."""
	active_cycle = lock_active_enablement_cycle(mode=lock_mode)
	if not active_cycle or not cint(get_settings_value_current("Treasury Settings", "enable_treasury")):
		frappe.throw(_("Treasury is not enabled. Enable Treasury in Treasury Settings first."))
	return active_cycle


def get_cash_count_mode(*, current: bool = False) -> str:
	"""Return the configured Cash Count Mode from Treasury Settings."""
	mode = (
		get_settings_value_current("Treasury Settings", "cash_count_mode") if current
		else frappe.db.get_single_value("Treasury Settings", "cash_count_mode")
	)
	mode = (mode or "").strip()
	return mode if mode in ALLOWED_CASH_COUNT_MODES else "Total Amount"


class InstitutionalCurrencySettings:
	"""Acquire the coordinator before Frappe locks the existing Singleton."""

	def check_if_latest(self):
		if frappe.db.table_exists("Treasury Enablement Cycle"):
			lock_enablement_coordinator()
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
	"""Serialize native configuration saves with cycle activation."""
	if not frappe.db.table_exists("Treasury Enablement Cycle"):
		return

	lock_enablement_coordinator()
	active = lock_active_enablement_cycle(mode="UPDATE")
	if doc.doctype == "System Settings":
		system_currency = (doc.currency or "").strip()
		billing_currency = get_settings_value_current("Billing Settings", "default_currency")
	else:
		system_currency = get_global_currency_current()
		billing_currency = doc.default_currency
	billing_currency = (billing_currency or "").strip()

	if system_currency and billing_currency and system_currency != billing_currency:
		frappe.throw(
			_("Institutional currency mismatch between System Defaults ({0}) and Billing Settings ({1}).").format(
				system_currency, billing_currency
			)
		)
	currency = system_currency or billing_currency or "HNL"
	if active and currency != active["currency"]:
		frappe.throw(
			_(
				"Institutional currency ({0}) does not match active Treasury Enablement Cycle {1} ({2})."
			).format(currency, active["name"], active["currency"])
		)

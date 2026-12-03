# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Database integration tests for Treasury foundations, 4-layer security, sessions, and regressions."""

from __future__ import annotations

from contextlib import ExitStack
from decimal import Decimal
import json
import os
import unittest
from unittest.mock import patch
import uuid

import frappe
from frappe.client import set_value
from frappe.core.doctype.data_import.importer import Importer
from frappe.utils import get_system_timezone, today

from qota.common.money import (
	get_currency_quantum,
	get_global_currency_current,
	get_institutional_currency,
	validate_institutional_currency_coherence,
)
from qota.treasury.doctype.cash_session.cash_session import (
	close_session,
	close_session_exceptionally,
	get_and_lock_active_cash_session,
	get_cash_session_closing_context,
	get_cash_session_opening_context,
	open_cash_session,
)
from qota.treasury.doctype.currency_denomination.currency_denomination import get_active_denominations
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import (
	get_authorized_container_balances,
	get_container_balances,
	record_treasury_movement,
)
from qota.treasury.doctype.treasury_opening_balance.treasury_opening_balance import get_opening_balance_context
from qota.treasury.doctype.treasury_reconciliation_item.treasury_reconciliation_item import (
	create_reconciliation_item,
)
from qota.treasury.doctype.treasury_settings.treasury_settings import is_treasury_enabled


def connect_disposable_site():
	site = os.environ.get("QOTA_TEST_SITE", "test-qota-services-clean-20261129.localhost")
	if site == "qota.localhost":
		raise RuntimeError("Refusing to run Treasury database tests on qota.localhost.")
	sites_path = "/home/frappe/frappe-bench/sites"
	frappe.init(site=site, sites_path=sites_path)
	os.chdir(sites_path)
	frappe.connect()
	frappe.set_user("Administrator")


class TreasuryFoundationsDatabaseTests(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		if not getattr(frappe.local, "site", None):
			connect_disposable_site()
		if frappe.local.site == "qota.localhost":
			raise RuntimeError("Refusing to run Treasury database tests on qota.localhost.")

	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		self.stack = ExitStack()
		self.stack.enter_context(patch.object(frappe.db, "commit", lambda: None))
		self.addCleanup(self._cleanup)
		self.tag = uuid.uuid4().hex[:8]
		self.currency = get_institutional_currency()
		# Ensure Billing Settings default_currency matches institutional currency in test tx.
		bs = frappe.get_single("Billing Settings")
		if (bs.default_currency or "").strip() != self.currency or not bs.company_name:
			bs.company_name = bs.company_name or "Qota Test Utility"
			bs.water_service_label = bs.water_service_label or "Water"
			bs.default_currency = self.currency
			bs.save(ignore_permissions=True)

	def _cleanup(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.clear_document_cache("Treasury Settings", "Treasury Settings")
		self.stack.close()

	def _create_user(self, label: str, roles: list[str]) -> str:
		email = f"tre-{label}-{self.tag}-{uuid.uuid4().hex[:6]}@example.invalid"
		user_doc = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": f"Test {label}",
				"enabled": 1,
				"user_type": "System User",
			}
		)
		user_doc.flags.ignore_permissions = True
		user_doc.insert(ignore_permissions=True)
		for role in roles:
			frappe.get_doc(
				{
					"doctype": "Has Role",
					"parent": email,
					"parenttype": "User",
					"parentfield": "roles",
					"role": role,
				}
			).db_insert()
		frappe.clear_cache(user=email)
		return email

	def _create_collection_user(self, user_email: str, enabled: int = 1):
		return frappe.get_doc(
			{
				"doctype": "Collection User",
				"user": user_email,
				"enabled": enabled,
			}
		).insert()

	def _create_collection_point(
		self,
		label: str,
		access_mode: str = "Open Access",
		assigned_users: list[str] | None = None,
		enabled: int = 1,
	):
		return frappe.get_doc(
			{
				"doctype": "Collection Point",
				"point_name": f"Point {label} {self.tag}",
				"access_mode": access_mode,
				"enabled": enabled,
				"assigned_users": [{"collection_user": cu} for cu in (assigned_users or [])],
			}
		).insert()

	def _create_treasury_account(
		self,
		label: str,
		account_type: str = "Main Cash",
		bank_name: str | None = None,
		permissions: list[dict] | None = None,
		enabled: int = 1,
	):
		payload = {
			"doctype": "Treasury Account",
			"account_name": f"Account {label} {self.tag}",
			"account_type": account_type,
			"enabled": enabled,
		}
		if account_type == "Bank":
			payload["bank_name"] = bank_name or "National Bank"
			payload["account_reference"] = f"****{self.tag[:4]}"
		return frappe.get_doc(payload).insert()

	def _restrict_user_to_record(self, user_email: str, doctype: str, record_name: str):
		up = frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": user_email,
				"allow": doctype,
				"for_value": record_name,
				"apply_to_all_doctypes": 1,
			}
		)
		up.insert(ignore_permissions=True)
		frappe.clear_cache(user=user_email)
		return up

	def _enable_treasury(self, cash_count_mode: str = "Total Amount", reason: str = "Operational rollout"):
		settings = frappe.get_single("Treasury Settings")
		settings.enable_treasury = 1
		settings.cash_count_mode = cash_count_mode
		settings.status_change_reason = reason
		settings.save()
		return settings

	def _disable_treasury(self, reason: str = "Administrative pause"):
		settings = frappe.get_single("Treasury Settings")
		settings.enable_treasury = 0
		settings.status_change_reason = reason
		settings.save()
		return settings

	def _confirm_opening_balance(
		self,
		target_type: str,
		target_name: str,
		amount,
		justification: str = "Initial cycle opening balance",
		denominations: list[dict] | None = None,
	):
		doc = frappe.get_doc(
			{
				"doctype": "Treasury Opening Balance",
				"posting_date": today(),
				"target_type": target_type,
				"target_name": target_name,
				"opening_amount": amount,
				"justification": justification,
				"denominations": denominations or [],
			}
		)
		doc.insert()
		doc.submit()
		doc.reload()
		return doc

	def test_01_enablement_cycles_positive_disablement_and_reactivation(self):
		self.assertFalse(is_treasury_enabled())
		self.assertEqual(validate_institutional_currency_coherence(), self.currency)

		# Cannot enable without any configured operational unit.
		with self.assertRaises(frappe.ValidationError):
			self._enable_treasury()

		# Cannot create opening balance while Treasury is disabled.
		manager = self._create_user("mgr1", ["Treasury Manager"])
		cashier = self._create_user("csh1", ["Collections User"])
		cu = self._create_collection_user(cashier)
		cp = self._create_collection_point("MainDesk")
		cp_uninit = self._create_collection_point("SecondaryDesk")
		main_cash = self._create_treasury_account(
			"MainCash",
			"Main Cash",
			permissions=[{"user": manager, "can_view": 1, "can_initialize_balance": 1}],
		)
		bank = self._create_treasury_account(
			"OperatingBank",
			"Bank",
			permissions=[{"user": manager, "can_view": 1, "can_initialize_balance": 1}],
		)

		frappe.set_user(manager)
		with self.assertRaises(frappe.ValidationError):
			self._confirm_opening_balance("Treasury Account", main_cash.name, 500)

		# Enable Treasury -> Cycle 1 Active.
		settings = self._enable_treasury(reason="First activation")
		cycle1 = settings.current_enablement_cycle
		self.assertTrue(cycle1)
		self.assertTrue(is_treasury_enabled())
		cycle1_doc = frappe.get_doc("Treasury Enablement Cycle", cycle1)
		self.assertEqual(cycle1_doc.status, "Active")
		self.assertEqual(cycle1_doc.cycle_number, 1)
		self.assertEqual(cycle1_doc.currency, self.currency)

		# Confirm opening balances (> 0 on Main Cash & Collection Point, 0.00 on Bank).
		ob_mc = self._confirm_opening_balance("Treasury Account", main_cash.name, 1000)
		ob_bank = self._confirm_opening_balance("Treasury Account", bank.name, 0)
		ob_cp = self._confirm_opening_balance("Collection Point", cp.name, 250)
		self.assertEqual(ob_mc.status, "Confirmed")
		self.assertEqual(ob_bank.status, "Confirmed")
		self.assertEqual(ob_cp.status, "Confirmed")
		self.assertEqual(ob_mc.enablement_cycle, cycle1)

		# Reject duplicate opening balance in the same cycle.
		with self.assertRaises(frappe.ValidationError):
			self._confirm_opening_balance("Treasury Account", main_cash.name, 50)

		# Reject opening Cash Session on a Collection Point without opening balance in active cycle,
		# and reject manual direct creation outside open_cash_session.
		frappe.set_user(cashier)
		with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
			frappe.get_doc(
				{
					"doctype": "Cash Session",
					"collection_point": cp.name,
					"counted_opening_cash": 250,
				}
			).insert()
		with self.assertRaises(frappe.ValidationError):
			open_cash_session(cp_uninit.name, counted_opening_cash=0)

		# Disable Treasury WITH positive balances (1000.00 and 250.00) -> ALLOWED.
		frappe.set_user(manager)
		settings = self._disable_treasury(reason="Scheduled administrative pause")
		self.assertFalse(is_treasury_enabled())
		self.assertIsNone(settings.current_enablement_cycle)
		cycle1_doc.reload()
		self.assertEqual(cycle1_doc.status, "Closed")
		self.assertEqual(cycle1_doc.deactivation_reason, "Scheduled administrative pause")

		# Historical cycle 1 balances remain intact and queryable.
		hist_mc = get_authorized_container_balances("Treasury Account", main_cash.name, cycle1)
		self.assertEqual(Decimal(str(hist_mc["physical_balance"])), Decimal("1000.00"))
		self.assertEqual(Decimal(str(hist_mc["available_balance"])), Decimal("1000.00"))

		# Reactivate Treasury -> Cycle 2 Active (no account reconciliation required, no carry-over).
		settings = self._enable_treasury(reason="Cycle 2 reactivation")
		cycle2 = settings.current_enablement_cycle
		self.assertNotEqual(cycle2, cycle1)
		cycle2_doc = frappe.get_doc("Treasury Enablement Cycle", cycle2)
		self.assertEqual(cycle2_doc.cycle_number, 2)
		self.assertEqual(cycle2_doc.status, "Active")

		bal_mc_c2 = get_container_balances("Treasury Account", main_cash.name, cycle2)
		self.assertFalse(bal_mc_c2["has_opening_balance"])
		self.assertEqual(bal_mc_c2["physical_balance"], Decimal("0.00"))

		# Cycle 2 requires fresh opening balance (e.g. 0.00 or different amount) without generating discrepancies.
		ob_mc_c2 = self._confirm_opening_balance("Treasury Account", main_cash.name, 400, "Cycle 2 start")
		ob_cp_c2 = self._confirm_opening_balance("Collection Point", cp.name, 0, "Cycle 2 empty box")
		self.assertEqual(ob_mc_c2.enablement_cycle, cycle2)
		self.assertEqual(ob_cp_c2.enablement_cycle, cycle2)
		self.assertEqual(frappe.db.count("Treasury Reconciliation Item"), 0)

		# Cycle 1 balances untouched.
		bal_mc_c1_after = get_container_balances("Treasury Account", main_cash.name, cycle1)
		self.assertEqual(bal_mc_c1_after["physical_balance"], Decimal("1000.00"))

		# Keep cu referenced so linter stays quiet.
		self.assertTrue(cu.name)

	def test_02_billing_currency_change_blocked_while_cycle_active(self):
		manager = self._create_user("mgr2", ["Treasury Manager"])
		self._create_treasury_account(
			"CurrCash",
			"Main Cash",
			permissions=[{"user": manager, "can_view": 1, "can_initialize_balance": 1}],
		)
		self._enable_treasury()

		other_currency = frappe.db.get_value("Currency", {"name": ["!=", self.currency]}, "name", order_by="name")
		bs = frappe.get_single("Billing Settings")
		bs.default_currency = other_currency
		with self.assertRaises(frappe.ValidationError):
			bs.save()


	def _set_system_money(self, precision, currency=None):
		doc = frappe.get_single("System Settings")
		doc.language = doc.language or "en"
		doc.time_zone = doc.time_zone or get_system_timezone()
		doc.currency = currency if currency is not None else self.currency
		doc.currency_precision = str(precision)
		doc.save()

	def test_native_currency_guard_and_legacy_mismatch_does_not_block_disabling(self):
		manager = self._create_user("currency", ["Treasury Manager"])
		self._create_treasury_account(
			"CurrencyGuard", permissions=[{"user": manager, "can_view": 1, "can_initialize_balance": 1}]
		)
		self._set_system_money(2)
		cycle = self._enable_treasury().current_enablement_cycle
		other = frappe.db.get_value("Currency", {"name": ["!=", self.currency]}, "name", order_by="name")
		with self.assertRaisesRegex(frappe.ValidationError, "Institutional currency mismatch"):
			self._set_system_money(2, other)
		self.assertEqual(get_global_currency_current(), self.currency)
		# Seed only the old malformed configuration so the recovery path can be tested.
		frappe.db.set_default("currency", other)
		self.assertEqual(get_global_currency_current(), other)
		self._disable_treasury()
		self.assertEqual(frappe.db.get_value("Treasury Enablement Cycle", cycle, "status"), "Closed")
		self.assertEqual(frappe.db.get_value("Treasury Enablement Cycle", cycle, "currency"), self.currency)
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), 0)

	def test_frozen_precision_denomination_count_print_and_reactivation(self):
		operator = self._create_user("fractional", ["Collections User"])
		self._create_collection_user(operator)
		point = self._create_collection_point("Fractional count", "Open Access")
		self._set_system_money(3)
		self.assertEqual(get_currency_quantum(), (Decimal("0.001"), 3))
		coins = [
			frappe.get_doc({
				"doctype": "Currency Denomination", "currency": self.currency,
				"denomination_type": "Coin", "denomination_value": value,
			}).insert()
			for value in ("0.100", "0.205", "0.005")
		]
		cycle = self._enable_treasury("By Denomination").current_enablement_cycle
		self.assertEqual(frappe.db.get_value("Treasury Enablement Cycle", cycle, "currency_precision"), 3)
		rows = [{"denomination": coins[0].name, "quantity": 2}, {"denomination": coins[1].name, "quantity": 1}]
		self._confirm_opening_balance("Collection Point", point.name, "0.405", denominations=rows)
		self._set_system_money(0)
		currency = frappe.get_doc("Currency", self.currency)
		currency.number_format = "#,###"
		currency.save()
		frappe.set_user(operator)
		opened = open_cash_session(point.name, counted_opening_cash="0.405", opening_denominations=rows)
		session = frappe.get_doc("Cash Session", opened["name"])
		with self.assertRaisesRegex(frappe.ValidationError, "must equal the sum"):
			close_session(session.name, "0.406", closing_denominations=rows)
		with self.assertRaisesRegex(frappe.ValidationError, "must be a nonnegative integer"):
			close_session(session.name, closing_denominations=[{"denomination": coins[0].name, "quantity": "0.5"}])
		result = close_session(session.name, closing_denominations=rows)
		self.assertEqual((result["status"], result["counted_closing_cash"]), ("Closed", 0.405))
		for fmt in ("Cash Session Opening", "Cash Session Closing"):
			html = frappe.get_print("Cash Session", session.name, print_format=fmt)
			self.assertIn("0.405", html)
		frappe.set_user("Administrator")
		self._disable_treasury()
		with self.assertRaisesRegex(frappe.ValidationError, "At least one active Currency Denomination"):
			self._enable_treasury("By Denomination")

	def test_authorized_offline_opening_draft_and_confirm_after_enablement(self):
		manager = self._create_user("offline", ["Treasury Manager"])
		account = self._create_treasury_account(
			"Offline", permissions=[{"user": manager, "can_view": 1, "can_initialize_balance": 1}]
		)
		frappe.set_user(manager)
		draft = frappe.get_doc({
			"doctype": "Treasury Opening Balance", "target_type": "Treasury Account",
			"target_name": account.name, "opening_amount": 0, "justification": "Prepared while disabled",
		}).insert()
		self.assertFalse(draft.enablement_cycle)
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), 0)
		with self.assertRaisesRegex(frappe.ValidationError, "Treasury is not enabled"):
			draft.submit()
		self.assertEqual(frappe.db.get_value(draft.doctype, draft.name, "docstatus"), 0)
		cycle = self._enable_treasury().current_enablement_cycle
		confirmed = frappe.get_doc(draft.doctype, draft.name).submit()
		self.assertEqual((confirmed.status, confirmed.enablement_cycle), ("Confirmed", cycle))
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), 1)

	def test_account_type_is_immutable_without_financial_references(self):
		for original, requested in (("Main Cash", "Bank"), ("Bank", "Main Cash")):
			with self.subTest(original=original):
				account = self._create_treasury_account(original, account_type=original)
				for write in (
					lambda: account.save(),
					lambda: account.db_update(),
					lambda: account.db_set("account_type", requested),
					lambda: set_value(account.doctype, account.name, {"account_type": requested, "bank_name": "Fixture"}),
				):
					account.account_type = requested
					account.bank_name = "Fixture"
					with self.assertRaisesRegex(frappe.ValidationError, "Account Type cannot be changed"):
						write()
					account.reload()
					self.assertEqual(account.account_type, original)
				# Exercise the native persistence step that applies an imported row.
				importer = Importer.__new__(Importer)
				importer.doctype = account.doctype
				importer.data_import = frappe.new_doc("Data Import")
				importer._uses_tree_aliases = False
				with self.assertRaisesRegex(frappe.ValidationError, "Account Type cannot be changed"):
					importer.update_record({"name": account.name, "account_type": requested, "bank_name": "Fixture"})
				self.assertEqual(frappe.db.get_value(account.doctype, account.name, "account_type"), original)
				with self.assertRaises(frappe.PermissionError):
					account.db_set("ledger_head", "another movement")
				account.description = "Ordinary maintenance"
				account.save()
				frappe.delete_doc(account.doctype, account.name)
				self.assertFalse(frappe.db.exists(account.doctype, account.name))
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), 0)

	def test_persisted_opening_cycle_cannot_be_cleared_or_reassigned(self):
		point = self._create_collection_point("Historical draft")
		self._create_collection_user("Administrator")
		first = self._enable_treasury().current_enablement_cycle
		draft = frappe.get_doc({
			"doctype": "Treasury Opening Balance", "target_type": point.doctype, "target_name": point.name,
			"opening_amount": 1, "justification": "Existing cycle draft",
		}).insert()
		self._disable_treasury()
		second = self._enable_treasury().current_enablement_cycle
		for supplied in ("", second):
			for write in (
				lambda doc: doc.save(),
				lambda doc: doc.submit(),
				lambda doc: doc.db_update(),
				lambda doc: doc.db_set("enablement_cycle", supplied),
				lambda doc: set_value(doc.doctype, doc.name, "enablement_cycle", supplied),
			):
				with self.subTest(supplied=supplied, write=write.__code__.co_firstlineno):
					doc = frappe.get_doc(draft.doctype, draft.name)
					doc.enablement_cycle = supplied
					with self.assertRaisesRegex(frappe.ValidationError, "cycle is assigned by the server"):
						write(doc)
					self.assertEqual(frappe.db.get_value(doc.doctype, doc.name, "enablement_cycle"), first)
		with self.assertRaisesRegex(frappe.ValidationError, "no longer active"):
			draft.submit()
		self.assertEqual(frappe.db.get_value(draft.doctype, draft.name, "docstatus"), 0)
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), 0)

	def test_opening_confirmation_rechecks_permission_on_unbound_draft(self):
		manager = self._create_user("opening-permission", ["Treasury Manager"])
		target = self._create_treasury_account("Opening permission")
		other_acc = self._create_treasury_account("Other allowed")
		frappe.set_user(manager)
		draft = frappe.get_doc({
			"doctype": "Treasury Opening Balance", "target_type": target.doctype, "target_name": target.name,
			"opening_amount": 0, "justification": "Prepared before activation",
		}).insert()
		frappe.set_user("Administrator")
		self._enable_treasury()
		self._restrict_user_to_record(manager, "Treasury Account", other_acc.name)
		frappe.set_user(manager)
		with self.assertRaises(frappe.PermissionError):
			draft.submit()
		self.assertFalse(frappe.db.get_value(draft.doctype, draft.name, "enablement_cycle"))
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), 0)

	def test_opening_count_context_and_amount_use_effective_precision(self):
		operator = self._create_user("precision", ["Collections User"])
		self._create_collection_user(operator)
		point = self._create_collection_point("Count context")
		finer_coin = None
		for precision in (9, 6, 3, 2, 0):
			with self.subTest(precision=precision):
				quantum = Decimal(1).scaleb(-precision)
				self._set_system_money(precision)
				settings = frappe.get_single("Treasury Settings")
				settings.cash_count_mode = "By Denomination"
				settings.save()
				coin = frappe.get_doc({
					"doctype": "Currency Denomination", "currency": self.currency,
					"denomination_type": "Coin", "denomination_value": str(quantum),
				}).insert()
				context = get_opening_balance_context(point.doctype, point.name)
				self.assertEqual((context["currency"], context["currency_precision"], context["count_mode"]),
					(self.currency, precision, "By Denomination"))
				self.assertFalse(context["enablement_cycle"])
				payload = {
					"doctype": "Treasury Opening Balance", "target_type": point.doctype, "target_name": point.name,
					"opening_amount": str(quantum * 2), "justification": "Exact denomination count",
					"denominations": [{"denomination": coin.name, "quantity": 2, "subtotal": 999}],
				}
				with self.assertRaisesRegex(frappe.ValidationError, "must equal the sum"):
					frappe.get_doc({**payload, "opening_amount": str(quantum)}).insert()
				with self.assertRaisesRegex(frappe.ValidationError, "must equal the sum"):
					frappe.get_doc({**payload, "opening_amount": 0}).insert()
				if finer_coin:
					with self.assertRaisesRegex(frappe.ValidationError, "Denomination Value must be an exact multiple"):
						frappe.get_doc({**payload, "denominations": [{"denomination": finer_coin, "quantity": 2}]}).insert()
				finer_coin = coin.name
				draft = frappe.get_doc(payload).insert()
				self.assertEqual(Decimal(str(draft.denominations[0].subtotal)), quantum * 2)
				cycle = self._enable_treasury("By Denomination").current_enablement_cycle
				self._set_system_money(2 if precision != 2 else 3)
				self.assertEqual(get_opening_balance_context(point.doctype, point.name)["currency_precision"], precision)
				confirmed = frappe.get_doc(draft.doctype, draft.name).submit()
				entry = frappe.get_doc("Treasury Ledger Entry", confirmed.treasury_ledger_entry)
				self.assertEqual((entry.enablement_cycle, entry.currency_precision), (cycle, precision))
				self.assertEqual(Decimal(str(entry.physical_delta)), quantum * 2)
				self._disable_treasury()

		zero_point = self._create_collection_point("Empty count")
		self._set_system_money(0)
		self._enable_treasury("By Denomination")
		opening = self._confirm_opening_balance(
			zero_point.doctype, zero_point.name, 0, denominations=[{"denomination": finer_coin, "quantity": 0}]
		)
		self.assertEqual(frappe.db.get_value("Treasury Ledger Entry", opening.treasury_ledger_entry, "physical_delta"), 0)

	def test_ledger_head_validates_identity_and_components_before_use(self):
		self._create_collection_user("Administrator")
		points = [self._create_collection_point(label) for label in ("First", "Second", "Foreign")]
		first_cycle = self._enable_treasury().current_enablement_cycle
		original = self._confirm_opening_balance(points[0].doctype, points[0].name, 12)
		other = self._confirm_opening_balance(points[1].doctype, points[1].name, 19)
		self._disable_treasury()
		second_cycle = self._enable_treasury().current_enablement_cycle
		latest = self._confirm_opening_balance(points[0].doctype, points[0].name, 30)
		foreign_cycle = self._confirm_opening_balance(points[2].doctype, points[2].name, 41)

		def read(cycle):
			return get_container_balances(points[0].doctype, points[0].name, cycle, for_update=True)

		self.assertEqual(read(second_cycle)["physical_balance"], 30)
		self.assertEqual(read(first_cycle)["physical_balance"], 12)
		frappe.db.set_value(points[0].doctype, points[0].name, "ledger_head", None)
		self.assertEqual(read(second_cycle)["physical_balance"], 30)
		frappe.db.set_value(points[0].doctype, points[0].name, "ledger_head", original.treasury_ledger_entry)
		self.assertEqual(read(second_cycle)["physical_balance"], 30)
		for wrong in (other.treasury_ledger_entry, foreign_cycle.treasury_ledger_entry, "missing"):
			frappe.db.set_value(points[0].doctype, points[0].name, "ledger_head", wrong)
			with self.assertRaisesRegex(frappe.ValidationError, "does not belong"):
				read(second_cycle)
		frappe.db.set_value(points[0].doctype, points[0].name, "ledger_head", latest.treasury_ledger_entry)
		for invalid in (None, "bad json", '{"entry_count":0,"reserves":[0,0,0,0]}',
						'{"entry_count":1,"reserves":[-1,0,0,0]}', '{"entry_count":1,"reserves":[1,0,0,0]}'):
			frappe.db.set_value("Treasury Ledger Entry", latest.treasury_ledger_entry, "balance_components", invalid)
			with self.assertRaisesRegex(frappe.ValidationError, "invalid balance components"):
				read(second_cycle)
			self.assertEqual(read(first_cycle)["physical_balance"], 12)

	def test_current_rbac_required_for_ordinary_close(self):
		operator = self._create_user("revoked", ["Collections User"])
		cu = self._create_collection_user(operator)
		point = self._create_collection_point("Role revoked", "Open Access")
		self._enable_treasury()
		self._confirm_opening_balance("Collection Point", point.name, 4)
		frappe.set_user(operator)
		opened = open_cash_session(point.name, counted_opening_cash=4)
		session = frappe.get_doc("Cash Session", opened["name"])
		frappe.set_user("Administrator")
		frappe.get_doc("User", operator).remove_roles("Collections User")
		frappe.set_user(operator)
		with self.assertRaises(frappe.PermissionError):
			close_session(session.name, 4)
		self.assertEqual(frappe.db.get_value("Cash Session", session.name, "status"), "Open")
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), 1)
		frappe.set_user("Administrator")
		result = close_session_exceptionally(session.name, "Role withdrawn", 4)
		self.assertEqual((result["status"], result["collection_user"]), ("Closed", cu.name))

	def test_03_entities_restricted_access_and_four_layer_security(self):
		mgr = self._create_user("mgr3", ["Treasury Manager"])
		tuser = self._create_user("tusr3", ["Treasury User"])
		auditor = self._create_user("aud3", ["Auditor"])
		cmgr = self._create_user("cmgr3", ["Collections Manager"])
		cuser1 = self._create_user("cusr3a", ["Collections User"])
		cuser2 = self._create_user("cusr3b", ["Collections User"])

		try:
			frappe.set_user(tuser)
			settings = frappe.get_single("Treasury Settings")
			settings.enable_treasury = 1
			with self.assertRaisesRegex(frappe.PermissionError, "do not have permission"):
				settings.save(ignore_permissions=True)
		finally:
			frappe.set_user("Administrator")
		self.assertFalse(is_treasury_enabled())
		self.assertEqual(frappe.db.count("Treasury Enablement Cycle"), 0)

		cu1 = self._create_collection_user(cuser1)
		cu2 = self._create_collection_user(cuser2)

		# Open Access point rejects assigned_users.
		with self.assertRaises(frappe.ValidationError):
			self._create_collection_point("BadOpen", "Open Access", assigned_users=[cu1.name])

		# Restricted Access enforces max 1 restricted point per Collection User.
		cp_open = self._create_collection_point("OpenPoint", "Open Access")
		cp_rest1 = self._create_collection_point("RestPoint1", "Restricted Access", assigned_users=[cu1.name])
		with self.assertRaises(frappe.ValidationError):
			self._create_collection_point("RestPoint2", "Restricted Access", assigned_users=[cu1.name])

		# Account rejects invalid type.
		with self.assertRaises(frappe.ValidationError):
			self._create_treasury_account("BadType", "Cash")

		acc_a = self._create_treasury_account("AccA", "Main Cash")
		acc_b = self._create_treasury_account("AccB", "Bank")
		self._restrict_user_to_record(mgr, "Treasury Account", acc_a.name)
		self._restrict_user_to_record(tuser, "Treasury Account", acc_a.name)
		self._restrict_user_to_record(cuser2, "Collection Point", cp_open.name)

		self._enable_treasury()
		frappe.set_user(mgr)
		ob_a = self._confirm_opening_balance("Treasury Account", acc_a.name, 300)
		frappe.set_user("Administrator")
		ob_b = self._confirm_opening_balance("Treasury Account", acc_b.name, 700)
		ob_cp = self._confirm_opening_balance("Collection Point", cp_open.name, 100)
		self._confirm_opening_balance("Collection Point", cp_rest1.name, 100)

		# An opening balance does not alter the immutable account type.
		acc_a.reload()
		acc_a.account_type = "Bank"
		acc_a.bank_name = "Test Bank"
		with self.assertRaises(frappe.ValidationError):
			acc_a.save()

		# Collection Point name and location are immutable after first save.
		cp_open.reload()
		cp_open.point_name = "Renamed Point"
		with self.assertRaises(frappe.ValidationError):
			cp_open.save()
		cp_open.reload()

		# Native User Permission: Treasury Manager restricted to AccA cannot read/initialize AccB!
		frappe.set_user(mgr)
		self.assertFalse(frappe.has_permission("Treasury Account", "read", doc=acc_b.name))
		with self.assertRaises(frappe.PermissionError):
			get_authorized_container_balances("Treasury Account", acc_b.name)
		self.assertFalse(frappe.has_permission("Treasury Opening Balance", "read", doc=ob_b))
		self.assertFalse(frappe.has_permission("Treasury Opening Balance", "read", doc=ob_b.name))
		self.assertTrue(frappe.has_permission("Treasury Opening Balance", "read", doc=ob_a))
		self.assertTrue(frappe.has_permission("Treasury Opening Balance", "read", doc=ob_cp))
		mgr_ob_list = frappe.get_list("Treasury Opening Balance", pluck="name")
		self.assertIn(ob_a.name, mgr_ob_list)
		self.assertIn(ob_cp.name, mgr_ob_list)
		self.assertNotIn(ob_b.name, mgr_ob_list)

		# Treasury User with User Permission on AccA: sees AccA, cannot see AccB, cannot initialize AccA.
		frappe.set_user(tuser)
		self.assertTrue(frappe.has_permission("Treasury Account", "read"))
		tuser_accounts = frappe.get_list("Treasury Account", pluck="name")
		self.assertEqual(tuser_accounts, [acc_a.name])
		tuser_acct_tles = frappe.get_list(
			"Treasury Ledger Entry",
			filters={"container_type": "Treasury Account"},
			pluck="container_name",
		)
		self.assertEqual(tuser_acct_tles, [acc_a.name])
		with self.assertRaises(frappe.PermissionError):
			get_authorized_container_balances("Treasury Account", acc_b.name)
		with self.assertRaises(frappe.PermissionError):
			self._confirm_opening_balance("Treasury Account", acc_a.name, 10)

		# Auditor: transversal read across everything, zero mutations.
		frappe.set_user(auditor)
		self.assertEqual(set(frappe.get_list("Treasury Account", pluck="name")), {acc_a.name, acc_b.name})
		self.assertGreaterEqual(len(frappe.get_list("Treasury Ledger Entry", pluck="name")), 3)
		self.assertFalse(frappe.has_permission("Treasury Opening Balance", "create"))
		self.assertFalse(frappe.has_permission("Treasury Account", "write", doc=acc_a))
		bal_b_aud = get_authorized_container_balances("Treasury Account", acc_b.name)
		self.assertEqual(Decimal(str(bal_b_aud["physical_balance"])), Decimal("700.00"))

		# Collections User 2 cannot access Restricted Point 1, only OpenPoint.
		frappe.set_user(cuser2)
		self.assertEqual(frappe.get_list("Collection Point", pluck="name"), [cp_open.name])
		self.assertFalse(frappe.has_permission("Collection Point", "read", doc=cp_rest1.name))
		with self.assertRaises(frappe.PermissionError):
			open_cash_session(cp_rest1.name, counted_opening_cash=100)

		# Collections User 1 opens session with shortage on RestPoint1 -> creates TRI.
		frappe.set_user(cuser1)
		s1_res = open_cash_session(
			cp_rest1.name,
			counted_opening_cash=90,
			opening_difference_reason="Missing 10 bill on shift start",
		)
		s1 = frappe.get_doc("Cash Session", s1_res["name"])
		self.assertEqual(s1.status, "Open")
		self.assertTrue(s1.opening_reconciliation_item)

		# Cannot disable Collection User or Collection Point or remove assignment while session is Open.
		frappe.set_user("Administrator")
		cu1.reload()
		cu1.enabled = 0
		with self.assertRaises(frappe.ValidationError):
			cu1.save()
		cp_rest1.reload()
		cp_rest1.enabled = 0
		with self.assertRaises(frappe.ValidationError):
			cp_rest1.save()
		cp_rest1.reload()
		cp_rest1.assigned_users = []
		with self.assertRaises(frappe.ValidationError):
			cp_rest1.save()

		# Collections User 2 cannot see Collections User 1's session or TRI.
		frappe.set_user(cuser2)
		self.assertEqual(frappe.get_list("Cash Session", pluck="name"), [])
		self.assertEqual(frappe.get_list("Treasury Reconciliation Item", pluck="name"), [])
		self.assertFalse(frappe.has_permission("Cash Session", "read", doc=s1.name))
		self.assertFalse(frappe.has_permission("Treasury Reconciliation Item", "read", doc=s1.opening_reconciliation_item))

		# Collections Manager can read Collection Point TRI and Cash Sessions, cannot write TRI.
		frappe.set_user(cmgr)
		self.assertIn(s1.opening_reconciliation_item, frappe.get_list("Treasury Reconciliation Item", pluck="name"))
		self.assertTrue(frappe.has_permission("Treasury Reconciliation Item", "read", doc=s1.opening_reconciliation_item))
		self.assertFalse(frappe.has_permission("Treasury Reconciliation Item", "write", doc=s1.opening_reconciliation_item))

		# Collections User 1 cannot manually insert a session outside open_cash_session.
		frappe.set_user(cuser1)
		with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
			frappe.get_doc(
				{
					"doctype": "Cash Session",
					"collection_point": cp_open.name,
					"collection_user": cu2.name,
					"counted_opening_cash": 100,
				}
			).insert()

	def test_04_denominations_sessions_reserve_impairment_exceptional_closure_and_prints(self):
		mgr = self._create_user("mgr4", ["Treasury Manager"])
		cuser1 = self._create_user("cusr4a", ["Collections User"])
		cuser2 = self._create_user("cusr4b", ["Collections User"])

		cu1 = self._create_collection_user(cuser1)
		cu2 = self._create_collection_user(cuser2)
		cp = self._create_collection_point("CashDesk", "Open Access")

		# Denominations: reject non-positive and sub-quantum values, enforce uniqueness.
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Currency Denomination",
					"currency": self.currency,
					"denomination_type": "Bill",
					"denomination_value": 0,
				}
			).insert()
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Currency Denomination",
					"currency": self.currency,
					"denomination_type": "Coin",
					"denomination_value": "0.005",
				}
			).insert()

		d100 = frappe.get_doc(
			{
				"doctype": "Currency Denomination",
				"currency": self.currency,
				"denomination_type": "Bill",
				"denomination_value": 100,
			}
		).insert()
		d10 = frappe.get_doc(
			{
				"doctype": "Currency Denomination",
				"currency": self.currency,
				"denomination_type": "Bill",
				"denomination_value": 10,
			}
		).insert()
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Currency Denomination",
					"currency": self.currency,
					"denomination_type": "Bill",
					"denomination_value": 100,
				}
			).insert()

		self.assertEqual(len(get_active_denominations(self.currency)), 2)

		settings = self._enable_treasury(cash_count_mode="By Denomination")
		cycle = settings.current_enablement_cycle

		# Confirm Opening Balance = 100.00 using By Denomination.
		frappe.set_user(mgr)
		ob = self._confirm_opening_balance(
			"Collection Point",
			cp.name,
			100,
			"Opening cash with denomination count",
			denominations=[{"denomination": d100.name, "quantity": 1}],
		)
		self.assertEqual(ob.count_mode, "By Denomination")

		# Referenced denomination cannot be altered or deleted.
		frappe.set_user("Administrator")
		d100.reload()
		d100.denomination_value = 200
		with self.assertRaises(frappe.ValidationError):
			d100.save()
		d100.reload()
		with self.assertRaises(frappe.ValidationError):
			d100.delete()

		# Session 1 by cuser1: opening surplus +30 (counted 130 vs expected 100).
		frappe.set_user(cuser1)
		open_ctx = get_cash_session_opening_context(cp.name)
		self.assertEqual(Decimal(str(open_ctx["expected_opening_cash"])), Decimal("100.00"))
		self.assertEqual(open_ctx["opening_count_mode"], "By Denomination")

		s1_res = open_cash_session(
			cp.name,
			opening_denominations=[
				{"denomination": d100.name, "quantity": 1},
				{"denomination": d10.name, "quantity": 3},
			],
			opening_difference_reason="Extra cash <script>alert(1)</script> & <b>tag</b> found",
		)
		s1 = frappe.get_doc("Cash Session", s1_res["name"])
		self.assertEqual(s1.status, "Open")
		self.assertEqual(Decimal(str(s1.opening_difference)), Decimal("30.00"))
		bal_after_open = get_container_balances("Collection Point", cp.name, cycle)
		self.assertEqual(bal_after_open["physical_balance"], Decimal("130.00"))
		self.assertEqual(bal_after_open["surplus_reserved"], Decimal("30.00"))
		self.assertEqual(bal_after_open["effective_reserved"], Decimal("30.00"))
		self.assertEqual(bal_after_open["impaired_reserve"], Decimal("0.00"))
		self.assertEqual(bal_after_open["available_balance"], Decimal("100.00"))

		# Active session helper returns locked session for custodian.
		active_doc = get_and_lock_active_cash_session(cp.name, cuser1)
		self.assertEqual(active_doc.name, s1.name)

		# Disabling Treasury is blocked while session is Open.
		frappe.set_user(mgr)
		with self.assertRaises(frappe.ValidationError):
			self._disable_treasury()

		# Another cashier cannot close cuser1's session.
		frappe.set_user(cuser2)
		with self.assertRaises(frappe.PermissionError):
			close_session(s1.name, counted_closing_cash=80)

		# Custodian cuser1 closes directly with shortage -50 (counted 80 vs expected 130).
		frappe.set_user(cuser1)
		close_ctx = get_cash_session_closing_context(s1.name)
		self.assertTrue(close_ctx["can_close_ordinary"])
		res_close = close_session(
			s1.name,
			closing_denominations=[{"denomination": d10.name, "quantity": 8}],
			closing_difference_reason="Shortage at shift end",
		)
		self.assertEqual(res_close["status"], "Closed")
		self.assertEqual(Decimal(str(res_close["closing_difference"])), Decimal("-50.00"))

		bal_after_s1 = get_container_balances("Collection Point", cp.name, cycle)
		self.assertEqual(bal_after_s1["physical_balance"], Decimal("80.00"))
		self.assertEqual(bal_after_s1["encumbered_balance"], Decimal("30.00"))
		self.assertEqual(bal_after_s1["effective_reserved"], Decimal("30.00"))
		self.assertEqual(bal_after_s1["impaired_reserve"], Decimal("0.00"))
		self.assertEqual(bal_after_s1["available_balance"], Decimal("50.00"))

		# Relay: cuser2 opens Session 2 expecting 80.00 (no duplication of prior differences).
		# Counted 20.00 -> shortage -60.00 consumes surplus cash => P=20, E=30, R_eff=20, D_reserve=10, A=0!
		frappe.set_user(cuser2)
		s2_res = open_cash_session(
			cp.name,
			opening_denominations=[{"denomination": d10.name, "quantity": 2}],
			opening_difference_reason="Severe shortage impacting surplus reserve",
		)
		s2 = frappe.get_doc("Cash Session", s2_res["name"])
		self.assertEqual(Decimal(str(s2.expected_opening_cash)), Decimal("80.00"))
		self.assertEqual(Decimal(str(s2.counted_opening_cash)), Decimal("20.00"))
		self.assertEqual(Decimal(str(s2.opening_difference)), Decimal("-60.00"))

		bal_impaired = get_container_balances("Collection Point", cp.name, cycle)
		self.assertEqual(bal_impaired["physical_balance"], Decimal("20.00"))
		self.assertEqual(bal_impaired["encumbered_balance"], Decimal("30.00"))
		self.assertEqual(bal_impaired["effective_reserved"], Decimal("20.00"))
		self.assertEqual(bal_impaired["impaired_reserve"], Decimal("10.00"))
		self.assertEqual(bal_impaired["available_balance"], Decimal("0.00"))

		# Verify all 3 TRI items preserved individually without automatic netting.
		tris = frappe.db.sql(
			"""
			SELECT item_type, origin_stage, status, original_amount, pending_amount
			FROM `tabTreasury Reconciliation Item`
			WHERE collection_point = %s
			ORDER BY detected_at ASC, name ASC
			""",
			(cp.name,),
			as_dict=True,
		)
		self.assertEqual(len(tris), 3)
		self.assertEqual(
			[(t["item_type"], t["origin_stage"], t["status"], Decimal(str(t["pending_amount"]))) for t in tris],
			[
				("Cash Surplus", "Opening", "Open", Decimal("30.00")),
				("Cash Shortage", "Closing", "Open", Decimal("50.00")),
				("Cash Shortage", "Opening", "Open", Decimal("60.00")),
			],
		)

		# Exceptional closure by Treasury Manager preserves cuser2 (cu2) as collection_user.
		frappe.set_user(mgr)
		with self.assertRaises(frappe.ValidationError):
			close_session_exceptionally(
				s2.name,
				exceptional_closure_reason="no",
				closing_denominations=[{"denomination": d10.name, "quantity": 2}],
			)
		res_exc = close_session_exceptionally(
			s2.name,
			exceptional_closure_reason="Operator left due to medical emergency <img src=x onerror=alert(1)>",
			closing_denominations=[{"denomination": d10.name, "quantity": 2}],
		)
		self.assertEqual(res_exc["status"], "Closed")
		self.assertEqual(res_exc["collection_user"], cu2.name)
		self.assertEqual(res_exc["closed_by_user"], mgr)
		self.assertEqual(res_exc["is_exceptional_closure"], 1)

		s2.reload()
		self.assertEqual(s2.collection_user, cu2.name)
		self.assertTrue(json.loads(s2.opening_snapshot_json))
		self.assertTrue(json.loads(s2.closing_snapshot_json))

		# Disabling Treasury still blocked while pending TRI items exist!
		with self.assertRaises(frappe.ValidationError):
			self._disable_treasury()

		# Immutability guards on Closed Cash Session, Opening Balance, TLE, TRI, Cycle, Child denominations.
		frappe.set_user("Administrator")
		s1.reload()
		s1.notes = "Tampered"
		with self.assertRaises(frappe.PermissionError):
			s1.db_update()
		with self.assertRaises(frappe.PermissionError):
			s1.cancel()
		with self.assertRaises(frappe.PermissionError):
			ob.cancel()
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc("Treasury Ledger Entry", ob.treasury_ledger_entry).delete()
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc("Treasury Reconciliation Item", s1.opening_reconciliation_item).delete()
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc("Treasury Enablement Cycle", cycle).delete()
		if s1.opening_denominations:
			with self.assertRaises(frappe.PermissionError):
				s1.opening_denominations[0].db_update()

		# Render Cash Session Opening & Closing Print Formats and verify anti-XSS escaping.
		html_open = frappe.get_print("Cash Session", s1.name, print_format="Cash Session Opening")
		self.assertIn(s1.name, html_open)
		self.assertNotIn("<script>alert(1)</script>", html_open)
		self.assertNotIn("<b>tag</b>", html_open)
		self.assertIn("&lt;b&gt;tag&lt;/b&gt;", html_open)

		html_close = frappe.get_print("Cash Session", s2.name, print_format="Cash Session Closing")
		self.assertIn(s2.name, html_close)
		self.assertIn("Exceptional Session Closure", html_close)
		self.assertNotIn("<img", html_close)
		self.assertIn("&lt;img", html_close)

		self.assertTrue(cu1.name)

	def test_05_ledger_idempotency_legacy_expense_voucher_and_collections_autonomy(self):
		mgr = self._create_user("mgr5", ["Treasury Manager"])
		acc = self._create_treasury_account(
			"IdemAcc",
			"Main Cash",
			permissions=[{"user": mgr, "can_view": 1, "can_initialize_balance": 1}],
		)
		settings = self._enable_treasury()
		cycle = settings.current_enablement_cycle

		frappe.set_user(mgr)
		ob = self._confirm_opening_balance("Treasury Account", acc.name, 500)

		# Idempotent replay of exact TLE returns same record; mismatching amount throws collision.
		replayed = record_treasury_movement(
			enablement_cycle=cycle,
			container_type="Treasury Account",
			container_name=acc.name,
			movement_category="Opening Balance",
			movement_type="Opening Balance",
			amount=Decimal("500.00"),
			physical_delta=Decimal("500.00"),
			reference_doctype="Treasury Opening Balance",
			reference_name=ob.name,
			idempotency_key=f"TOB:{cycle}:Treasury Account:{acc.name}",
		)
		self.assertEqual(replayed.name, ob.treasury_ledger_entry)

		with self.assertRaises(frappe.ValidationError):
			record_treasury_movement(
				enablement_cycle=cycle,
				container_type="Treasury Account",
				container_name=acc.name,
				movement_category="Opening Balance",
				movement_type="Opening Balance",
				amount=Decimal("600.00"),
				physical_delta=Decimal("600.00"),
				reference_doctype="Treasury Opening Balance",
				reference_name=ob.name,
				idempotency_key=f"TOB:{cycle}:Treasury Account:{acc.name}",
			)

		# TRI rejects inactive future types/stages.
		with self.assertRaises(frappe.ValidationError):
			create_reconciliation_item(
				enablement_cycle=cycle,
				item_type="Rejected Transfer",
				origin_stage="Opening",
				container_type="Treasury Account",
				container_name=acc.name,
				original_amount=Decimal("10.00"),
				reference_doctype="Treasury Opening Balance",
				reference_name=ob.name,
				treasury_ledger_entry=ob.treasury_ledger_entry,
				reason="Invalid future type",
				idempotency_key=f"TRI-BAD:{self.tag}",
			)

		# Legacy Expense Category remains operational; Expense Voucher is operationally retired while historical rows stay readable/printable with 0 TLE rows.
		frappe.set_user("Administrator")
		tle_count_before = frappe.db.count("Treasury Ledger Entry")
		cat = frappe.get_doc(
			{
				"doctype": "Expense Category",
				"category_name": f"Office Supplies {self.tag}",
				"is_active": 1,
			}
		).insert()
		with self.assertRaisesRegex(frappe.ValidationError, "retired from ordinary operations"):
			frappe.get_doc(
				{
					"doctype": "Expense Voucher",
					"expense_category": cat.name,
					"payee": f"Vendor {self.tag}",
					"mode_of_payment": "Cash",
					"amount": 125.50,
					"remarks": "Paper and ink",
				}
			).insert()

		hist_name = f"EGR-25-9{self.tag[:4]}"
		frappe.db.sql(
			"""
			INSERT INTO `tabExpense Voucher`
				(name, creation, modified, modified_by, owner, docstatus, idx, posting_date, expense_category, payee, mode_of_payment, amount, remarks, status)
			VALUES
				(%s, NOW(), NOW(), 'Administrator', 'Administrator', 1, 0, '2025-06-15 10:00:00', %s, %s, 'Cash', 125.50, 'Historical paper and ink', 'Paid')
			""",
			(hist_name, cat.name, f"Historical Vendor {self.tag}"),
		)
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), tle_count_before)
		ev_html = frappe.get_print("Expense Voucher", hist_name, print_format="Expense Voucher")
		self.assertIn(hist_name, ev_html)

		# Collections Payment Receipt DocType remains independent of Treasury (0 TLE rows added).
		pr_meta = frappe.get_meta("Payment Receipt")
		self.assertEqual(pr_meta.module, "Collections")
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), tle_count_before)


	def test_difference_ledger_and_reconciliation_are_bound_to_session_stage(self):
		operator = self._create_user("ledger-origin", ["Collections User"])
		cu = self._create_collection_user(operator)
		point = self._create_collection_point("Ledger origin", "Open Access")
		cycle = self._enable_treasury().current_enablement_cycle
		self._confirm_opening_balance("Collection Point", point.name, 2)
		frappe.set_user(operator)
		opened = open_cash_session(point.name, counted_opening_cash=2)
		session = frappe.get_doc("Cash Session", opened["name"])

		movement = {
			"enablement_cycle": cycle, "container_type": "Collection Point", "container_name": point.name,
			"movement_category": "Session Difference", "movement_type": "Closing Cash Surplus", "amount": 1,
			"physical_delta": 1, "surplus_reserve_delta": 1, "reference_doctype": "Cash Session",
			"reference_name": session.name, "cash_session": session.name, "line_key": "CLOSING_DIFFERENCE",
			"idempotency_key": f"CSES-CLOSE:{session.name}",
		}
		with self.assertRaisesRegex(frappe.ValidationError, "does not match its source document"):
			record_treasury_movement(**movement)
		result = close_session(session.name, 3, closing_difference_reason="Cash count verified")
		self.assertEqual(record_treasury_movement(**movement).name, result["closing_ledger_entry"])
		for override in (
			{"physical_delta": -1}, {"surplus_reserve_delta": 0}, {"expense_hold_delta": 1},
			{"movement_type": "Closing Cash Shortage"}, {"idempotency_key": f"OTHER:{session.name}"},
		):
			with self.assertRaisesRegex(frappe.ValidationError, "Idempotency key collision"):
				record_treasury_movement(**(movement | override))

		item = {
			"enablement_cycle": cycle, "item_type": "Cash Surplus", "origin_stage": "Closing",
			"container_type": "Collection Point", "container_name": point.name, "original_amount": 1,
			"reference_doctype": "Cash Session", "reference_name": session.name,
			"treasury_ledger_entry": result["closing_ledger_entry"], "reason": "Cash count verified",
			"idempotency_key": f"TRI:CSES-CLOSE:{session.name}", "collection_point": point.name,
			"collection_user": cu.name, "cash_session": session.name,
		}
		self.assertEqual(create_reconciliation_item(**item).name, result["closing_reconciliation_item"])
		for override in (
			{"item_type": "Cash Shortage"}, {"origin_stage": "Opening"},
			{"idempotency_key": f"ANOTHER:{session.name}"},
		):
			with self.assertRaises(frappe.ValidationError):
				create_reconciliation_item(**(item | override))
		self.assertEqual(frappe.db.count("Treasury Reconciliation Item", {"cash_session": session.name}), 1)
		self.assertEqual(frappe.db.count("Treasury Ledger Entry", {"cash_session": session.name}), 1)
		balances = get_container_balances("Collection Point", point.name, cycle, for_update=True)
		self.assertEqual((balances["physical_balance"], balances["surplus_reserved"], balances["available_balance"]),
			(Decimal("3.00"), Decimal("1.00"), Decimal("2.00")))

	def test_06_mid_operation_rollback_and_payment_receipt_autonomy_with_treasury_off_and_on(self):
		from calendar import month_name, monthrange
		from datetime import date, timedelta

		frappe.set_user("Administrator")
		cs = frappe.get_single("Collections Settings")
		cs.allow_partial_payments = 1
		cs.enable_change_calculation = 0
		cs.save(ignore_permissions=True)

		sub = frappe.get_doc(
			{
				"doctype": "Subscriber",
				"name": f"SUB-TRE-{self.tag}",
				"full_name": "Treasury Autonomy Subscriber",
				"primary_phone": "91234567",
				"primary_phone_region": "HN",
				"primary_phone_national": "91234567",
				"primary_phone_e164": "+50491234567",
			}
		)
		sub.db_insert()
		contract_name = f"SC-TRE-{self.tag}"
		frappe.get_doc(
			{
				"doctype": "Service Contract",
				"name": contract_name,
				"docstatus": 1,
				"subscriber": sub.name,
				"status": "Active",
				"start_date": "2026-01-01",
			}
		).db_insert()
		year_name = "2026"
		if not frappe.db.exists("Billing Year", year_name):
			frappe.get_doc({"doctype": "Billing Year", "name": year_name, "year_name": year_name}).db_insert()

		def make_debt(month_num: int, amount: float = 150.0) -> str:
			start = date(2026, month_num, 1)
			end = date(2026, month_num, monthrange(2026, month_num)[1])
			bill_name = f"MB-TRE-{month_num}-{self.tag}"
			frappe.get_doc(
				{
					"doctype": "Monthly Bill",
					"name": bill_name,
					"service_contract": contract_name,
					"docstatus": 1,
					"grand_total": amount,
					"fiscal_month": month_name[month_num],
					"fiscal_year": year_name,
					"start_date": start,
					"end_date": end,
					"posting_date": start,
					"status": "Unpaid",
				}
			).db_insert()
			dle_name = f"DLE-TRE-{month_num}-{self.tag}"
			frappe.get_doc(
				{
					"doctype": "Debt Ledger Entry",
					"name": dle_name,
					"service_contract": contract_name,
					"entry_type": "Monthly Fee",
					"billing_period": f"{month_num:02d}-2026",
					"due_date": end + timedelta(days=1),
					"amount": amount,
					"outstanding_amount": amount,
					"paid_amount": 0,
					"status": "Unpaid",
					"reference_doctype": "Monthly Bill",
					"reference_name": bill_name,
				}
			).db_insert()
			return dle_name

		# 1. Submit Payment Receipt while enable_treasury == 0 -> succeeds, 0 TLE rows.
		self.assertFalse(is_treasury_enabled())
		dle1 = make_debt(1, 150.0)
		pr1 = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": contract_name,
				"subscriber": sub.name,
				"full_name": sub.full_name,
				"payment_date": "2026-02-10",
				"mode_of_payment": "Cash",
				"payment_items": [
					{
						"payment_concept": "Monthly Fee",
						"debt_ledger_entry": dle1,
						"billing_period": "01-2026",
						"amount": 150.0,
					}
				],
			}
		)
		pr1.flags.ignore_links = True
		pr1.insert(ignore_permissions=True)
		pr1.submit()
		self.assertEqual(pr1.docstatus, 1)
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), 0)

		# 2. Enable Treasury -> Payment Receipt without an open Cash Session is rejected;
		# once cashier opens a valid Cash Session, Payment Receipt posts Payment Receipt Cash (+150.00) into TLE.
		mgr = self._create_user("mgr6", ["Treasury Manager"])
		cashier = self._create_user("csh6", ["Collections User"])
		self._create_collection_user(cashier)
		cp = self._create_collection_point("AutonomyPoint")
		self._enable_treasury()
		frappe.set_user(mgr)
		self._confirm_opening_balance("Collection Point", cp.name, 200)
		tle_after_ob = frappe.db.count("Treasury Ledger Entry")
		self.assertEqual(tle_after_ob, 1)

		frappe.set_user("Administrator")
		dle2 = make_debt(2, 150.0)
		pr2_blocked = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": contract_name,
				"subscriber": sub.name,
				"full_name": sub.full_name,
				"payment_date": "2026-03-10",
				"mode_of_payment": "Cash",
				"payment_items": [
					{
						"payment_concept": "Monthly Fee",
						"debt_ledger_entry": dle2,
						"billing_period": "02-2026",
						"amount": 150.0,
					}
				],
			}
		)
		pr2_blocked.flags.ignore_links = True
		pr2_blocked.insert(ignore_permissions=True)
		with self.assertRaises(Exception):
			pr2_blocked.submit()

		frappe.set_user(cashier)
		sess_res = open_cash_session(cp.name, counted_opening_cash=200)
		sess = frappe.get_doc("Cash Session", sess_res["name"])

		pr2 = frappe.get_doc("Payment Receipt", pr2_blocked.name)
		pr2.submit()
		self.assertEqual(pr2.docstatus, 1)
		self.assertEqual(pr2.cash_session, sess.name)
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), tle_after_ob + 1)

		# 3. Atomicity: mid-operation failure during session closure rolls back TLE & session status via savepoint.
		tle_before_failed_close = frappe.db.count("Treasury Ledger Entry")
		frappe.db.savepoint("before_failed_close")
		try:
			with patch(
				"qota.treasury.doctype.cash_session.cash_session.create_reconciliation_item",
				side_effect=RuntimeError("Simulated mid-closure failure"),
			):
				with self.assertRaises(RuntimeError):
					close_session(
						sess.name,
						counted_closing_cash=330,
						closing_difference_reason="Simulated failure test",
					)
				frappe.db.rollback(save_point="before_failed_close")
		finally:
			pass

		sess.reload()
		self.assertEqual(sess.status, "Open")
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), tle_before_failed_close)
		self.assertEqual(frappe.db.count("Treasury Reconciliation Item"), 0)


if __name__ == "__main__":
	connect_disposable_site()
	try:
		unittest.main()
	finally:
		frappe.destroy()

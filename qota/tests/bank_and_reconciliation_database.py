# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Focused regressions on a connected site. All fixtures stay inside a rollback boundary."""

import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import frappe

from qota.collections.doctype.bank_account.bank_account import synchronize_bank_identities
from qota.collections.doctype.bank_deposit import bank_deposit
from qota.common.dates import local_today
from qota.common.transactions import isolated_savepoint
from qota.roles import _legacy_manager_grant
from qota.treasury.doctype.cash_count_denomination.cash_count_denomination import CashCountDenomination
from qota.treasury.doctype.currency_denomination.currency_denomination import get_active_denominations


class BankAndReconciliationTests(unittest.TestCase):
	def setUp(self):
		if not getattr(frappe.local, "site", None):
			self.skipTest("Requires a connected Frappe test transaction")
		scope = isolated_savepoint("bank_reconciliation_tests")
		scope.__enter__()
		self.addCleanup(scope.__exit__, RuntimeError, RuntimeError("Discard test fixtures"), None)
		self.tag = uuid4().hex

	def test_only_the_complete_legacy_override_matches(self):
		created = datetime(2026, 3, 1)
		row = frappe._dict(
			role="System Manager",
			idx=1,
			permlevel=0,
			docstatus=0,
			creation=created,
			modified=created,
			owner="operator",
			modified_by="operator",
		)
		row.update(
			dict.fromkeys("read write create delete submit cancel report export share print email".split(), 1)
		)
		self.assertTrue(_legacy_manager_grant("Payment Receipt", [row]))
		self.assertFalse(_legacy_manager_grant("Service Contract", [row]))
		self.assertTrue(_legacy_manager_grant("Service Contract", [frappe._dict(row, amend=1)]))
		self.assertFalse(_legacy_manager_grant("Bank Account", [row]))
		self.assertFalse(_legacy_manager_grant("Payment Receipt", [row, row]))
		for change in (
			dict(if_owner=1),
			dict(cancel=0),
			dict(permlevel=1),
			dict(role="Auditor"),
			dict(mask=1),
			dict(modified=created + timedelta(days=1)),
		):
			self.assertFalse(_legacy_manager_grant("Payment Receipt", [frappe._dict(row, **change)]))

	def bank(self, number, bank="Test Bank"):
		return frappe.get_doc(
			{
				"doctype": "Bank Account",
				"bank_name": bank,
				"account_number": number,
				"account_name": uuid4().hex,
				"account_type": "Savings",
				"enabled": 1,
			}
		).insert()

	def test_disabled_identity_and_significant_digits(self):
		first = self.bank("00-" + self.tag)
		first.enabled = 0
		first.save()
		self.bank(first.account_number, "Second Bank")
		second = self.bank("0-" + self.tag)
		with self.assertRaises(frappe.UniqueValidationError):
			self.bank("  " + first.account_number, " TEST   bank ")
		second.account_number = first.account_number
		with self.assertRaises(frappe.UniqueValidationError):
			second.save()
		with self.assertRaises(frappe.PermissionError):
			first.db_set("identity_key", None)
		first.reload()
		self.assertEqual(first.account_number, "00-" + self.tag)

	def test_colliding_history_stops_before_backfill(self):
		rows = [frappe._dict(name=n, bank_name="Bank", account_number="001") for n in ("a", "b")]
		with (
			patch.object(frappe.db, "get_values", return_value=rows),
			patch.object(frappe.db, "set_value") as write,
		):
			with self.assertRaises(frappe.ValidationError):
				synchronize_bank_identities()
			write.assert_not_called()

	def opening(self, account):
		frappe.get_doc(
			{
				"doctype": "Treasury Opening Balance",
				"target_type": account.doctype,
				"target_name": account.name,
				"posting_date": local_today(),
				"opening_amount": 0,
				"cutoff_date": local_today(),
				"cutoff_reference": self.tag,
				"justification": "Test opening",
			}
		).insert().submit()

	def test_rejection_and_unused_cancellation(self):
		account = self.bank(self.tag)
		active = frappe.db.get_single_value("Treasury Settings", "enable_treasury")
		if active:
			self.opening(account)
		for action, expected in (("reject", "Rejected"), ("cancel", "Cancelled")):
			name = bank_deposit.create_bank_deposit(
				account.name,
				str(local_today()),
				action + self.tag,
				10,
				request_id=uuid4().hex,
			)["name"]
			bank_deposit.submit_bank_deposit(name, confirm_directly=False, request_id=uuid4().hex)
			if action == "cancel":
				bank_deposit.confirm_bank_deposit(
					name,
					same_day_cutoff_classification="After Cutoff",
					cutoff_determination_note="Test after opening",
					request_id=uuid4().hex,
				)
			command = getattr(bank_deposit, action + "_bank_deposit")
			request = uuid4().hex
			with self.assertRaises(frappe.ValidationError):
				command(name, " ", request_id=request)
			with patch.object(bank_deposit, "_persist_internal_fields", side_effect=RuntimeError):
				with self.assertRaises(RuntimeError):
					command(name, "Test reason", request_id=request)
			self.assertEqual(frappe.db.get_value("Bank Deposit", name, "docstatus"), 1)
			command(name, "Test reason", request_id=request)
			self.assertTrue(command(name, "Test reason", request_id=request)["idempotent_replay"])
			doc = frappe.get_doc("Bank Deposit", name)
			self.assertEqual((doc.docstatus, doc.status, doc.available_balance), (2, expected, 0))
			self.assertFalse(doc.active_reference_key)
			self.assertEqual(bool(doc.reversal_ledger_entry), bool(active and action == "cancel"))

	def test_denomination_transition_scope(self):
		settings = frappe.get_single("Treasury Settings")
		if not settings.enable_treasury or settings.cash_count_mode != "By Denomination":
			self.skipTest("Requires active denomination counts")
		denominations = get_active_denominations()
		if not denominations:
			self.skipTest("Requires an active denomination")
		account = frappe.get_doc(
			{
				"doctype": "Treasury Account",
				"account_name": self.tag,
				"account_type": "Main Cash",
				"enabled": 1,
			}
		).insert()
		self.opening(account)
		doc = frappe.get_doc(
			{
				"doctype": "Treasury Account Reconciliation",
				"target_type": account.doctype,
				"target_name": account.name,
				"denominations": [{"denomination": denominations[0].name, "quantity": 1}],
			}
		).insert()
		doc.denominations[0].quantity = 2
		doc.save()
		row = doc.denominations[0]
		with patch.object(CashCountDenomination, "db_update", side_effect=RuntimeError):
			with self.assertRaises(RuntimeError), isolated_savepoint("failed_count"):
				doc.submit()
		with self.assertRaises(frappe.PermissionError):
			row.db_update()
		doc = frappe.get_doc(doc.doctype, doc.name)
		doc.submit()
		doc.reload()
		self.assertEqual(doc.observed_balance, 2 * doc.denominations[0].denomination_value)
		with self.assertRaises(frappe.PermissionError):
			doc.denominations[0].db_update()
		doc.denominations[0].quantity = 3
		with self.assertRaises(frappe.PermissionError):
			doc.save()
		doc.reload()
		doc.cancellation_reason = "Test cancellation"
		doc.cancel()
		doc.reload()
		self.assertEqual((doc.status, doc.denominations[0].docstatus), ("Cancelled", 2))

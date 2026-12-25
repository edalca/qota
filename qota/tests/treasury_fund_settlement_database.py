# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Named MariaDB checks for institutional fund settlements."""

import json
import os
import unittest
import uuid
from collections import defaultdict
from decimal import Decimal
from unittest.mock import patch

import frappe

from qota.common.dates import local_today
from qota.billing.doctype.billing_settings.billing_settings import get_institutional_currency
from qota.tests.treasury_concurrency_database import _run_two_threads_isolated
from qota.treasury.doctype.cash_session.cash_session import close_session, open_cash_session
from qota.treasury.doctype.expense_receipt.expense_receipt import ExpenseReceipt
from qota.treasury.doctype.fund_advance.fund_advance import cancel_fund_advance
from qota.treasury.doctype.fund_settlement.fund_settlement import (
	FundSettlement,
	cancel_fund_settlement,
	receive_return_and_submit,
	request_complementary_advance,
)
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import get_container_balances
from qota.treasury.doctype.treasury_transfer.treasury_transfer import accept_transfer, cancel_pending_transfer
from qota.treasury.report.monitor import get_treasury_monitor


class TreasuryFundSettlementDatabaseTests(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		site = os.environ.get("QOTA_TEST_SITE")
		if not site or site == "qota.localhost":
			raise RuntimeError("Configure a disposable QOTA_TEST_SITE before running these tests.")
		if not getattr(frappe.local, "site", None):
			frappe.init(site=site, sites_path="/home/frappe/frappe-bench/sites")
			frappe.connect()
			cls.addClassCleanup(frappe.destroy)
		if frappe.local.site != site:
			raise RuntimeError("The connected site is not the designated disposable site.")

	def setUp(self):
		frappe.set_user("Administrator")
		frappe.local.lang = "en"
		frappe.db.rollback()
		self.addCleanup(self._rollback)
		self.tag = uuid.uuid4().hex[:10]
		self.origin = self._account("origin")
		self.alternate = self._account("alternate")
		self.beneficiary = frappe.get_doc({
			"doctype": "Treasury Beneficiary", "beneficiary_name": f"Beneficiary {self.tag}",
			"beneficiary_type": "Individual", "enabled": 1,
		}).insert().name
		self.category = frappe.get_doc({
			"doctype": "Expense Category", "category_name": f"Materials {self.tag}", "is_active": 1,
		}).insert().name
		settings = frappe.get_single("Billing Settings")
		settings.default_currency = get_institutional_currency()
		settings.company_name = settings.company_name or "Treasury Test Institution"
		settings.water_service_label = settings.water_service_label or "Water"
		settings.save()
		settings = frappe.get_single("Treasury Settings")
		settings.enable_treasury = 1
		settings.cash_count_mode = "Total Amount"
		settings.allow_multiple_fund_advances = 0
		settings.fund_advance_settlement_days = 30
		settings.save()
		self.cycle = settings.current_enablement_cycle
		for account in (self.origin, self.alternate):
			frappe.get_doc({
				"doctype": "Treasury Opening Balance", "target_type": "Treasury Account", "target_name": account,
				"opening_amount": 10000, "justification": "Initial balance for fund settlement tests",
				"posting_date": local_today(),
			}).insert().submit()

	def _rollback(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.clear_document_cache("Treasury Settings", "Treasury Settings")

	def _account(self, label):
		return frappe.get_doc({
			"doctype": "Treasury Account", "account_name": f"{label} {self.tag}",
			"account_type": "Main Cash", "enabled": 1,
			"allow_fund_advances": 1, "fund_advance_limit": 10000,
		}).insert().name

	def _beneficiary(self, label):
		return frappe.get_doc({
			"doctype": "Treasury Beneficiary", "beneficiary_name": f"{label} {self.tag}",
			"beneficiary_type": "Individual", "enabled": 1,
		}).insert().name

	def _draft(self, amount, *, origin=None, beneficiary=None):
		return frappe.get_doc({
			"doctype": "Fund Advance", "treasury_beneficiary": beneficiary or self.beneficiary,
			"origin_type": "Treasury Account", "origin_name": origin or self.origin,
			"amount": amount, "posting_date": local_today(), "purpose": "Purchase materials",
		}).insert()

	def _advance(self, amount=5000, **kwargs):
		return self._draft(amount, **kwargs).submit().reload()

	def _policy(self, name=None, *, limit=10000, enabled=1, multiple=0, kind="Treasury Account"):
		return frappe.get_doc(kind, name or self.origin).update({
			"allow_fund_advances": enabled, "allow_multiple_pending_fund_advances": multiple,
			"fund_advance_limit": limit,
		}).save()

	def _capacity(self, name=None):
		return next(row for row in get_treasury_monitor()["capacity"] if row["name"] == (name or self.origin))

	def _expense(self, advance, amount):
		return frappe.get_doc({
			"doctype": "Expense Receipt", "funding_source_type": "Fund Advance", "fund_advance": advance.name,
			"treasury_beneficiary": self.beneficiary, "expense_category": self.category,
			"amount": amount, "payment_method": "Cash", "posting_date": local_today(), "description": "Materials purchased",
		}).insert().submit().reload()

	def _settlement(self, advance, *receipts, settlement_type="Total", amount=None, return_destination=None, reference=None):
		return frappe.get_doc({
			"doctype": "Fund Settlement", "fund_advance": advance.name, "posting_date": local_today(),
			"settlement_type": settlement_type, "settlement_amount": amount,
			"expenses": [{"expense_receipt": receipt.name} for receipt in receipts],
			"return_destination_type": "Treasury Account" if return_destination else None,
			"return_destination_name": return_destination, "return_reference": reference,
		}).insert()

	def _assert_balance(self, account, amount):
		balance = get_container_balances("Treasury Account", account, self.cycle)
		self.assertEqual(balance["physical_balance"], Decimal(amount))
		self.assertEqual(balance["available_balance"], Decimal(amount))

	def _expect_rejection(self, message, operation, *, exception=frappe.ValidationError):
		frappe.db.savepoint("expected_fund_rejection")
		with self.assertRaisesRegex(exception, message):
			operation()
		frappe.db.rollback(save_point="expected_fund_rejection")

	def _return_entry(self, settlement):
		return frappe.get_doc("Treasury Ledger Entry", settlement.reload().return_ledger_entry)

	def _cashier_point(self):
		point = frappe.get_doc({
			"doctype": "Collection Point", "point_name": f"Point {self.tag}",
			"access_mode": "Open Access", "enabled": 1,
		}).insert().name
		frappe.get_doc({"doctype": "Collection User", "user": "Administrator", "enabled": 1}).insert()
		frappe.get_doc({
			"doctype": "Treasury Opening Balance", "target_type": "Collection Point", "target_name": point,
			"opening_amount": 1000, "justification": "Initial point balance", "posting_date": local_today(),
		}).insert().submit()
		return point

	def _point_advance(self, point, amount, *, beneficiary=None):
		return frappe.get_doc({
			"doctype": "Fund Advance", "treasury_beneficiary": beneficiary or self.beneficiary,
			"origin_type": "Collection Point", "origin_name": point, "amount": amount,
			"purpose": "Purchase supplies", "posting_date": local_today(),
		}).insert()

	def test_5000_expense_settles_5000_without_second_disbursement(self):
		advance = self._advance()
		expense = self._expense(advance, 5000)
		self._assert_balance(self.origin, 5000)
		self.assertFalse(expense.treasury_ledger_entry)
		settlement = self._settlement(advance, expense).submit().reload()
		self.assertEqual((settlement.advance_applied, settlement.expense_total), (5000, 5000))
		self.assertEqual(expense.reload().fund_settlement, settlement.name)
		self.assertEqual((advance.reload().status, advance.pending_amount), ("Settled", 0))
		self._assert_balance(self.origin, 5000)
		self.assertFalse(frappe.db.exists("Treasury Ledger Entry", {"reference_name": settlement.name}))

	def test_5800_requires_one_discharged_complement_of_800_from_another_account(self):
		advance = self._advance()
		expense = self._expense(advance, 5800)
		settlement = self._settlement(advance, expense)
		self._expect_rejection("Create and disburse", lambda: settlement.reload().submit())
		name = request_complementary_advance(settlement.name)
		self.assertEqual(request_complementary_advance(settlement.name), name)
		complement = frappe.get_doc("Fund Advance", name)
		self.assertEqual((complement.amount, complement.treasury_beneficiary, complement.complement_for), (800, self.beneficiary, settlement.name))
		self.assertEqual(complement.docstatus, 0)
		self._assert_balance(self.alternate, 10000)
		self._expect_rejection("must be fully disbursed", lambda: settlement.reload().submit())
		complement.origin_type = "Treasury Account"
		complement.origin_name = self.alternate
		complement.save().submit()
		settlement.reload().submit().reload()
		self.assertEqual(settlement.complementary_advance, complement.name)
		self.assertEqual((advance.reload().pending_amount, complement.reload().pending_amount), (0, 0))
		self.assertEqual(frappe.db.count("Treasury Ledger Entry", {"reference_name": complement.name}), 1)
		self.assertEqual(request_complementary_advance(settlement.name), complement.name)
		self._assert_balance(self.origin, 5000)
		self._assert_balance(self.alternate, 9200)

	def test_4200_expense_requires_explicit_receipt_of_800_at_another_destination(self):
		advance = self._advance()
		expense = self._expense(advance, 4200)
		settlement = self._settlement(advance, expense, return_destination=self.alternate, reference=self.tag)
		self._expect_rejection("Use Receive Return and Submit", lambda: settlement.reload().submit())
		self._expect_rejection("must match the exact return", lambda: receive_return_and_submit(settlement.name, 799))
		self._assert_balance(self.alternate, 10000)
		self.assertEqual(advance.reload().pending_amount, 5000)
		self.assertEqual(receive_return_and_submit(settlement.name, 800), settlement.name)
		self.assertEqual(receive_return_and_submit(settlement.name, 800), settlement.name)
		ledger = self._return_entry(settlement)
		self.assertEqual((ledger.movement_type, ledger.physical_delta), ("Fund Settlement Return", 800))
		self.assertEqual((ledger.counterparty_name, settlement.return_received_by), (self.beneficiary, "Administrator"))
		self.assertEqual((settlement.fund_advance, advance.reload().pending_amount), (advance.name, 0))
		self.assertEqual(frappe.db.count("Treasury Ledger Entry", {"reference_name": settlement.name}), 1)
		self.assertFalse(frappe.db.exists("Income Receipt", {"treasury_beneficiary": self.beneficiary}))
		self._assert_balance(self.origin, 5000)
		self._assert_balance(self.alternate, 10800)

	def test_total_settlement_cannot_leave_a_submitted_expense_unclaimed(self):
		advance = self._advance(100)
		omitted = self._expense(advance, 20)
		selected = self._expense(advance, 100)
		with self.assertRaises(frappe.ValidationError):
			self._settlement(advance, selected).submit()
		self.assertEqual(advance.reload().pending_amount, 100)
		for expense in (omitted, selected):
			self.assertFalse(expense.reload().fund_settlement)

	def test_direct_expense_cancellation_preserves_the_original_amount(self):
		from qota.treasury.doctype.expense_receipt.expense_receipt import cancel_expense_receipt_with_reason

		doc = frappe.get_doc({
			"doctype": "Expense Receipt", "posting_date": local_today(), "expense_category": self.category,
			"treasury_beneficiary": self.beneficiary, "funding_source_type": "Treasury Account",
			"treasury_account": self.origin, "payment_method": "Cash", "amount": 10, "description": "Travel",
		}).insert().submit().reload()
		doc.amount = 90
		doc.cancellation_reason = "Correction"
		with self.assertRaises(frappe.PermissionError):
			doc.cancel()
		self.assertEqual((doc.reload().docstatus, doc.amount), (1, 10))
		self._assert_balance(self.origin, 9990)
		cancel_expense_receipt_with_reason(doc.name, "Correction")
		self._assert_balance(self.origin, 10000)
		self.assertEqual(doc.reload().docstatus, 2)
		self.assertEqual(frappe.db.get_value("Treasury Ledger Entry", doc.reversal_ledger_entry, "reverses_entry"),
			doc.treasury_ledger_entry)

	def test_partial_settlement_rejects_reused_expense_and_can_close_remaining_portion(self):
		advance = self._advance()
		first = self._expense(advance, 3000)
		competing = self._settlement(advance, first, settlement_type="Partial", amount=3000)
		self._settlement(advance, first, settlement_type="Partial", amount=3000).submit()
		self.assertEqual((advance.reload().status, advance.pending_amount), ("Partially Settled", 2000))
		self._expect_rejection("less than the pending", lambda: competing.reload().submit())
		self._expect_rejection("not available", lambda: self._settlement(advance, first))
		second = self._expense(advance, 1200)
		last = self._settlement(advance, second, return_destination=self.alternate, reference=self.tag)
		receive_return_and_submit(last.name, 800)
		self.assertEqual((advance.reload().status, advance.pending_amount), ("Settled", 0))
		cancel_fund_settlement(last.name, "Return reversed in the receiving account")
		self.assertEqual((advance.reload().status, advance.pending_amount), ("Partially Settled", 2000))
		self.assertFalse(second.reload().fund_settlement)
		self._assert_balance(self.alternate, 10000)

	def test_does_not_allow_a_second_open_ordinary_advance_or_duplicate_return_reference(self):
		first = self._advance()
		self._expect_rejection("already has a pending", self._advance)
		returned = self._settlement(first, return_destination=self.alternate, reference=self.tag)
		receive_return_and_submit(returned.name, 5000)
		second = self._advance(1000)
		duplicate = self._settlement(second, return_destination=self.alternate, reference=self.tag.upper())
		self._expect_rejection("already recorded", lambda: receive_return_and_submit(duplicate.name, 1000))
		self.assertEqual(second.reload().pending_amount, 1000)
		self._assert_balance(self.alternate, 15000)

	def test_recipient_needs_native_access_to_destination_but_not_historical_origin(self):
		advance = self._advance()
		user = frappe.get_doc({
			"doctype": "User", "email": f"receiver-{self.tag}@example.invalid", "first_name": "Receiver",
			"enabled": 1, "user_type": "System User", "send_welcome_email": 0,
			"roles": [{"role": "Treasury User"}],
		}).insert().name
		frappe.get_doc({
			"doctype": "User Permission", "user": user, "allow": "Treasury Account",
			"for_value": self.alternate, "apply_to_all_doctypes": 1,
		}).insert()
		frappe.clear_cache(user=user)
		blocked = self._settlement(advance, return_destination=self.origin, reference=f"blocked-{self.tag}")
		allowed = self._settlement(advance, return_destination=self.alternate, reference=self.tag)
		frappe.set_user(user)
		self.assertTrue(frappe.has_permission("Fund Settlement", "submit", doc=blocked))
		self.assertFalse(frappe.has_permission("Treasury Account", "read", doc=self.origin))
		frappe.db.savepoint("rejected_destination")
		with self.assertRaises(frappe.PermissionError):
			receive_return_and_submit(blocked.name, 5000)
		frappe.db.rollback(save_point="rejected_destination")
		self.assertEqual(blocked.reload().docstatus, 0)
		self.assertFalse(blocked.return_ledger_entry)
		receive_return_and_submit(allowed.name, 5000)
		self.assertEqual(allowed.reload().return_received_by, user)
		self._assert_balance(self.alternate, 15000)

	def test_collection_point_issue_requires_settings_current_session_and_available_cash(self):
		point = self._cashier_point()
		advance = self._point_advance(point, 1200)
		self._expect_rejection("No Open Cash Session", lambda: advance.reload().submit())
		session = open_cash_session(point, counted_opening_cash=1000)["name"]
		self._expect_rejection("disabled for this cash origin", lambda: advance.reload().submit())
		self._policy(point, kind="Collection Point")
		self._expect_rejection("Insufficient available funds", lambda: advance.reload().submit())
		advance.reload()
		advance.amount = 800
		advance.save().submit().reload()
		entry = frappe.get_doc("Treasury Ledger Entry", advance.treasury_ledger_entry)
		self.assertEqual((advance.origin_session, entry.cash_session, entry.physical_delta), (session, session, -800))
		settlement = frappe.get_doc({
			"doctype": "Fund Settlement", "fund_advance": advance.name, "posting_date": local_today(),
			"return_destination_type": "Collection Point", "return_destination_name": point,
			"return_reference": self.tag,
		}).insert()
		receive_return_and_submit(settlement.name, 800)
		self.assertEqual(self._return_entry(settlement).cash_session, session)
		self.assertEqual(get_container_balances("Collection Point", point, self.cycle)["physical_balance"], 1000)

	def test_origin_limits_are_cumulative_and_restore_only_on_effective_settlement(self):
		self._expect_rejection("zero or greater", lambda: self._policy(limit=-1, enabled=0))
		self._expect_rejection("positive outstanding limit", lambda: self._policy(limit=0))
		self._policy(limit=0, enabled=0)
		# Simulate an older origin with an enabled flag and an empty limit.
		frappe.db.set_value("Treasury Account", self.origin, "allow_fund_advances", 1)
		self._expect_rejection("remaining fund advance capacity", lambda: self._advance(1))
		self._policy(limit=5000, multiple=1)
		total_movements = frappe.db.count("Treasury Ledger Entry")
		first = self._advance(3500)
		other = self._beneficiary("Second purchaser")
		self._expect_rejection("remaining fund advance capacity", lambda: self._advance("1500.01", beneficiary=other))
		second = self._advance(1500, beneficiary=other)
		self.assertTrue(self._capacity()["no_capacity"])
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), total_movements + 2)
		self._policy(limit=3000, multiple=1)
		row = self._capacity()
		self.assertTrue(row["over_limit"])
		self.assertEqual((Decimal(row["remaining"]), Decimal(row["utilization"]) > 100), (0, True))
		partial = self._settlement(first, self._expense(first, 2500), settlement_type="Partial", amount=2500)
		self.assertEqual(Decimal(self._capacity()["outstanding"]), 5000)
		partial.submit()
		self.assertEqual(Decimal(self._capacity()["remaining"]), 500)
		self._policy(limit=3000, enabled=0, multiple=1)
		self.assertFalse(self._capacity()["enabled"])
		self._expect_rejection("disabled for this cash origin", lambda: self._advance(1))
		self.assertEqual((second.reload().pending_amount, first.reload().pending_amount), (1500, 1000))
		last = self._settlement(first, return_destination=self.alternate, reference=self.tag)
		receive_return_and_submit(last.name, 1000)
		self.assertEqual((first.reload().pending_amount, Decimal(self._capacity()["remaining"])), (0, 1500))
		self._assert_balance(self.origin, 5000)
		self._assert_balance(self.alternate, 11000)

	def test_ordinary_origin_and_beneficiary_rules_are_independent(self):
		self._advance(100)
		other = self._beneficiary("Second purchaser")
		self._expect_rejection("cash origin already has", lambda: self._advance(100, beneficiary=other))
		self._expect_rejection("Beneficiary .* already has", lambda: self._advance(100, origin=self.alternate))
		self._policy(multiple=1)
		self._advance(100, beneficiary=other)
		settings = frappe.get_single("Treasury Settings")
		settings.allow_multiple_fund_advances = 1
		settings.save()
		self._advance(100)
		self._advance(100, origin=self.alternate)
		self._expect_rejection("cash origin already has", lambda: self._advance(100, origin=self.alternate, beneficiary=other))
		settings.reload()
		settings.enable_treasury = 0
		self._expect_rejection("Fund Advance", settings.save)

	def test_cash_session_reopening_keeps_outstanding_capacity(self):
		point = self._cashier_point()
		self._policy(point, limit=500, multiple=1, kind="Collection Point")
		session = open_cash_session(point, counted_opening_cash=1000)["name"]
		self._point_advance(point, 450).submit()
		close_session(session, counted_closing_cash=550)
		reopened = open_cash_session(point, counted_opening_cash=550)["name"]
		self.assertNotEqual(reopened, session)
		self.assertEqual(Decimal(self._capacity(point)["remaining"]), 50)
		draft = self._point_advance(point, "50.01", beneficiary=self._beneficiary("Other point purchaser"))
		self._expect_rejection("remaining fund advance capacity", lambda: draft.reload().submit())

	def test_bank_cannot_disburse_or_receive_a_new_return(self):
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc({
				"doctype": "Treasury Account", "account_name": f"BadBank {self.tag}",
				"account_type": "Bank", "enabled": 1,
			}).insert()
		bank = frappe.get_doc({
			"doctype": "Bank Account", "account_name": f"Bank {self.tag}",
			"bank_name": "Test Bank", "account_number": f"BA-{self.tag[:8]}", "enabled": 1,
		}).insert().name
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc({
				"doctype": "Fund Advance",
				"posting_date": frappe.utils.today(),
				"origin_type": "Bank Account",
				"origin_name": bank,
				"beneficiary": self.beneficiary,
				"amount": 100,
				"purpose": "Bank origin rejected",
				"due_date": frappe.utils.today(),
			}).insert()
		advance = self._advance(100)
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc({
				"doctype": "Fund Settlement",
				"posting_date": frappe.utils.today(),
				"fund_advance": advance.name,
				"returned_amount": 100,
				"return_destination_type": "Bank Account",
				"return_destination_name": bank,
				"return_reference": self.tag,
			}).insert()

	def test_historical_bank_advance_can_be_settled_at_a_cash_destination(self):
		advance = self._advance(100)
		# Model the recorded origin type of a disbursement made before the cash-only rule on this disposable database.
		frappe.db.sql("UPDATE `tabTreasury Account` SET account_type = 'Bank' WHERE name = %s", (self.origin,))
		self.assertNotIn(self.origin, [row["name"] for row in get_treasury_monitor()["capacity"]])
		settlement = self._settlement(advance, return_destination=self.alternate, reference=self.tag)
		receive_return_and_submit(settlement.name, 100)
		self.assertEqual((advance.reload().origin_name, advance.pending_amount), (self.origin, 0))
		self.assertEqual(self._return_entry(settlement).container_name, self.alternate)

	def test_complement_checks_limit_and_cash_but_ignores_ordinary_counts(self):
		self._advance(9500, origin=self.alternate, beneficiary=self._beneficiary("Other cash office purchaser"))
		original = self._advance(1000)
		settlement = self._settlement(original, self._expense(original, 1500))
		complement = frappe.get_doc("Fund Advance", request_complementary_advance(settlement.name))
		complement.origin_type = "Treasury Account"
		complement.origin_name = self.alternate
		complement.save()
		self._policy(self.alternate, limit=9999)
		self._expect_rejection("remaining fund advance capacity", lambda: complement.reload().submit())
		self._policy(self.alternate, limit=10000, enabled=0)
		self._expect_rejection("disabled for this cash origin", lambda: complement.reload().submit())
		self._policy(self.alternate, limit=10000)
		transfer = self._transfer("Treasury Account", self.alternate, "Treasury Account", self.origin, 100)
		self._expect_rejection("Insufficient available funds", lambda: complement.reload().submit())
		cancel_pending_transfer(transfer, "Test transfer did not move", True)
		complement.reload().submit()
		self.assertTrue(self._capacity(self.alternate)["no_capacity"])
		settlement.reload().submit()
		self.assertEqual((original.reload().pending_amount, complement.reload().pending_amount), (0, 0))
		self.assertEqual(Decimal(self._capacity(self.alternate)["remaining"]), 500)

	def test_concurrent_disbursements_recheck_capacity_and_beneficiary(self):
		if os.environ.get("QOTA_TEST_FUND_CONCURRENCY") != "1":
			self.skipTest("Requires committed fixtures on a disposable site.")
		self._policy(limit=500, multiple=1)
		other = self._beneficiary("Concurrent purchaser")
		same_origin = (self._draft(300), self._draft(300, beneficiary=other))
		same_beneficiary = (self._draft(100), self._draft(100, origin=self.alternate))
		frappe.db.commit()
		for drafts, message in (
			(same_origin, "remaining fund advance capacity"),
			(same_beneficiary, "already has a pending Fund Advance"),
		):
			# Finish the first race before setting up a neutral beneficiary scope
			# for the second. Both requests use independent MariaDB connections.
			if drafts == same_beneficiary:
				winner = next(doc for doc in same_origin if doc.reload().docstatus == 1)
				cancel_fund_advance(winner.name, "Reset first concurrent fixture")
				frappe.db.commit()
			results = _run_two_threads_isolated(
				frappe.local.site,
				lambda: frappe.get_doc("Fund Advance", drafts[0].name).submit().name,
				lambda: frappe.get_doc("Fund Advance", drafts[1].name).submit().name,
			)
			self.assertEqual(len([value for status, value in results if status == "ok"]), 1, results)
			failure, = [value for status, value in results if status == "err"]
			self.assertTrue(issubclass(failure[0], frappe.ValidationError), results)
			self.assertIn(message, failure[1])
			frappe.db.rollback()

	def test_concurrent_insert_and_submit_shares_the_origin_limit(self):
		if os.environ.get("QOTA_TEST_FUND_CONCURRENCY") != "1":
			self.skipTest("Requires committed fixtures on a disposable site.")
		self._policy(limit=500, multiple=1)
		other = self._beneficiary("Concurrent new purchaser")
		frappe.db.commit()
		results = _run_two_threads_isolated(
			frappe.local.site,
			lambda: self._advance(300).name,
			lambda: self._advance(300, beneficiary=other).name,
		)
		self.assertEqual(len([value for status, value in results if status == "ok"]), 1, results)
		failure, = [value for status, value in results if status == "err"]
		self.assertTrue(issubclass(failure[0], frappe.ValidationError), results)
		self.assertIn("remaining fund advance capacity", failure[1])

	def test_cash_closing_breakdown_matches_ledger_and_renders_historical_summary(self):
		point = self._cashier_point()
		self._policy(point, kind="Collection Point")
		session = open_cash_session(point, counted_opening_cash=1000)["name"]
		cancelled_advance = self._point_advance(point, 600).submit()
		cancel_fund_advance(cancelled_advance.name, "Beneficiary returned the full disbursement")
		advance = self._point_advance(point, 700).submit()
		settlement = frappe.get_doc({
			"doctype": "Fund Settlement", "fund_advance": advance.name, "posting_date": local_today(),
			"return_destination_type": "Collection Point", "return_destination_name": point,
			"return_reference": self.tag,
		}).insert()
		receive_return_and_submit(settlement.name, 700)
		cancel_fund_settlement(settlement.name, "Return was reversed at the collection point")
		user = frappe.get_doc({
			"doctype": "User", "email": f"cash-closing-{self.tag}@example.invalid", "first_name": "Treasury Receiver",
			"enabled": 1, "user_type": "System User", "send_welcome_email": 0,
			"roles": [{"role": "Treasury Manager"}],
		}).insert().name
		outgoing = self._transfer("Collection Point", point, "Treasury Account", self.origin, 200)
		frappe.set_user(user)
		accept_transfer(outgoing, 200)
		incoming = self._transfer("Treasury Account", self.alternate, "Collection Point", point, 100)
		frappe.set_user("Administrator")
		accept_transfer(incoming, 100)
		unmoved = self._transfer("Collection Point", point, "Treasury Account", self.origin, 25)
		cancel_pending_transfer(unmoved, "Funds remained at the collection point", True)
		close_session(session, counted_closing_cash=200)
		doc = frappe.get_doc("Cash Session", session)
		snapshot = json.loads(doc.closing_snapshot_json)
		movements = snapshot["cash_movements_summary"]
		ledger = defaultdict(Decimal)
		for row in frappe.get_all("Treasury Ledger Entry", filters={"cash_session": session}, fields=["movement_type", "physical_delta"]):
			ledger[row.movement_type] += Decimal(str(row.physical_delta))
		cases = (
			("transfer_inflows", "Transfer In", 100, "Cash Received in Treasury Transfers"),
			("transfer_outflows", "Transfer Out", 200, "Cash Sent in Treasury Transfers"),
			("fund_advance_disbursements", "Fund Advance Disbursement", -1300, "Fund Advance Disbursements"),
			("fund_advance_reversals", "Fund Advance Reversal", 600, "Fund Advance Reversals"),
			("fund_settlement_returns", "Fund Settlement Return", 700, "Fund Settlement Returns"),
			("fund_settlement_return_reversals", "Fund Settlement Return Reversal", -700, "Fund Settlement Return Reversals"),
		)
		html = frappe.get_print("Cash Session", session, print_format="Cash Session Closing")
		for key, movement_type, expected, label in cases:
			factor = -1 if movement_type == "Transfer Out" else 1
			self.assertEqual(Decimal(movements[key]), factor * ledger[movement_type])
			self.assertEqual(Decimal(movements[key]), expected)
			self.assertIn(label, html)
			movements.pop(key)
		self.assertEqual(ledger["Transfer Reservation"], 0)
		self.assertEqual(ledger["Transfer Release"], 0)
		self.assertEqual((Decimal(movements["cash_inflows"]), Decimal(movements["cash_outflows"])), (1400, 2200))
		self.assertEqual((doc.expected_closing_cash, doc.closing_difference), (200, 0))

		historical = frappe.get_doc(doc.as_dict())
		historical.closing_snapshot_json = json.dumps(snapshot)
		historical_html = frappe.get_print("Cash Session", session, doc=historical, print_format="Cash Session Closing")
		self.assertIn("Expected Closing Cash", historical_html)
		for _, _, _, label in cases:
			self.assertNotIn(label, historical_html)

	def _transfer(self, origin_type, origin_name, destination_type, destination_name, amount):
		return frappe.get_doc({
			"doctype": "Treasury Transfer", "origin_type": origin_type, "origin_name": origin_name,
			"destination_type": destination_type, "destination_name": destination_name, "amount": amount,
		}).insert().submit().name

	def test_complement_creation_and_settlement_rollback_are_atomic(self):
		advance = self._advance()
		receipt = self._expense(advance, 5800)
		settlement = self._settlement(advance, receipt)
		with patch.object(FundSettlement, "db_set", side_effect=frappe.ValidationError("pointer failure")):
			self._expect_rejection("pointer failure", lambda: request_complementary_advance(settlement.name))
		self.assertFalse(frappe.db.exists("Fund Advance", {"complement_for": settlement.name}))
		self.assertFalse(settlement.reload().complementary_advance)
		complement = frappe.get_doc("Fund Advance", request_complementary_advance(settlement.name))
		complement.origin_type = "Treasury Account"
		complement.origin_name = self.alternate
		complement.save().submit()
		with patch.object(ExpenseReceipt, "apply_fund_settlement", side_effect=frappe.ValidationError("allocation failure")):
			self._expect_rejection("allocation failure", lambda: settlement.reload().submit())
		self.assertEqual((settlement.reload().docstatus, advance.reload().pending_amount, complement.reload().pending_amount), (0, 5000, 800))
		self.assertFalse(receipt.reload().fund_settlement)
		settlement.reload().submit()
		self.assertEqual((advance.reload().pending_amount, complement.reload().pending_amount), (0, 0))

	def test_two_connections_use_one_complement_and_one_settlement_per_pending_balance(self):
		if os.environ.get("QOTA_TEST_FUND_CONCURRENCY") != "1":
			self.skipTest("Requires QOTA_TEST_FUND_CONCURRENCY=1 on a disposable site that may retain committed fixtures.")
		advance = self._advance()
		settlement = self._settlement(advance, self._expense(advance, 5800))
		frappe.db.commit()
		request = lambda: request_complementary_advance(settlement.name)
		first, second = _run_two_threads_isolated(frappe.local.site, request, request)
		self.assertEqual(first[0], "ok", first)
		self.assertEqual(first, second)
		complement = frappe.get_doc("Fund Advance", first[1])
		complement.origin_type = "Treasury Account"
		complement.origin_name = self.alternate
		complement.save().submit()
		settlement.reload().submit()
		self.assertEqual((advance.reload().pending_amount, complement.reload().pending_amount), (0, 0))
		self.assertEqual(frappe.db.count("Fund Advance", {"complement_for": settlement.name}), 1)

		advance = self._advance(5000)
		receipt = self._expense(advance, 5000)
		left = self._settlement(advance, receipt)
		right = self._settlement(advance, receipt)
		frappe.db.commit()
		results = _run_two_threads_isolated(
			frappe.local.site,
			lambda: frappe.get_doc("Fund Settlement", left.name).submit().name,
			lambda: frappe.get_doc("Fund Settlement", right.name).submit().name,
		)
		winners = [value for outcome, value in results if outcome == "ok"]
		failures = [value for outcome, value in results if outcome == "err"]
		self.assertEqual(len(winners), 1, results)
		self.assertEqual(len(failures), 1, results)
		self.assertIn("pending balance", failures[0][1])
		self.assertEqual(receipt.reload().fund_settlement, winners[0])
		self.assertEqual(advance.reload().pending_amount, 0)

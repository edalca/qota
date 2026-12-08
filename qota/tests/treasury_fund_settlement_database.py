# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Named MariaDB checks for DP-TRE-08 institutional fund settlements."""

import json
import os
import unittest
import uuid
from collections import defaultdict
from decimal import Decimal
from unittest.mock import patch

import frappe

from qota.common.dates import local_today
from qota.common.money import get_institutional_currency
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
		settings.allow_fund_advances = 0
		settings.allow_multiple_fund_advances = 0
		settings.fund_advance_settlement_days = 30
		settings.save()
		self.cycle = settings.current_enablement_cycle
		for account in (self.origin, self.alternate):
			frappe.get_doc({
				"doctype": "Treasury Opening Balance", "target_type": "Treasury Account", "target_name": account,
				"opening_amount": 10000, "justification": "Initial balance for DP-TRE-08",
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
		}).insert().name

	def _advance(self, amount=5000):
		return frappe.get_doc({
			"doctype": "Fund Advance", "treasury_beneficiary": self.beneficiary,
			"origin_type": "Treasury Account", "origin_name": self.origin,
			"amount": amount, "posting_date": local_today(), "purpose": "Purchase materials",
		}).insert().submit().reload()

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

	def _point_advance(self, point, amount):
		return frappe.get_doc({
			"doctype": "Fund Advance", "treasury_beneficiary": self.beneficiary,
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
		self._expect_rejection("Fund advances from Collection Points are disabled", lambda: advance.reload().submit())
		settings = frappe.get_single("Treasury Settings")
		settings.allow_fund_advances = 1
		settings.save()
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

	def test_cash_closing_breakdown_matches_ledger_and_renders_historical_summary(self):
		point = self._cashier_point()
		settings = frappe.get_single("Treasury Settings")
		settings.allow_fund_advances = 1
		settings.save()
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

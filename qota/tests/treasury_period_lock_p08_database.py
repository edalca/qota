# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Explicitly selected period-lock tests for the disposable test site."""

from datetime import timedelta
from decimal import Decimal
import os
from threading import Event
import unittest
from unittest.mock import patch

import frappe

from qota.common.dates import local_now, local_today
from qota.tests.treasury_concurrency_database import _run_two_threads_isolated
from qota.tests.treasury_foundations_database import TreasuryFoundationsDatabaseTests
from qota.treasury.doctype.cash_session.cash_session import (
	close_session,
	open_cash_session,
)
from qota.treasury.doctype.cash_session_exceptional_closure.cash_session_exceptional_closure import (
	close_session_exceptionally,
)
from qota.treasury.doctype.income_receipt.income_receipt import cancel_income_receipt_with_reason
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import get_container_balances
from qota.treasury.doctype.treasury_period_lock.treasury_period_lock import assert_period_open
from qota.treasury.doctype.treasury_transfer.treasury_transfer import (
	accept_transfer,
	cancel_pending_transfer,
	reject_transfer,
)

_PERIOD = "Treasury Period Lock"
_TRANSFER = "Treasury Transfer"
_LEDGER = "Treasury Ledger Entry"
_ACCOUNT = "Treasury Account"
_POINT = "Collection Point"
_CASH_LOCAL_NOW = "qota.treasury.doctype.cash_session.cash_session.local_now"
_TRANSFER_LOCAL_NOW = "qota.treasury.doctype.treasury_transfer.treasury_transfer.local_now"


def _require_disposable_site():
	site = os.environ.get("QOTA_TEST_SITE")
	if not site or site == "qota.localhost" or not site.endswith(".localhost"):
		raise RuntimeError("Configure a disposable QOTA_TEST_SITE before running these tests.")
	if not getattr(frappe.local, "site", None):
		frappe.init(site=site, sites_path="/home/frappe/frappe-bench/sites")
		frappe.connect()
	if getattr(frappe.local, "site", None) != site:
		raise RuntimeError("Period lock tests require the explicitly connected disposable site.")


def _period(from_date, to_date=None, *, reason="Audited Treasury period"):
	return frappe.get_doc({
		"doctype": _PERIOD,
		"from_date": from_date,
		"to_date": to_date or from_date,
		"reason": reason,
	}).insert()


def _draft_transfer(origin, destination, *, amount=400):
	return frappe.get_doc({
		"doctype": _TRANSFER,
		"origin_type": _ACCOUNT,
		"origin_name": origin,
		"destination_type": _ACCOUNT,
		"destination_name": destination,
		"amount": amount,
	}).insert()


class TreasuryPeriodLockP08DatabaseTests(unittest.TestCase):
	def setUp(self):
		_require_disposable_site()
		self.fixtures = TreasuryFoundationsDatabaseTests()
		self.fixtures.setUp()
		self.addCleanup(self.fixtures.doCleanups)

	def test_inclusive_range_validation_and_released_history(self):
		first = local_today() - timedelta(days=9)
		last = first + timedelta(days=3)
		with self.assertRaisesRegex(frappe.ValidationError, "valid Treasury Period Lock date range"):
			_period(last, first)
		doc = _period(first, last)
		for day in (first, last, first + timedelta(days=1)):
			with self.assertRaisesRegex(frappe.ValidationError, "Treasury Period Lock"):
				assert_period_open(day)
		assert_period_open(first - timedelta(days=1))
		assert_period_open(last + timedelta(days=1))
		with self.assertRaisesRegex(frappe.ValidationError, "cannot overlap"):
			_period(last, last + timedelta(days=2))
		adjacent = _period(last + timedelta(days=1))
		self.assertEqual(adjacent.status, "Active")
		self.assertEqual(doc.release_period_lock("Review of original period complete"), "Released")
		assert_period_open(first)
		replacement = _period(first, last, reason="New Treasury review")
		self.assertNotEqual(replacement.name, doc.name)
		self.assertEqual(frappe.db.get_value(_PERIOD, doc.name, "status"), "Released")

	def test_native_permissions_and_audited_idempotent_release(self):
		manager = self.fixtures._create_user("period-manager", ["Treasury Manager"])
		auditor = self.fixtures._create_user("period-auditor", ["Auditor"])
		frappe.set_user(manager)
		doc = _period(local_today())
		self.assertEqual(doc.locked_by, manager)
		self.assertTrue(doc.locked_at)
		name = doc.name
		frappe.set_user(auditor)
		self.assertIn(name, frappe.get_list(_PERIOD, pluck="name"))
		with self.assertRaises(frappe.PermissionError):
			doc.release_period_lock("Unauthorized release")
		frappe.set_user(manager)
		with self.assertRaisesRegex(frappe.ValidationError, "Reason is required"):
			doc.release_period_lock(" ")
		doc.reason = "Direct modification"
		with self.assertRaises(frappe.PermissionError):
			doc.save()
		with self.assertRaises(frappe.PermissionError):
			doc.db_set("status", "Released")
		doc = frappe.get_doc(_PERIOD, name)
		self.assertEqual(doc.release_period_lock("Validated reopening"), "Released")
		first = frappe.db.get_value(_PERIOD, name, ["released_at", "released_by", "release_reason"])
		self.assertEqual(first[1:], (manager, "Validated reopening"))
		self.assertTrue(first[0])
		self.assertEqual(doc.release_period_lock("Validated reopening"), "Released")
		self.assertEqual(frappe.db.get_value(_PERIOD, name, ["released_at", "released_by", "release_reason"]), first)
		with self.assertRaisesRegex(frappe.ValidationError, "Only an active"):
			doc.release_period_lock("Attempted change")

	def test_zero_difference_openings_and_previous_day_closures_check_effective_date(self):
		operator = self.fixtures._create_user("period-cashier", ["Collections User"])
		self.fixtures._create_collection_user(operator)
		point = self.fixtures._create_collection_point("period-point")
		other = self.fixtures._create_collection_point("period-other-point")
		self.fixtures._enable_treasury()
		for current in (point, other):
			self.fixtures._confirm_opening_balance(_POINT, current.name, 200)
		yesterday = local_now() - timedelta(days=1)
		frappe.set_user(operator)
		with patch(_CASH_LOCAL_NOW, return_value=yesterday):
			session = open_cash_session(point.name, counted_opening_cash=200)["name"]
		historical_snapshot = frappe.db.get_value("Cash Session", session, "opening_snapshot_json")
		frappe.set_user("Administrator")
		prior = _period(yesterday.date())
		current = _period(local_today())
		frappe.set_user(operator)
		with self.assertRaisesRegex(frappe.ValidationError, "Treasury Period Lock"):
			close_session(session, counted_closing_cash=200)
		frappe.set_user("Administrator")
		with self.assertRaisesRegex(frappe.ValidationError, "Treasury Period Lock"):
			close_session_exceptionally(session, "Operator is unavailable", counted_closing_cash=200)
		frappe.set_user(operator)
		with self.assertRaisesRegex(frappe.ValidationError, "Treasury Period Lock"):
			open_cash_session(other.name, counted_opening_cash=200)
		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value("Cash Session", session, "status"), "Open")
		current.release_period_lock("Current period released for authorized closure")
		frappe.set_user(operator)
		close_session(session, counted_closing_cash=200)
		doc = frappe.get_doc("Cash Session", session)
		self.assertEqual(doc.closed_at.date(), local_today())
		self.assertEqual(doc.opening_snapshot_json, historical_snapshot)
		self.assertIsNone(doc.closing_ledger_entry)
		self.assertEqual(frappe.db.get_value(_PERIOD, prior.name, "status"), "Active")

	def test_historical_reservation_and_income_reverse_in_the_open_effective_period(self):
		origin = self.fixtures._create_treasury_account("period-origin")
		dest = self.fixtures._create_treasury_account("period-destination")
		receiver = self.fixtures._create_user("period-receiver", ["Treasury User"])
		cycle = self.fixtures._enable_treasury().current_enablement_cycle
		self.fixtures._confirm_opening_balance(_ACCOUNT, origin.name, 1000)
		self.fixtures._confirm_opening_balance(_ACCOUNT, dest.name, 200)
		prior = local_now() - timedelta(days=1)
		with patch(_TRANSFER_LOCAL_NOW, return_value=prior):
			transfer = _draft_transfer(origin.name, dest.name).submit()
		category = frappe.get_doc({"doctype": "Income Category", "category_name": f"Period {self.fixtures.tag}"}).insert()
		income = {
			"doctype": "Income Receipt", "posting_date": prior.date(), "description": "Period test receipt",
			"treasury_account": dest.name, "income_category": category.name, "payment_method": "Cash", "amount": 50,
		}
		receipt = frappe.get_doc(income).insert().submit()
		original = frappe.get_doc(_LEDGER, receipt.treasury_ledger_entry).as_dict()
		_period(prior.date())
		frappe.db.savepoint("backdated_income")
		with self.assertRaisesRegex(frappe.ValidationError, "Treasury Period Lock"):
			frappe.get_doc(income).insert().submit()
		frappe.db.rollback(save_point="backdated_income")
		frappe.set_user(receiver)
		self.assertEqual(accept_transfer(transfer.name, 400)["status"], "Received")
		frappe.set_user("Administrator")
		self.assertEqual(cancel_income_receipt_with_reason(receipt.name, "Compensate in current period")["status"], "Cancelled")
		self.assertEqual(frappe.get_doc(_LEDGER, original["name"]).as_dict(), original)
		reversal = frappe.db.get_value("Income Receipt", receipt.name, "reversal_ledger_entry")
		self.assertEqual(frappe.db.get_value(_LEDGER, reversal, "posting_date"), local_today())
		balance = get_container_balances(_ACCOUNT, dest.name, cycle, for_update=True)
		self.assertEqual(balance["physical_balance"], Decimal(600))


class TreasuryPeriodLockP08ConcurrencyTests(unittest.TestCase):
	def setUp(self):
		_require_disposable_site()
		self.fixtures = TreasuryFoundationsDatabaseTests()
		self.fixtures.setUp()
		# Worker connections must see committed fixtures. Business cleanup
		# releases only our synthetic locks and requests after the two commits.
		self.fixtures.stack.close()
		self.activated = not bool(int(frappe.db.get_single_value("Treasury Settings", "enable_treasury") or 0))
		self.reason = f"Treasury period concurrency {self.fixtures.tag}"
		self.origin = self.fixtures._create_treasury_account("period-race-origin").name
		self.dest = self.fixtures._create_treasury_account("period-race-destination").name
		self.receiver = self.fixtures._create_user("period-race-receiver", ["Treasury User"])
		self.cycle = self.fixtures._enable_treasury().current_enablement_cycle
		self.fixtures._confirm_opening_balance(_ACCOUNT, self.origin, 1000)
		self.fixtures._confirm_opening_balance(_ACCOUNT, self.dest, 200)
		self.point = None
		self.addCleanup(self._cleanup)
		frappe.db.commit()

	def _cleanup(self):
		frappe.db.rollback()
		frappe.set_user("Administrator")
		for name in frappe.get_all(_PERIOD, filters={"reason": self.reason, "status": "Active"}, pluck="name"):
			frappe.get_doc(_PERIOD, name).release_period_lock("Disposable concurrency test completed")
		for name in frappe.get_all(_TRANSFER, filters={"origin_name": self.origin, "status": "Pending Receipt"}, pluck="name"):
			cancel_pending_transfer(name, "Synthetic test funds remain at the origin", True)
		if self.point:
			session = frappe.db.get_value("Cash Session", {"collection_point": self.point, "status": "Open"}, "name")
			if session:
				close_session_exceptionally(session, "Disposable concurrency test completed", counted_closing_cash=200)
		if self.activated:
			self.fixtures._disable_treasury("Disposable concurrency test completed")
		frappe.db.commit()
		self.fixtures.doCleanups()

	def _draft(self, amount=400):
		frappe.set_user("Administrator")
		doc = _draft_transfer(self.origin, self.dest, amount=amount)
		frappe.db.commit()
		return doc.name

	def _race(self, first, second, *, second_user="Administrator"):
		results = _run_two_threads_isolated(frappe.local.site, first, second, user_b=second_user)
		frappe.db.rollback()
		return results

	def _assert_one_business_rejection(self, results, expected):
		failures = [value for status, value in results if status == "err"]
		self.assertEqual(len(failures), 1, results)
		self.assertTrue(issubclass(failures[0][0], frappe.ValidationError), failures)
		self.assertIn(expected, failures[0][1])

	def test_period_activation_wins_against_transfer_reservation(self):
		name = self._draft()
		lock_written = Event()

		def lock():
			doc = _period(local_today(), reason=self.reason)
			lock_written.set()
			return doc.name

		def reserve():
			doc = frappe.get_doc(_TRANSFER, name)
			self.assertTrue(lock_written.wait(10))
			return doc.submit().name

		results = self._race(lock, reserve)
		self._assert_one_business_rejection(results, "Treasury Period Lock")
		self.assertEqual(frappe.db.get_value(_TRANSFER, name, "docstatus"), 0)
		self.assertFalse(frappe.db.exists(_LEDGER, {"reference_name": name}))

	def test_transfer_reservation_commits_before_period_activation(self):
		name = self._draft()
		reserved = Event()

		def reserve():
			doc = frappe.get_doc(_TRANSFER, name).submit()
			reserved.set()
			return doc.reservation_entry

		def lock():
			self.assertTrue(reserved.wait(10))
			return _period(local_today(), reason=self.reason).name

		results = self._race(reserve, lock)
		self.assertEqual([status for status, _ in results], ["ok", "ok"], results)
		self.assertEqual(frappe.db.get_value(_TRANSFER, name, "status"), "Pending Receipt")
		self.assertEqual(frappe.db.count(_LEDGER, {"reference_name": name}), 1)
		with self.assertRaisesRegex(frappe.ValidationError, "Treasury Period Lock"):
			cancel_pending_transfer(name, "Funds remain in source custody", True)

	def test_release_precedes_a_reservation_with_an_older_snapshot(self):
		name = self._draft()
		lock = _period(local_today(), reason=self.reason)
		frappe.db.commit()
		snapshot_taken = Event()
		release_written = Event()

		def release():
			self.assertTrue(snapshot_taken.wait(10))
			status = frappe.get_doc(_PERIOD, lock.name).release_period_lock("Period reviewed")
			release_written.set()
			return status

		def reserve():
			doc = frappe.get_doc(_TRANSFER, name)
			self.assertEqual(frappe.db.get_value(_PERIOD, lock.name, "status"), "Active")
			snapshot_taken.set()
			self.assertTrue(release_written.wait(10))
			return doc.submit().status

		results = self._race(release, reserve)
		self.assertEqual(results, (("ok", "Released"), ("ok", "Pending Receipt")))
		self.assertEqual(frappe.db.count(_LEDGER, {"reference_name": name}), 1)

	def test_acceptance_and_rejection_compete_for_single_terminal_effect(self):
		name = self._draft()
		frappe.get_doc(_TRANSFER, name).submit()
		frappe.db.commit()
		results = _run_two_threads_isolated(
			frappe.local.site, lambda: accept_transfer(name, 400), lambda: reject_transfer(name, "Receipt not confirmed"),
			user_a=self.receiver, user_b=self.receiver,
		)
		frappe.db.rollback()
		self._assert_one_business_rejection(results, "no longer pending receipt")
		status = frappe.db.get_value(_TRANSFER, name, "status")
		self.assertIn(status, ("Received", "Rejected"))
		self.assertEqual(frappe.db.count(_LEDGER, {"reference_name": name}), 3 if status == "Received" else 2)
		balance = get_container_balances(_ACCOUNT, self.origin, self.cycle, for_update=True)
		self.assertEqual(balance["transfer_reserved"], 0)
		self.assertEqual(balance["physical_balance"], 600 if status == "Received" else 1000)

	def test_concurrent_reservations_cannot_spend_the_same_available_funds(self):
		first = self._draft(amount=800)
		second = self._draft(amount=800)
		results = self._race(
			lambda: frappe.get_doc(_TRANSFER, first).submit().name,
			lambda: frappe.get_doc(_TRANSFER, second).submit().name,
		)
		self._assert_one_business_rejection(results, "Insufficient available funds")
		balance = get_container_balances(_ACCOUNT, self.origin, self.cycle, for_update=True)
		self.assertEqual((balance["physical_balance"], balance["available_balance"], balance["transfer_reserved"]), (1000, 200, 800))

	def test_period_activation_wins_against_zero_difference_cash_closure(self):
		operator = self.fixtures._create_user("period-race-cashier", ["Collections User"])
		self.fixtures._create_collection_user(operator)
		self.point = self.fixtures._create_collection_point("period-race-point").name
		self.fixtures._confirm_opening_balance(_POINT, self.point, 200)
		frappe.set_user(operator)
		session = open_cash_session(self.point, counted_opening_cash=200)["name"]
		frappe.db.commit()
		lock_written = Event()

		def lock():
			doc = _period(local_today(), reason=self.reason)
			lock_written.set()
			return doc.name

		def close():
			self.assertTrue(lock_written.wait(10))
			return close_session(session, counted_closing_cash=200)

		results = self._race(lock, close, second_user=operator)
		self._assert_one_business_rejection(results, "Treasury Period Lock")
		self.assertEqual(frappe.db.get_value("Cash Session", session, "status"), "Open")
		self.assertFalse(frappe.db.get_value("Cash Session", session, "closing_snapshot_json"))

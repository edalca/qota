# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Real multi-connection MariaDB concurrency tests for Treasury locking hierarchy."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import json
import os
import threading
import unittest
import uuid
from unittest.mock import patch

import frappe
from frappe.model.base_document import BaseDocument
from frappe.utils import get_system_timezone, today

from qota.common.money import get_institutional_currency
from qota.treasury.doctype.cash_count_denomination.cash_count_denomination import CashCountDenomination
from qota.treasury.doctype.cash_session import cash_session
from qota.treasury.doctype.cash_session.cash_session import (
	close_session,
	close_session_exceptionally,
	open_cash_session,
)
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import (
	get_container_balances,
	TreasuryLedgerEntry,
	record_treasury_movement,
)


def _run_two_threads_isolated(site: str, fn_a, fn_b, user_a: str = "Administrator", user_b: str = "Administrator"):
	"""Execute fn_a and fn_b simultaneously on two independent MariaDB connections via Barrier."""
	barrier = threading.Barrier(2, timeout=15)

	def _worker(fn, user: str):
		frappe.init(site=site, sites_path="/home/frappe/frappe-bench/sites")
		frappe.connect()
		frappe.set_user(user)
		frappe.local.lang = "en"
		frappe.local.user_date_format = "yyyy-mm-dd"
		try:
			barrier.wait()
			res = fn()
			frappe.db.commit()
			return ("ok", res)
		except Exception as exc:
			frappe.db.rollback()
			return ("err", (type(exc), str(exc)))
		finally:
			frappe.destroy()

	with ThreadPoolExecutor(max_workers=2) as pool:
		fa = pool.submit(_worker, fn_a, user_a)
		fb = pool.submit(_worker, fn_b, user_b)
		return fa.result(), fb.result()


def _reset_disposable_treasury_state():
	"""Remove all test records created during real-commit concurrency runs on the disposable site."""
	frappe.set_user("Administrator")
	frappe.db.rollback()
	tables_to_clear = (
		"tabPayment Verification",
		"tabPayment Receipt Payment",
		"tabPayment Receipt Item",
		"tabPayment Receipt",
		"tabAdvance Operation",
		"tabAdvance Ledger Entry",
		"tabDebt Ledger Entry",
		"tabMonthly Bill",
		"tabService Contract",
		"tabSubscriber",
		"tabIncome Receipt",
		"tabExpense Receipt",
		"tabIncome Category",
		"tabTreasury Beneficiary",
		"tabCash Session Exceptional Closure",
		"tabCash Count Denomination",
		"tabTreasury Reconciliation Item",
		"tabTreasury Ledger Entry",
		"tabCash Session",
		"tabTreasury Opening Balance",
		"tabCollection Point Assignment",
		"tabCollection Point",
		"tabCollection User",
		"tabTreasury Account",
		"tabCurrency Denomination",
		"tabTreasury Enablement Cycle",
	)
	for table in tables_to_clear:
		if frappe.db.table_exists(table[3:]):
			frappe.db.sql(f"DELETE FROM `{table}`")
	frappe.db.sql(
		"""
		DELETE FROM `tabHas Role`
		WHERE parent LIKE 'tre-conc-%@example.invalid'
		"""
	)
	frappe.db.sql(
		"""
		DELETE FROM `tabUser`
		WHERE name LIKE 'tre-conc-%@example.invalid'
		"""
	)
	frappe.db.sql(
		"""
		UPDATE `tabSingles`
		SET value = '0'
		WHERE doctype = 'Treasury Settings' AND field = 'enable_treasury'
		"""
	)
	frappe.db.sql(
		"""
		UPDATE `tabSingles`
		SET value = ''
		WHERE doctype = 'Treasury Settings'
			AND field IN ('current_enablement_cycle', 'status_change_reason')
		"""
	)
	frappe.db.sql(
		"""
		UPDATE `tabSingles`
		SET value = 'Total Amount'
		WHERE doctype = 'Treasury Settings' AND field = 'cash_count_mode'
		"""
	)
	frappe.db.commit()
	frappe.clear_cache()


class TreasuryConcurrencyDatabaseTests(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		site = os.environ.get("QOTA_TEST_SITE", "test-qota-services-clean-20261129.localhost")
		if not getattr(frappe.local, "site", None):
			if site == "qota.localhost":
				raise RuntimeError("REFUSING to run real-commit concurrency tests on qota.localhost!")
			frappe.init(site=site, sites_path="/home/frappe/frappe-bench/sites")
			os.chdir("/home/frappe/frappe-bench/sites")
			frappe.connect()
		cls.site = frappe.local.site
		if not cls.site or cls.site == "qota.localhost":
			raise RuntimeError("REFUSING to run real-commit concurrency tests on qota.localhost!")
		cls.currency = get_institutional_currency()
		bs = frappe.get_single("Billing Settings")
		if (bs.default_currency or "").strip() != cls.currency or not bs.company_name:
			bs.company_name = bs.company_name or "Qota Test Utility"
			bs.water_service_label = bs.water_service_label or "Water"
			bs.default_currency = cls.currency
			bs.save(ignore_permissions=True)
			frappe.db.commit()

	def setUp(self):
		_reset_disposable_treasury_state()
		self.tag = uuid.uuid4().hex[:8]

	def tearDown(self):
		_reset_disposable_treasury_state()

	def _create_user(self, label: str, roles: list[str]) -> str:
		email = f"tre-conc-{label}-{self.tag}-{uuid.uuid4().hex[:6]}@example.invalid"
		doc = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": f"Conc {label}",
				"enabled": 1,
				"user_type": "System User",
				"send_welcome_email": 0,
			}
		)
		doc.flags.ignore_permissions = True
		doc.insert(ignore_permissions=True)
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
		frappe.db.commit()
		return email

	def _setup_enabled_point(self, point_label: str, opening_amount: float = 200.0):
		cp = frappe.get_doc(
			{
				"doctype": "Collection Point",
				"point_name": f"CP {point_label} {self.tag}",
				"access_mode": "Open Access",
				"enabled": 1,
			}
		).insert()
		frappe.db.commit()
		return cp

	def _enable_and_open_point(self, cp_name: str, opening_amount: float = 200.0):
		ts = frappe.get_single("Treasury Settings")
		if not ts.enable_treasury:
			ts.enable_treasury = 1
			ts.cash_count_mode = "Total Amount"
			ts.save()
		ob = frappe.get_doc(
			{
				"doctype": "Treasury Opening Balance",
				"posting_date": today(),
				"target_type": "Collection Point",
				"target_name": cp_name,
				"opening_amount": opening_amount,
				"justification": "Concurrency test opening balance",
			}
		)
		ob.insert()
		ob.submit()
		frappe.db.commit()
		return ts.current_enablement_cycle

	def test_01_concurrent_cash_session_openings_same_collection_point(self):
		u1 = self._create_user("cp1", ["Collections User"])
		u2 = self._create_user("cp2", ["Collections User"])
		frappe.get_doc({"doctype": "Collection User", "user": u1, "enabled": 1}).insert()
		frappe.get_doc({"doctype": "Collection User", "user": u2, "enabled": 1}).insert()
		cp = self._setup_enabled_point("SamePoint")
		self._enable_and_open_point(cp.name, 200.0)

		def open_for_current():
			return open_cash_session(cp.name, counted_opening_cash=200.0)["name"]

		res_a, res_b = _run_two_threads_isolated(self.site, open_for_current, open_for_current, u1, u2)
		statuses = [res_a[0], res_b[0]]
		self.assertEqual(statuses.count("ok"), 1, f"Expected exactly 1 open, got {res_a} / {res_b}")
		self._assert_business_rejection((res_a, res_b), "already has an Open Cash Session")
		open_count = frappe.db.count("Cash Session", {"collection_point": cp.name, "docstatus": 1, "status": "Open"})
		self.assertEqual(open_count, 1)

	def test_02_concurrent_cash_session_openings_same_collection_user_two_points(self):
		u1 = self._create_user("sameusr", ["Collections User"])
		cu = frappe.get_doc({"doctype": "Collection User", "user": u1, "enabled": 1}).insert()
		cp1 = self._setup_enabled_point("PtA")
		cp2 = self._setup_enabled_point("PtB")
		self._enable_and_open_point(cp1.name, 100.0)
		self._enable_and_open_point(cp2.name, 100.0)

		def open_point(point_name: str):
			def _fn():
				return open_cash_session(point_name, counted_opening_cash=100.0)["name"]

			return _fn

		res_a, res_b = _run_two_threads_isolated(
			self.site, open_point(cp1.name), open_point(cp2.name), u1, u1
		)
		statuses = [res_a[0], res_b[0]]
		self.assertEqual(statuses.count("ok"), 1, f"Expected exactly 1 open, got {res_a} / {res_b}")
		self._assert_business_rejection((res_a, res_b), "already has an Open Cash Session")
		open_count = frappe.db.count("Cash Session", {"collection_user": cu.name, "docstatus": 1, "status": "Open"})
		self.assertEqual(open_count, 1)

	def test_03_concurrent_incompatible_restricted_point_assignments(self):
		u1 = self._create_user("restusr", ["Collections User"])
		cu = frappe.get_doc({"doctype": "Collection User", "user": u1, "enabled": 1}).insert()
		cp1 = frappe.get_doc(
			{
				"doctype": "Collection Point",
				"point_name": f"RestA {self.tag}",
				"access_mode": "Restricted Access",
				"enabled": 1,
			}
		).insert()
		cp2 = frappe.get_doc(
			{
				"doctype": "Collection Point",
				"point_name": f"RestB {self.tag}",
				"access_mode": "Restricted Access",
				"enabled": 1,
			}
		).insert()
		frappe.db.commit()

		def assign_to(point_name: str):
			def _fn():
				doc = frappe.get_doc("Collection Point", point_name)
				doc.append("assigned_users", {"collection_user": cu.name})
				doc.save()
				return doc.name

			return _fn

		res_a, res_b = _run_two_threads_isolated(self.site, assign_to(cp1.name), assign_to(cp2.name))
		statuses = [res_a[0], res_b[0]]
		self.assertEqual(statuses.count("ok"), 1, f"Expected exactly 1 restricted assignment, got {res_a} / {res_b}")
		self._assert_business_rejection((res_a, res_b), "already assigned to Restricted Access")
		assigned_count = frappe.db.sql(
			"""
			SELECT COUNT(*)
			FROM `tabCollection Point Assignment` cpa
			INNER JOIN `tabCollection Point` cp ON cp.name = cpa.parent
			WHERE cpa.collection_user = %s AND cp.access_mode = 'Restricted Access'
			""",
			(cu.name,),
		)[0][0]
		self.assertEqual(assigned_count, 1)

	def test_04_concurrent_opening_balance_submissions_same_container_and_cycle(self):
		u1 = self._create_user("obmgr", ["Treasury Manager"])
		acc = frappe.get_doc(
			{
				"doctype": "Treasury Account",
				"account_name": f"ConcAcc {self.tag}",
				"account_type": "Main Cash",
				"enabled": 1,
			}
		).insert()
		ts = frappe.get_single("Treasury Settings")
		ts.enable_treasury = 1
		ts.cash_count_mode = "Total Amount"
		ts.save()
		cycle = ts.current_enablement_cycle
		frappe.db.commit()

		def submit_ob():
			doc = frappe.get_doc(
				{
					"doctype": "Treasury Opening Balance",
					"posting_date": today(),
					"target_type": "Treasury Account",
					"target_name": acc.name,
					"opening_amount": 500.0,
					"justification": "Concurrent opening attempt",
				}
			)
			doc.insert()
			doc.submit()
			return doc.name

		res_a, res_b = _run_two_threads_isolated(self.site, submit_ob, submit_ob, u1, u1)
		statuses = [res_a[0], res_b[0]]
		self.assertEqual(statuses.count("ok"), 1, f"Expected 1 confirmed opening, got {res_a} / {res_b}")
		self._assert_business_rejection((res_a, res_b), "ledger movements already exist")
		confirmed_count = frappe.db.count(
			"Treasury Opening Balance",
			{"enablement_cycle": cycle, "target_type": "Treasury Account", "target_name": acc.name, "docstatus": 1},
		)
		tle_count = frappe.db.count(
			"Treasury Ledger Entry",
			{"enablement_cycle": cycle, "container_type": "Treasury Account", "container_name": acc.name},
		)
		self.assertEqual(confirmed_count, 1)
		self.assertEqual(tle_count, 1)

	def test_05_concurrent_ordinary_and_exceptional_session_closure(self):
		mgr = self._create_user("clsmgr", ["Treasury Manager"])
		cashier = self._create_user("clscsh", ["Collections User"])
		frappe.get_doc({"doctype": "Collection User", "user": cashier, "enabled": 1}).insert()
		cp = self._setup_enabled_point("CloseRace")
		self._enable_and_open_point(cp.name, 200.0)

		frappe.set_user(cashier)
		sess_res = open_cash_session(cp.name, counted_opening_cash=200.0)
		session = frappe.get_doc("Cash Session", sess_res["name"])
		frappe.db.commit()
		frappe.set_user("Administrator")

		def ordinary_close():
			return close_session(
				session.name,
				counted_closing_cash=180.0,
				closing_difference_reason="Ordinary shortage count",
			)

		def exceptional_close():
			return close_session_exceptionally(
				session.name,
				exceptional_closure_reason="Concurrent supervisory closure test",
				counted_closing_cash=180.0,
				closing_difference_reason="Supervisory shortage count",
			)

		res_a, res_b = _run_two_threads_isolated(self.site, ordinary_close, exceptional_close, cashier, mgr)
		statuses = [res_a[0], res_b[0]]
		self.assertEqual(statuses.count("ok"), 1, f"Expected exactly 1 closure, got {res_a} / {res_b}")
		self._assert_business_rejection((res_a, res_b), "is not Open")

		tle_close_count = frappe.db.count(
			"Treasury Ledger Entry",
			{"reference_doctype": "Cash Session", "reference_name": session.name, "movement_type": "Closing Cash Shortage"},
		)
		tri_close_count = frappe.db.count(
			"Treasury Reconciliation Item",
			{"cash_session": session.name, "origin_stage": "Closing"},
		)
		self.assertEqual(tle_close_count, 1)
		self.assertEqual(tri_close_count, 1)

	def test_06_concurrent_disablement_and_cash_session_opening(self):
		mgr = self._create_user("dismgr", ["Treasury Manager"])
		cashier = self._create_user("discsh", ["Collections User"])
		frappe.get_doc({"doctype": "Collection User", "user": cashier, "enabled": 1}).insert()
		cp = self._setup_enabled_point("DisRace")
		cycle = self._enable_and_open_point(cp.name, 150.0)

		def disable_fn():
			ts = frappe.get_single("Treasury Settings")
			ts.enable_treasury = 0
			ts.status_change_reason = "Concurrent disable attempt"
			ts.save()
			return "disabled"

		def open_fn():
			return open_cash_session(cp.name, counted_opening_cash=150.0)["name"]

		res_a, res_b = _run_two_threads_isolated(self.site, disable_fn, open_fn, mgr, cashier)
		statuses = [res_a[0], res_b[0]]
		# Strictly serialized: never both succeed!
		self.assertEqual(statuses.count("ok"), 1, f"Expected strict mutual exclusion, got {res_a} / {res_b}")
		self._assert_business_rejection((res_a, res_b), "Cannot disable Treasury while Cash Session|Treasury is not enabled")

		cycle_status = frappe.db.get_value("Treasury Enablement Cycle", cycle, "status")
		open_sessions = frappe.db.count("Cash Session", {"docstatus": 1, "status": "Open"})
		if cycle_status == "Closed":
			self.assertEqual(open_sessions, 0)
		else:
			self.assertEqual(cycle_status, "Active")
			self.assertEqual(open_sessions, 1)

	def test_07_concurrent_treasury_reactivations_create_single_active_cycle(self):
		mgr = self._create_user("reactmgr", ["Treasury Manager"])
		self._create_treasury_account_committed(mgr)

		# First activate and disable cleanly so cycle 1 is Closed.
		ts = frappe.get_single("Treasury Settings")
		ts.enable_treasury = 1
		ts.cash_count_mode = "Total Amount"
		ts.save()
		frappe.db.commit()

		ts = frappe.get_single("Treasury Settings")
		ts.enable_treasury = 0
		ts.save()
		frappe.db.commit()

		def reactivate_fn():
			s = frappe.get_single("Treasury Settings")
			s.enable_treasury = 1
			s.cash_count_mode = "Total Amount"
			s.status_change_reason = "Concurrent reactivation"
			s.save()
			return s.current_enablement_cycle

		res_a, res_b = _run_two_threads_isolated(self.site, reactivate_fn, reactivate_fn, mgr, mgr)
		statuses = [res_a[0], res_b[0]]
		self.assertEqual(statuses.count("ok"), 1, f"Expected 1 reactivation, got {res_a} / {res_b}")
		failure = next(value for state, value in (res_a, res_b) if state == "err")
		if failure[0] is frappe.TimestampMismatchError:
			self.assertIn("has been modified", failure[1])
		else:
			self._assert_business_rejection((res_a, res_b), "already enabled concurrently")

		active_cycles = frappe.get_all(
			"Treasury Enablement Cycle",
			filters={"status": "Active"},
			fields=["name", "cycle_number"],
		)
		self.assertEqual(len(active_cycles), 1)
		self.assertEqual(active_cycles[0]["cycle_number"], 2)


	def _assert_business_rejection(self, results, message, exception=frappe.ValidationError):
		failures = [value for state, value in results if state == "err"]
		self.assertEqual(len(failures), 1, results)
		observed_type, observed_message = failures[0]
		self.assertIs(observed_type, exception, results)
		self.assertRegex(observed_message, message)

	def _enable(self):
		settings = frappe.get_single("Treasury Settings")
		settings.enable_treasury = 1
		settings.save()
		frappe.db.commit()
		return settings.current_enablement_cycle

	def _opening_draft(self, target, amount=20):
		return frappe.get_doc({
			"doctype": "Treasury Opening Balance",
			"target_type": "Treasury Account",
			"target_name": target,
			"opening_amount": amount,
			"justification": "Concurrent account opening",
		}).insert()

	def test_independent_accounts_and_cash_sessions(self):
		manager = self._create_user("parallel", ["Treasury Manager"])
		users = [self._create_user(label, ["Collections User"]) for label in ("one", "two")]
		for user in users:
			frappe.get_doc({"doctype": "Collection User", "user": user, "enabled": 1}).insert()
		points = [self._setup_enabled_point(label) for label in ("one", "two")]
		for _ in range(2):
			self._create_treasury_account_committed(manager)
		accounts = frappe.get_all("Treasury Account", pluck="name")
		cycle = self._enable()
		for point in points:
			self._enable_and_open_point(point.name, 20)

		frappe.set_user(manager)
		drafts = [self._opening_draft(account).name for account in accounts]
		frappe.db.commit()
		frappe.set_user("Administrator")

		def synchronized_pair(jobs, actors):
			ready = threading.Barrier(2, timeout=12)
			autoname = TreasuryLedgerEntry.autoname

			def at_append(entry):
				ready.wait()
				return autoname(entry)

			with patch.object(TreasuryLedgerEntry, "autoname", at_append):
				results = _run_two_threads_isolated(self.site, *jobs, *actors)
			self.assertEqual([state for state, _ in results], ["ok", "ok"], results)

		synchronized_pair(
			[lambda name=name: frappe.get_doc("Treasury Opening Balance", name).submit().name for name in drafts],
			[manager, manager],
		)

		session_results = _run_two_threads_isolated(
			self.site,
			*(
				lambda p=point.name: open_cash_session(
					p,
					counted_opening_cash=21,
					opening_difference_reason="Independent opening surplus",
				)["name"]
				for point in points
			),
			*users,
		)
		self.assertEqual([state for state, _ in session_results], ["ok", "ok"], session_results)
		sessions = [val for _, val in session_results]
		synchronized_pair(
			[lambda name=name: close_session(name, 23, closing_difference_reason="Independent surplus")
			 for name in sessions],
			users,
		)
		frappe.db.rollback()
		for name in drafts:
			self.assertEqual(frappe.db.get_value("Treasury Opening Balance", name, "status"), "Confirmed")
		for name in sessions:
			status, amount = frappe.db.get_value("Cash Session", name, ["status", "counted_closing_cash"])
			self.assertEqual((status, amount), ("Closed", 23))
		self.assertEqual(frappe.db.count("Treasury Reconciliation Item", {"enablement_cycle": cycle}), 4)
		self.assertEqual(frappe.db.count("Treasury Ledger Entry", {"enablement_cycle": cycle}), 8)

	def _run_after_snapshot(self, read_snapshot, change, operation, actor):
		snapshot = threading.Event()
		committed = threading.Event()

		def worker():
			read_snapshot()
			snapshot.set()
			if not committed.wait(10):
				raise TimeoutError("The concurrent mutation did not commit")
			return operation()

		def mutation():
			if not snapshot.wait(10):
				raise TimeoutError("The operation did not establish its snapshot")
			change()
			frappe.db.commit()
			committed.set()

		return _run_two_threads_isolated(self.site, mutation, worker, user_b=actor)

	def test_revoked_operator_point_assignment_and_account(self):
		for kind, message, expected in (
			("operator", "is disabled", frappe.PermissionError),
			("point", "is disabled", frappe.ValidationError),
			("assignment", "is not assigned", frappe.PermissionError),
			("account", "is disabled", frappe.ValidationError),
		):
			with self.subTest(kind=kind):
				_reset_disposable_treasury_state()
				cashier = self._create_user(kind, ["Collections User"])
				operator = frappe.get_doc({"doctype": "Collection User", "user": cashier, "enabled": 1}).insert()
				manager = self._create_user(kind, ["Treasury Manager"])
				self._create_treasury_account_committed(manager)
				account = frappe.get_all("Treasury Account", pluck="name")[0]
				point = self._setup_enabled_point(kind)
				if kind == "assignment":
					point.access_mode = "Restricted Access"
					point.append("assigned_users", {"collection_user": operator.name})
					point.save()
					frappe.db.commit()
				self._enable_and_open_point(point.name, 20)
				frappe.set_user(manager)
				opening = self._opening_draft(account)
				frappe.set_user("Administrator")
				frappe.db.commit()

				targets = {"operator": operator, "point": point, "assignment": point, "account": None}
				target = targets[kind]
				target_type = target.doctype if target else "Treasury Account"
				target_name = target.name if target else account

				def change():
					doc = frappe.get_doc(target_type, target_name)
					if kind == "assignment":
						doc.assigned_users = []
					else:
						doc.enabled = 0
					doc.save()

				results = self._run_after_snapshot(
					lambda: frappe.db.get_value(target_type, target_name, "enabled"),
					change,
					(
						(lambda: frappe.get_doc(opening.doctype, opening.name).submit())
						if kind == "account"
						else (lambda: open_cash_session(point.name, counted_opening_cash=20))
					),
					manager if kind == "account" else cashier,
				)
				self.assertEqual(results[0][0], "ok", results)
				self._assert_business_rejection(results, message, expected)
				frappe.db.rollback()
				if kind == "account":
					self.assertEqual(frappe.db.get_value(opening.doctype, opening.name, "docstatus"), 0)
				else:
					self.assertEqual(frappe.db.count("Cash Session", {"collection_point": point.name}), 0)
				self.assertEqual(frappe.db.count("Treasury Ledger Entry"), 1)
				if kind == "assignment":
					self.assertFalse(frappe.db.exists("Collection Point Assignment", {"parent": point.name}))
				else:
					self.assertEqual(frappe.db.get_value(target_type, target_name, "enabled"), 0)

				# The inverse order must preserve an already-open session. Account
				# disablement after a confirmed opening remains valid without reserves.
				frappe.set_user("Administrator")
				doc = frappe.get_doc(target_type, target_name)
				if kind == "assignment":
					doc.append("assigned_users", {"collection_user": operator.name})
				else:
					doc.enabled = 1
				doc.save()
				frappe.db.commit()
				frappe.set_user(manager if kind == "account" else cashier)
				if kind == "account":
					frappe.get_doc(opening.doctype, opening.name).submit()
					opened_session_name = None
				else:
					opened_session_name = open_cash_session(point.name, counted_opening_cash=20)["name"]
				frappe.db.commit()
				frappe.set_user("Administrator")
				if kind == "account":
					change()
					frappe.db.commit()
					self.assertEqual(frappe.db.get_value(opening.doctype, opening.name, "status"), "Confirmed")
					self.assertEqual(frappe.db.get_value(target_type, target_name, "enabled"), 0)
				else:
					with self.assertRaisesRegex(frappe.ValidationError, "while Cash Session"):
						change()
					frappe.db.rollback()
					self.assertEqual(frappe.db.get_value("Cash Session", opened_session_name, "status"), "Open")

	def test_committed_idempotent_movement_visible_from_old_snapshot(self):
		manager = self._create_user("retry", ["Treasury Manager"])
		self._create_treasury_account_committed(manager)
		account = frappe.get_all("Treasury Account", pluck="name")[0]
		cycle = self._enable()
		frappe.set_user(manager)
		draft = self._opening_draft(account)
		frappe.db.commit()

		def replay():
			args = {
				"enablement_cycle": cycle, "container_type": "Treasury Account", "container_name": account,
				"movement_category": "Opening Balance", "movement_type": "Opening Balance",
				"amount": 20, "physical_delta": 20, "reference_doctype": draft.doctype,
				"reference_name": draft.name, "idempotency_key": f"TOB:{cycle}:Treasury Account:{account}",
			}
			entry = record_treasury_movement(**args)
			for field, value in (("physical_delta", 21), ("surplus_reserve_delta", 1)):
				with self.assertRaisesRegex(frappe.ValidationError, "Idempotency key collision"):
					record_treasury_movement(**(args | {field: value}))
			return entry.name

		def submit():
			frappe.set_user(manager)
			frappe.get_doc(draft.doctype, draft.name).submit()

		results = self._run_after_snapshot(
			lambda: frappe.db.get_value(draft.doctype, draft.name, "docstatus"), submit, replay, manager
		)
		self.assertEqual([state for state, _ in results], ["ok", "ok"], results)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), 1)
		self.assertEqual(results[1][1], frappe.db.get_value(draft.doctype, draft.name, "treasury_ledger_entry"))


	def test_activation_and_billing_currency_save_use_current_configuration(self):
		manager = self._create_user("currency-race", ["Treasury Manager"])
		self._create_treasury_account_committed(manager)
		frappe.db.rollback()
		system = frappe.get_single("System Settings")
		saved_currency = system.currency
		saved_language = system.language
		saved_zone = system.time_zone
		previous_default = frappe.db.get_default("currency")
		previous_billing = frappe.db.get_single_value("Billing Settings", "default_currency")
		other_currency = frappe.db.get_value("Currency", {"name": ["!=", previous_billing]}, "name", order_by="name")

		def set_billing(currency):
			doc = frappe.get_single("Billing Settings")
			doc.default_currency = currency
			doc.save()

		def enable_from_snapshot():
			doc = frappe.get_single("Treasury Settings")
			doc.enable_treasury = 1
			doc.save()

		try:
			system.currency = ""
			system.language = system.language or "en"
			system.time_zone = system.time_zone or get_system_timezone()
			system.save()
			frappe.db.commit()

			results = self._run_after_snapshot(
				lambda: frappe.db.get_single_value("Billing Settings", "default_currency"),
				lambda: set_billing(other_currency), enable_from_snapshot, manager,
			)
			self.assertEqual([state for state, _ in results], ["ok", "ok"], results)
			frappe.db.rollback()
			self.assertEqual(
				frappe.db.get_value("Treasury Enablement Cycle", {"status": "Active"}, "currency"),
				other_currency,
			)
			ts = frappe.get_single("Treasury Settings")
			ts.enable_treasury = 0
			ts.save()
			set_billing(previous_billing)
			frappe.db.commit()

			results = self._run_after_snapshot(
				lambda: frappe.db.get_single_value("Treasury Settings", "enable_treasury"),
				enable_from_snapshot, lambda: set_billing(other_currency), "Administrator",
			)
			self.assertEqual(results[0][0], "ok", results)
			self._assert_business_rejection(results, "does not match active Treasury Enablement Cycle")
			frappe.db.rollback()
			self.assertEqual(frappe.db.get_single_value("Billing Settings", "default_currency"), previous_billing)
			self.assertEqual(
				frappe.db.get_value("Treasury Enablement Cycle", {"status": "Active"}, "currency"),
				previous_billing,
			)
		finally:
			_reset_disposable_treasury_state()
			set_billing(previous_billing)
			frappe.db.set_single_value("System Settings", {
				"currency": saved_currency, "language": saved_language, "time_zone": saved_zone,
			})
			frappe.db.set_default("currency", previous_default)
			frappe.db.commit()
			frappe.clear_cache()

	def test_closing_with_difference_blocks_concurrent_disable(self):
		operator = self._create_user("diff-close", ["Collections User"])
		frappe.get_doc({"doctype": "Collection User", "user": operator, "enabled": 1}).insert()
		point = self._setup_enabled_point("closing difference")
		cycle = self._enable_and_open_point(point.name, 20)
		frappe.set_user(operator)
		sess_res = open_cash_session(point.name, counted_opening_cash=20)
		session = frappe.get_doc("Cash Session", sess_res["name"])
		frappe.db.commit()
		frappe.set_user("Administrator")

		def disable():
			doc = frappe.get_single("Treasury Settings")
			doc.enable_treasury = 0
			doc.save()

		results = _run_two_threads_isolated(
			self.site, disable, lambda: close_session(session.name, 17, closing_difference_reason="Short count"),
			user_b=operator,
		)
		self.assertEqual(results[1][0], "ok", results)
		self._assert_business_rejection(results, "is Open|is pending")
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Treasury Enablement Cycle", cycle, "status"), "Active")
		self.assertEqual(frappe.db.get_value("Cash Session", session.name, "status"), "Closed")
		self.assertEqual(frappe.db.get_value(
			"Treasury Reconciliation Item", {"cash_session": session.name}, "pending_amount"
		), 3)

	def test_container_deletion_observes_concurrent_opening_reference(self):
		self._create_treasury_account_committed("Administrator")
		point = self._setup_enabled_point("reference")
		self._enable()
		account = frappe.get_all("Treasury Account", pluck="name")[0]
		for target_type, target_name in ((point.doctype, point.name), ("Treasury Account", account)):
			with self.subTest(target_type=target_type):
				def open_balance():
					frappe.get_doc({
						"doctype": "Treasury Opening Balance", "target_type": target_type,
						"target_name": target_name, "opening_amount": 50,
						"justification": "Confirmed before a concurrent deletion",
					}).insert().submit()

				def snapshot():
					self.assertEqual(frappe.db.sql("SELECT @@tx_isolation")[0][0], "REPEATABLE-READ")
					self.assertFalse(frappe.db.exists("Treasury Opening Balance", {"target_name": target_name}))

				results = self._run_after_snapshot(
					snapshot, open_balance, lambda: frappe.delete_doc(target_type, target_name), "Administrator"
				)
				self._assert_business_rejection(results, "referenced by Treasury Opening Balance")
				frappe.db.rollback()
				head = frappe.db.get_value(target_type, target_name, "ledger_head")
				self.assertEqual(frappe.db.get_value("Treasury Ledger Entry", head, "container_name"), target_name)
				self.assertEqual(frappe.db.count("Treasury Opening Balance", {
					"target_type": target_type, "target_name": target_name, "treasury_ledger_entry": head, "docstatus": 1,
				}), 1)

	def test_opening_cannot_reference_concurrently_deleted_container(self):
		self._create_treasury_account_committed("Administrator")
		point = self._setup_enabled_point("removed")
		account = frappe.get_all("Treasury Account", pluck="name")[0]
		operator = self._create_user("remaining", ["Collections User"])
		frappe.get_doc({"doctype": "Collection User", "user": operator, "enabled": 1}).insert()
		self._setup_enabled_point("remaining")
		self._enable()
		for target_type, target_name in ((point.doctype, point.name), ("Treasury Account", account)):
			with self.subTest(target_type=target_type):
				def open_balance():
					frappe.get_doc({
						"doctype": "Treasury Opening Balance", "target_type": target_type,
						"target_name": target_name, "opening_amount": 20,
						"justification": "Stale view of a removed container",
					}).insert().submit()

				results = self._run_after_snapshot(
					lambda: frappe.db.exists(target_type, target_name),
					lambda: frappe.delete_doc(target_type, target_name),
					open_balance,
					"Administrator",
				)
				self._assert_business_rejection(results, "does not exist")
				frappe.db.rollback()
				self.assertFalse(frappe.db.exists(target_type, target_name))
				self.assertFalse(frappe.db.exists("Treasury Opening Balance", {"target_name": target_name}))
				self.assertFalse(frappe.db.exists("Treasury Ledger Entry", {"container_name": target_name}))

	def test_account_type_change_rejected_after_concurrent_opening(self):
		self._create_treasury_account_committed("Administrator")
		account = frappe.get_all("Treasury Account", pluck="name")[0]
		self._enable()

		def change_type():
			doc = frappe.get_doc("Treasury Account", account)
			doc.account_type = "Bank"
			doc.bank_name = "Fixture"
			doc.save()

		results = self._run_after_snapshot(
			lambda: self.assertFalse(frappe.db.exists("Treasury Ledger Entry", {"container_name": account})),
			lambda: self._opening_draft(account).submit(),
			change_type,
			"Administrator",
		)
		self._assert_business_rejection(results, "Account Type cannot be changed")
		frappe.db.rollback()
		row = frappe.db.get_value("Treasury Account", account, ["account_type", "ledger_head"], as_dict=True)
		self.assertEqual(row.account_type, "Main Cash")
		self.assertEqual(frappe.db.get_value("Treasury Ledger Entry", row.ledger_head, "amount"), 20)

	def test_operator_deletion_observes_concurrent_cash_session(self):
		user = self._create_user("referenced", ["Collections User"])
		operator = frappe.get_doc({"doctype": "Collection User", "user": user, "enabled": 1}).insert()
		point = self._setup_enabled_point("operator-reference")
		cycle = self._enable_and_open_point(point.name, 20)

		def open_session():
			frappe.set_user(user)
			open_cash_session(point.name, counted_opening_cash=20)

		results = self._run_after_snapshot(
			lambda: self.assertFalse(frappe.db.exists("Cash Session", {"collection_user": operator.name})),
			open_session,
			lambda: frappe.delete_doc(operator.doctype, operator.name),
			"Administrator",
		)
		self._assert_business_rejection(results, "referenced by Cash Session")
		frappe.db.rollback()
		self.assertTrue(frappe.db.exists(operator.doctype, operator.name))
		self.assertEqual(frappe.db.count("Cash Session", {
			"enablement_cycle": cycle, "collection_user": operator.name, "status": "Open",
		}), 1)

	def test_denomination_edit_and_deletion_observe_a_concurrent_count(self):
		user = self._create_user("count", ["Collections User"])
		frappe.get_doc({"doctype": "Collection User", "user": user, "enabled": 1}).insert()
		coins = [frappe.get_doc({
			"doctype": "Currency Denomination", "currency": self.currency,
			"denomination_type": "Coin", "denomination_value": value,
		}).insert() for value in (1, 2)]
		points = [self._setup_enabled_point(label) for label in ("coin-edit", "coin-delete")]
		settings = frappe.get_single("Treasury Settings")
		settings.cash_count_mode = "By Denomination"
		settings.enable_treasury = 1
		settings.save()
		frappe.db.commit()

		def edit(coin):
			doc = frappe.get_doc(coin.doctype, coin.name)
			doc.denomination_value = 10
			doc.save()

		for point, coin, mutate, message in (
			(points[0], coins[0], edit, "cannot be modified once used"),
			(points[1], coins[1], lambda doc: frappe.delete_doc(doc.doctype, doc.name), "used in cash counts"),
		):
			with self.subTest(coin=coin.name):
				def count():
					frappe.get_doc({
						"doctype": "Treasury Opening Balance", "target_type": point.doctype, "target_name": point.name,
						"opening_amount": coin.denomination_value, "justification": "Concurrent denomination count",
						"denominations": [{"denomination": coin.name, "quantity": 1}],
					}).insert().submit()

				results = self._run_after_snapshot(
					lambda: self.assertFalse(frappe.db.exists("Cash Count Denomination", {"denomination": coin.name})),
					count,
					lambda: mutate(coin),
					"Administrator",
				)
				self._assert_business_rejection(results, message)
				frappe.db.rollback()
				self.assertEqual(frappe.db.get_value(coin.doctype, coin.name, "denomination_value"), coin.denomination_value)
				self.assertEqual(frappe.db.count("Cash Count Denomination", {"denomination": coin.name}), 1)
		unused = frappe.get_doc({
			"doctype": "Currency Denomination", "currency": self.currency,
			"denomination_type": "Coin", "denomination_value": 4,
		}).insert()
		frappe.delete_doc(unused.doctype, unused.name)
		self.assertFalse(frappe.db.exists(unused.doctype, unused.name))

	def test_independent_denomination_openings_share_catalog_without_serializing(self):
		user = self._create_user("count-parallel", ["Collections User"])
		frappe.get_doc({"doctype": "Collection User", "user": user, "enabled": 1}).insert()
		coin = frappe.get_doc({
			"doctype": "Currency Denomination", "currency": self.currency,
			"denomination_type": "Coin", "denomination_value": 1,
		}).insert()
		points = [self._setup_enabled_point(label) for label in ("count-left", "count-right")]
		settings = frappe.get_single("Treasury Settings")
		settings.cash_count_mode = "By Denomination"
		settings.enable_treasury = 1
		settings.save()
		drafts = [frappe.get_doc({
			"doctype": "Treasury Opening Balance", "target_type": point.doctype, "target_name": point.name,
			"opening_amount": 2, "justification": "Parallel counts with a shared denomination",
			"denominations": [{"denomination": coin.name, "quantity": 2}],
		}).insert().name for point in points]
		frappe.db.commit()
		ready = threading.Barrier(2, timeout=12)
		autoname = TreasuryLedgerEntry.autoname

		def at_append(entry):
			ready.wait()
			return autoname(entry)

		with patch.object(TreasuryLedgerEntry, "autoname", at_append):
			results = _run_two_threads_isolated(self.site, *(
				lambda name=name: frappe.get_doc("Treasury Opening Balance", name).submit().name for name in drafts
			))
		self.assertEqual([state for state, _ in results], ["ok", "ok"], results)
		frappe.db.rollback()
		self.assertEqual(frappe.db.count("Treasury Ledger Entry", {"enablement_cycle": settings.current_enablement_cycle}), 2)
		self.assertEqual(frappe.db.count("Cash Count Denomination", {"denomination": coin.name}), 2)

	def _denomination_closure_context(self):
		users = [self._create_user(label, ["Collections User"]) for label in ("count-left", "count-right")]
		manager = self._create_user("count-manager", ["Treasury Manager"])
		for user in users:
			frappe.get_doc({"doctype": "Collection User", "user": user, "enabled": 1}).insert()
		point = self._setup_enabled_point("denomination readiness")
		original_precision = frappe.db.get_single_value("System Settings", "currency_precision")
		frappe.db.set_single_value("System Settings", "currency_precision", "9")

		def restore_precision():
			frappe.db.set_single_value("System Settings", "currency_precision", original_precision)
			frappe.db.commit()
			frappe.clear_cache()

		self.addCleanup(restore_precision)
		coins = [frappe.get_doc({
			"doctype": "Currency Denomination", "currency": self.currency,
			"denomination_type": "Coin", "denomination_value": str(value),
		}).insert().name for value in (Decimal("0.100000000"), Decimal("0.050000001"))]
		settings = frappe.get_single("Treasury Settings")
		settings.cash_count_mode = "By Denomination"
		settings.enable_treasury = 1
		settings.save()
		frappe.db.commit()
		return users, manager, coins, settings.current_enablement_cycle, point.name

	def _open_counted_session(self, user, point, coin):
		rows = [{"denomination": coin, "quantity": 4}]
		frappe.get_doc({
			"doctype": "Treasury Opening Balance", "target_type": "Collection Point", "target_name": point,
			"opening_amount": "0.400000000", "denominations": rows, "justification": "Counted opening",
		}).insert().submit()
		try:
			frappe.set_user(user)
			sess_res = open_cash_session(point, counted_opening_cash="0.400000000", opening_denominations=rows)
			session = frappe.get_doc("Cash Session", sess_res["name"])
			frappe.db.commit()
		finally:
			frappe.set_user("Administrator")
		return session

	def _assert_counted_closure(self, session, result, actor, exceptional, coin, qty, counted):
		expected = Decimal("0.400000000")
		diff = counted - expected
		doc = frappe.get_doc("Cash Session", session.name)
		self.assertEqual((doc.status, doc.docstatus, doc.closed_by_user), ("Closed", 1, actor))
		self.assertEqual((doc.collection_user, doc.is_exceptional_closure), (session.collection_user, exceptional))
		self.assertEqual((result["name"], result["status"], result["closed_by_user"]), (doc.name, "Closed", actor))
		stored = frappe.db.sql(
			"""SELECT CAST(expected_closing_cash AS CHAR), CAST(counted_closing_cash AS CHAR),
					  CAST(closing_difference AS CHAR) FROM `tabCash Session` WHERE name = %s""",
			doc.name,
		)[0]
		self.assertEqual(tuple(map(Decimal, stored)), (expected, counted, diff))
		self.assertEqual(len(doc.opening_denominations), 1)
		self.assertEqual(doc.opening_snapshot_json, session.opening_snapshot_json)
		self.assertEqual(len(doc.closing_denominations), 1)
		row = doc.closing_denominations[0]
		self.assertEqual((row.denomination, row.quantity, row.count_stage), (coin, qty, "Closing"))
		self.assertEqual(Decimal(str(row.subtotal)), counted)
		snapshot = json.loads(doc.closing_snapshot_json)
		self.assertEqual(snapshot["closing_count"]["closing_difference"], str(diff))
		self.assertEqual(snapshot["closing_denominations"][0]["subtotal"], str(counted))
		self.assertEqual(snapshot["closure_audit"]["closed_by_user"], actor)
		kind = "Surplus" if diff > 0 else "Shortage"
		movements = frappe.get_all("Treasury Ledger Entry", filters={"cash_session": doc.name}, fields=[
			"name", "movement_type", "amount", "physical_delta", "idempotency_key",
		])
		items = frappe.get_all("Treasury Reconciliation Item", filters={"cash_session": doc.name}, fields=[
			"name", "item_type", "origin_stage", "pending_amount", "treasury_ledger_entry",
		])
		self.assertEqual((len(movements), len(items)), (int(bool(diff)), int(bool(diff))))
		if diff:
			movement, item = movements[0], items[0]
			self.assertEqual((movement.name, item.name), (doc.closing_ledger_entry, doc.closing_reconciliation_item))
			self.assertEqual((movement.movement_type, movement.idempotency_key), (
				f"Closing Cash {kind}", f"CSES-CLOSE:{doc.name}",
			))
			self.assertEqual((Decimal(str(movement.amount)), Decimal(str(movement.physical_delta))), (abs(diff), diff))
			self.assertEqual((item.item_type, item.origin_stage, item.treasury_ledger_entry), (
				f"Cash {kind}", "Closing", movement.name,
			))
			self.assertEqual(Decimal(str(item.pending_amount)), abs(diff))
			self.assertEqual(snapshot["reconciliation_items"][0]["name"], item.name)
		else:
			self.assertFalse(doc.closing_ledger_entry or doc.closing_reconciliation_item)
			self.assertEqual(snapshot["reconciliation_items"], [])
		balances = get_container_balances("Collection Point", doc.collection_point, doc.enablement_cycle)
		reserve = max(diff, Decimal("0"))
		self.assertEqual(balances["entry_count"], 1 + int(bool(diff)))
		self.assertEqual(balances["physical_balance"], counted)
		self.assertEqual(balances["encumbered_balance"], reserve)
		self.assertEqual(balances["effective_reserved"], min(counted, reserve))
		self.assertEqual(balances["impaired_reserve"], Decimal("0"))
		self.assertEqual(balances["available_balance"], counted - reserve)

	def test_independent_denomination_closures_with_and_without_differences(self):
		users, manager, coins, _, _ = self._denomination_closure_context()
		values = (Decimal("0.100000000"), Decimal("0.050000001"))
		scenarios = (
			("two surpluses, shared denomination, ordinary", ((0, 5, False), (0, 6, False)), 5),
			("two shortages, distinct denominations, exceptional", ((0, 3, True), (1, 6, True)), 3),
			("surplus and shortage, distinct denominations, mixed closure", ((1, 9, False), (0, 3, True)), 3),
			("surplus and exact count, shared denomination, mixed closure", ((0, 5, True), (0, 4, False)), 3),
			("two exact counts, shared denomination, ordinary", ((0, 4, False), (0, 4, False)), 5),
		)
		for label, counts, repetitions in scenarios:
			for repetition in range(repetitions):
				with self.subTest(scenario=label, repetition=repetition + 1):
					points = [self._setup_enabled_point(f"close-{index}-{uuid.uuid4().hex[:6]}").name for index in range(2)]
					sessions = [self._open_counted_session(user, point, coins[0]) for user, point in zip(users, points, strict=True)]
					ready_to_write = threading.Barrier(2, timeout=12)
					ready_for_series = threading.Barrier(2, timeout=12)
					current_time = cash_session.local_now
					record_movement = cash_session.record_treasury_movement
					two_movements = all(values[index] * qty != Decimal("0.400000000") for index, qty, _ in counts)

					def at_validated_closing_count():
						ready_to_write.wait()
						return current_time()

					def at_movement(**kwargs):
						if two_movements:
							# Reproduce the order where both transactions reach the
							# movement writer before either acquires the series lock.
							ready_for_series.wait()
						return record_movement(**kwargs)

					def close(doc, index, qty, exceptional):
						connection, isolation = frappe.db.sql("SELECT CONNECTION_ID(), @@tx_isolation")[0]
						self.assertEqual(isolation, "REPEATABLE-READ")
						frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 15")
						args = {
							"session_name": doc.name, "closing_difference_reason": "Counted cash difference",
							"closing_denominations": [{"denomination": coins[index], "quantity": qty}],
						}
						if exceptional:
							return connection, close_session_exceptionally(exceptional_closure_reason="Custodian unavailable", **args)
						return connection, close_session(**args)

					actors = [manager if exceptional else user for user, (_, _, exceptional) in zip(users, counts, strict=True)]
					jobs = [lambda doc=doc, count=count: close(doc, *count) for doc, count in zip(sessions, counts, strict=True)]
					with (
						patch.object(cash_session, "local_now", at_validated_closing_count),
						patch.object(cash_session, "record_treasury_movement", at_movement),
					):
						results = _run_two_threads_isolated(self.site, *jobs, *actors)
					self.assertEqual([state for state, _ in results], ["ok", "ok"], results)
					self.assertNotEqual(results[0][1][0], results[1][1][0])
					frappe.db.rollback()
					for doc, actor, (_, (_, result)), (index, qty, exceptional) in zip(sessions, actors, results, counts, strict=True):
						self._assert_counted_closure(doc, result, actor, exceptional, coins[index], qty, values[index] * qty)

	def test_denomination_closure_failure_rolls_back_difference_and_financial_effects(self):
		users, _, coins, cycle, point = self._denomination_closure_context()
		session = self._open_counted_session(users[0], point, coins[0])
		head = frappe.db.get_value("Collection Point", point, "ledger_head")
		insert_child = CashCountDenomination.db_insert
		run_method = cash_session.CashSession.run_method
		change_events = []

		def observe_change(doc, method, *args, **kwargs):
			if method in ("before_change", "on_change"):
				self.assertEqual(doc.get_doc_before_save().status, "Open")
				self.assertEqual(doc.closing_difference, Decimal("0.050000009"))
				stored = frappe.db.get_value("Cash Session", doc.name, "closing_difference")
				change_events.append((method, Decimal(str(stored or 0))))
			return run_method(doc, method, *args, **kwargs)

		def fail_after_count_insert(child):
			insert_child(child)
			self.assertEqual(
				Decimal(str(frappe.db.get_value("Cash Session", session.name, "closing_difference"))),
				Decimal("0.050000009"),
			)
			self.assertEqual(frappe.db.count("Treasury Ledger Entry", {"cash_session": session.name}), 1)
			self.assertEqual(frappe.db.count("Treasury Reconciliation Item", {"cash_session": session.name}), 1)
			self.assertNotEqual(frappe.db.get_value("Collection Point", point, "ledger_head"), head)
			raise RuntimeError("Injected failure after inserting the closing count")

		args = {
			"closing_denominations": [{"denomination": coins[1], "quantity": 9}],
			"closing_difference_reason": "Counted cash difference",
		}
		try:
			frappe.set_user(users[0])
			with (
				patch.object(CashCountDenomination, "db_insert", fail_after_count_insert),
				patch.object(cash_session.CashSession, "run_method", observe_change),
			):
				with self.assertRaisesRegex(RuntimeError, "Injected failure"):
					close_session(session.name, **args)
			self.assertEqual(change_events, [("before_change", Decimal("0")), ("on_change", Decimal("0.050000009"))])
			frappe.db.rollback()
			doc = frappe.get_doc("Cash Session", session.name)
			self.assertEqual((doc.status, doc.closing_difference), ("Open", 0))
			self.assertFalse(doc.closing_denominations or doc.closing_snapshot_json or doc.closed_at)
			self.assertFalse(doc.closing_ledger_entry or doc.closing_reconciliation_item)
			self.assertEqual(frappe.db.count("Treasury Ledger Entry", {"cash_session": session.name}), 0)
			self.assertEqual(frappe.db.count("Treasury Reconciliation Item", {"cash_session": session.name}), 0)
			self.assertEqual(frappe.db.get_value("Collection Point", point, "ledger_head"), head)
			self.assertEqual(get_container_balances("Collection Point", point, cycle)["physical_balance"], Decimal("0.400000000"))
			result = close_session(session.name, **args)
			frappe.db.commit()
			with self.assertRaisesRegex(frappe.ValidationError, "is not Open"):
				close_session(session.name, **args)
			frappe.db.rollback()
		finally:
			frappe.set_user("Administrator")
		self._assert_counted_closure(session, result, users[0], False, coins[1], 9, Decimal("0.450000009"))

	def test_disabling_account_observes_concurrent_reserve_or_reconciliation(self):
		for case, message in (("reserve", "active reserves exist"), ("item", "reconciliation item .* is pending")):
			with self.subTest(case=case):
				_reset_disposable_treasury_state()
				self._create_treasury_account_committed("Administrator")
				account = frappe.get_all("Treasury Account", pluck="name")[0]
				cycle = self._enable()
				opening = self._opening_draft(account).submit()
				frappe.db.commit()

				def add_fixture():
					frappe.db.get_value("Treasury Account", account, "name", for_update=True)
					if case == "reserve":
						entry = frappe.copy_doc(frappe.get_doc("Treasury Ledger Entry", opening.treasury_ledger_entry))
						entry.name = "synthetic-reserve"
						entry.docstatus = 0
						entry.movement_type = "Synthetic reserve"
						entry.idempotency_key = "synthetic-reserve"
						entry.physical_delta = 0
						entry.expense_hold_delta = 5
						entry.encumbered_balance_after = 5
						entry.effective_reserved_after = 5
						entry.available_delta = -5
						entry.available_balance_after = 15
						entry.balance_components = '{"entry_count":2,"reserves":["0","0","0","5"]}'
						BaseDocument.db_insert(entry)
						frappe.db.set_value("Treasury Account", account, "ledger_head", entry.name, update_modified=False)
					else:
						item = frappe.get_doc({
							"doctype": "Treasury Reconciliation Item", "name": "synthetic-pending",
							"enablement_cycle": cycle, "container_type": "Treasury Account", "container_name": account,
							"idempotency_key": "synthetic-pending", "status": "Open", "pending_amount": 5,
						})
						BaseDocument.db_insert(item)

				def disable():
					doc = frappe.get_doc("Treasury Account", account)
					doc.enabled = 0
					doc.save()

				results = self._run_after_snapshot(
					lambda: frappe.db.get_value("Treasury Account", account, "ledger_head"),
					add_fixture, disable, "Administrator",
				)
				self._assert_business_rejection(results, message)
				frappe.db.rollback()
				self.assertEqual(frappe.db.get_value("Treasury Account", account, "enabled"), 1)
				if case == "reserve":
					self.assertEqual(get_container_balances("Treasury Account", account, cycle)["expense_held"], 5)
				else:
					self.assertEqual(frappe.db.get_value("Treasury Reconciliation Item", "synthetic-pending", "pending_amount"), 5)

	def _create_treasury_account_committed(self, user_email: str):
		acc = frappe.get_doc(
			{
				"doctype": "Treasury Account",
				"account_name": f"ReactAcc {self.tag}-{uuid.uuid4().hex[:6]}",
				"account_type": "Main Cash",
				"enabled": 1,
			}
		).insert()
		frappe.db.commit()
		return acc

	def _seed_contract_and_debt_committed(self, contract_suffix: str, amount: float = 200.0) -> tuple[str, str]:
		sub_name = f"SUB-CONC-{contract_suffix}-{self.tag}"
		frappe.get_doc(
			{
				"doctype": "Subscriber",
				"name": sub_name,
				"full_name": f"Conc Subscriber {contract_suffix}",
				"primary_phone": "91234567",
				"primary_phone_region": "HN",
				"primary_phone_national": "91234567",
				"primary_phone_e164": "+50491234567",
			}
		).db_insert()
		contract_name = f"SC-CONC-{contract_suffix}-{self.tag}"
		frappe.get_doc(
			{
				"doctype": "Service Contract",
				"name": contract_name,
				"docstatus": 1,
				"subscriber": sub_name,
				"full_name": f"Conc Subscriber {contract_suffix}",
				"status": "Active",
				"start_date": "2026-01-01",
			}
		).db_insert()
		if not frappe.db.exists("Billing Year", "2026"):
			frappe.get_doc({"doctype": "Billing Year", "name": "2026", "year_name": "2026"}).db_insert()
		bill_name = f"MB-CONC-{contract_suffix}-{self.tag}"
		frappe.get_doc(
			{
				"doctype": "Monthly Bill",
				"name": bill_name,
				"service_contract": contract_name,
				"docstatus": 1,
				"grand_total": amount,
				"fiscal_month": "January",
				"fiscal_year": "2026",
				"start_date": "2026-01-01",
				"end_date": "2026-01-31",
				"posting_date": "2026-01-01",
				"status": "Unpaid",
			}
		).db_insert()
		dle_name = f"DLE-CONC-{contract_suffix}-{self.tag}"
		frappe.get_doc(
			{
				"doctype": "Debt Ledger Entry",
				"name": dle_name,
				"service_contract": contract_name,
				"entry_type": "Monthly Fee",
				"billing_period": "01-2026",
				"due_date": "2026-02-05",
				"amount": amount,
				"outstanding_amount": amount,
				"paid_amount": 0,
				"status": "Unpaid",
				"reference_doctype": "Monthly Bill",
				"reference_name": bill_name,
			}
		).db_insert()
		frappe.db.commit()
		return contract_name, dle_name

	def test_series_gap_lock_vs_atomic_counter_concurrency(self):
		"""Empirically verify native getseries gap-lock deadlock on missing .YY. key vs atomic naming.py."""
		from frappe.model.naming import getseries
		from qota.treasury.naming import _increment_series

		missing_native_key = f"NATGAP-{self.tag}-"
		sync_barrier = threading.Barrier(2, timeout=10)

		def native_first_claim():
			# Both transactions acquire gap lock on missing key via SELECT ... FOR UPDATE before INSERT -> 1213 deadlock!
			frappe.db.sql("SELECT `current` FROM `tabSeries` WHERE `name`=%s FOR UPDATE", (missing_native_key,))
			sync_barrier.wait()
			return getseries(missing_native_key, 5)

		res_nat = _run_two_threads_isolated(self.site, native_first_claim, native_first_claim)
		self.assertEqual([r[0] for r in res_nat].count("err"), 1, f"Expected gap-lock deadlock on missing key: {res_nat}")

		atomic_key = f"ATMGAP-{self.tag}-"
		res_atm = _run_two_threads_isolated(
			self.site,
			lambda: _increment_series(atomic_key, 5),
			lambda: _increment_series(atomic_key, 5),
		)
		self.assertEqual([r[0] for r in res_atm], ["ok", "ok"], res_atm)
		self.assertEqual(sorted(r[1] for r in res_atm), ["00001", "00002"])
		frappe.db.sql("DELETE FROM `tabSeries` WHERE name IN (%s, %s)", (missing_native_key, atomic_key))
		frappe.db.commit()

	def test_concurrent_non_cash_receipts_same_contract_serialized(self):
		"""Two concurrent non-cash Payment Receipts on the same contract allow at most 1 Pending Verification."""
		from qota.collections.doctype.payment_verification.payment_verification import (
			approve_payment_verification,
			reject_payment_verification,
		)

		u1 = self._create_user("pr1", ["Collections User"])
		u2 = self._create_user("pr2", ["Collections User"])
		frappe.get_doc({"doctype": "Collection User", "user": u1, "enabled": 1}).insert()
		frappe.get_doc({"doctype": "Collection User", "user": u2, "enabled": 1}).insert()
		cp1 = self._setup_enabled_point("PRPt1")
		cp2 = self._setup_enabled_point("PRPt2")
		self._enable_and_open_point(cp1.name, 100.0)
		self._enable_and_open_point(cp2.name, 100.0)
		frappe.set_user(u1)
		open_cash_session(cp1.name, counted_opening_cash=100.0)
		frappe.set_user(u2)
		open_cash_session(cp2.name, counted_opening_cash=100.0)
		frappe.set_user("Administrator")
		contract_name, dle_name = self._seed_contract_and_debt_committed("DUPPR", 200.0)

		def submit_non_cash(ref_code: str, contract=contract_name, debt=dle_name):
			def _fn():
				pr = frappe.get_doc(
					{
						"doctype": "Payment Receipt",
						"service_contract": contract,
						"payment_date": today(),
						"mode_of_payment": "Bank Transfer",
						"reference_no": ref_code,
						"payment_items": [{"debt_ledger_entry": debt, "amount": 200.0}],
					}
				)
				pr.insert()
				pr.submit()
				return pr.name

			return _fn

		res_a, res_b = _run_two_threads_isolated(
			self.site,
			submit_non_cash("TRF-CONC-A"),
			submit_non_cash("TRF-CONC-B"),
			u1,
			u2,
		)
		self.assertEqual([res_a[0], res_b[0]].count("ok"), 1, f"Expected strictly 1 pending receipt: {res_a} / {res_b}")
		self.assertEqual(
			frappe.db.count("Payment Receipt", {"service_contract": contract_name, "docstatus": 1, "status": "Pending Verification"}),
			1,
		)
		pv_name = frappe.db.get_value("Payment Verification", {"service_contract": contract_name, "status": "Pending"}, "name")
		self.assertTrue(pv_name)

		# Now race approve vs reject on that single Payment Verification!
		bank = frappe.get_doc(
			{
				"doctype": "Treasury Account",
				"account_name": f"ConcBank {self.tag}",
				"account_type": "Bank",
				"bank_name": "Test Bank",
				"enabled": 1,
			}
		).insert()
		mgr = self._create_user("pvmgr", ["Treasury Manager"])
		frappe.get_doc({
			"doctype": "Treasury Opening Balance",
			"target_type": "Treasury Account",
			"target_name": bank.name,
			"posting_date": today(),
			"opening_amount": 0,
			"justification": "Bank verification concurrency",
		}).insert().submit()
		frappe.db.commit()

		res_ver = _run_two_threads_isolated(
			self.site,
			lambda: approve_payment_verification(pv_name, destination_account=bank.name),
			lambda: reject_payment_verification(pv_name, "Concurrent rejection attempt"),
			mgr,
			mgr,
		)
		self.assertEqual([r[0] for r in res_ver].count("ok"), 1, f"Expected strictly 1 verification decision: {res_ver}")
		frappe.db.rollback()
		pv_status = frappe.db.get_value("Payment Verification", pv_name, "status")
		self.assertIn(pv_status, ("Approved", "Rejected"))
		if pv_status == "Approved":
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle_name, "status"), "Paid")
			self.assertEqual(
				frappe.db.count("Treasury Ledger Entry", {"reference_doctype": "Payment Verification", "reference_name": pv_name}),
				1,
			)
		else:
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle_name, "status"), "Unpaid")
			self.assertEqual(
				frappe.db.count("Treasury Ledger Entry", {"reference_doctype": "Payment Verification", "reference_name": pv_name}),
				0,
			)

		# Two different contracts can await verification, but the same bank
		# reference cannot settle both, even if both read views start before approval.
		second_contract, second_debt = self._seed_contract_and_debt_committed("BANKREF2", 200.0)
		third_contract, third_debt = self._seed_contract_and_debt_committed("BANKREF3", 200.0)
		refs = (
			submit_non_cash(f" REF  {self.tag}", second_contract, second_debt),
			submit_non_cash(f"ref {self.tag} ", third_contract, third_debt),
		)
		for user, create in zip((u1, u2), refs, strict=True):
			frappe.set_user(user)
			create()
		frappe.set_user("Administrator")
		frappe.db.commit()
		verifications = [
			frappe.db.get_value("Payment Verification", {"service_contract": contract}, "name")
			for contract in (second_contract, third_contract)
		]
		gate = threading.Barrier(2, timeout=10)

		def approve_from_old_snapshot(name):
			frappe.db.get_value("Payment Verification", name, "status")
			gate.wait()
			return approve_payment_verification(name, destination_account=bank.name)

		results = _run_two_threads_isolated(
			self.site,
			lambda: approve_from_old_snapshot(verifications[0]),
			lambda: approve_from_old_snapshot(verifications[1]),
			mgr,
			mgr,
		)
		self.assertEqual(sorted(r[0] for r in results), ["err", "ok"], results)
		self.assertIn("already registered", next(r[1][1] for r in results if r[0] == "err"))
		frappe.db.rollback()
		self.assertEqual(
			sorted(frappe.db.get_value("Payment Verification", name, "status") for name in verifications),
			["Approved", "Pending"],
		)
		self.assertEqual(
			frappe.db.count("Treasury Ledger Entry", {
				"reference_doctype": "Payment Verification", "reference_name": ("in", verifications),
			}),
			1,
		)

	def test_concurrent_custodial_reapplication_and_expense_vs_refund_serialized(self):
		"""Concurrent custodial reapplications and concurrent expense vs refund never overdraw balances."""
		from qota.collections.doctype.payment_receipt.payment_receipt import cancel_payment_receipt_with_reason

		mgr = self._create_user("custmgr", ["Treasury Manager", "Collections Manager"])
		cashier = self._create_user("custcsh", ["Collections User"])
		frappe.get_doc({"doctype": "Collection User", "user": cashier, "enabled": 1}).insert()
		cp = self._setup_enabled_point("CustPt")
		cycle = self._enable_and_open_point(cp.name, 100.0)
		bank = frappe.get_doc(
			{
				"doctype": "Treasury Account",
				"account_name": f"CustBank {self.tag}",
				"account_type": "Bank",
				"bank_name": "Custody Bank",
				"enabled": 1,
			}
		).insert()
		frappe.get_doc(
			{
				"doctype": "Treasury Opening Balance",
				"target_type": "Treasury Account",
				"target_name": bank.name,
				"opening_amount": 300.0,
				"justification": "Initial bank funds",
			}
		).insert().submit()
		frappe.set_user(cashier)
		open_cash_session(cp.name, counted_opening_cash=100.0)
		frappe.set_user("Administrator")

		c_orig, dle_orig = self._seed_contract_and_debt_committed("CUSTORIG", 150.0)
		c_a, dle_a = self._seed_contract_and_debt_committed("CUSTA", 150.0)
		c_b, dle_b = self._seed_contract_and_debt_committed("CUSTB", 150.0)

		frappe.set_user(cashier)
		pr_orig = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": c_orig,
				"payment_date": today(),
				"mode_of_payment": "Cash",
				"payment_items": [{"debt_ledger_entry": dle_orig, "amount": 150.0}],
			}
		)
		pr_orig.insert()
		pr_orig.submit()
		frappe.db.commit()

		frappe.set_user(mgr)
		cancel_payment_receipt_with_reason(
			pr_orig.name,
			"Wrong contract payment retained in custody",
			cancellation_fund_treatment="Retain in Custody",
			container_type="Collection Point",
			container_name=cp.name,
		)
		frappe.db.commit()

		def reapply_to(contract_id: str, dle_id: str):
			def _fn():
				doc = frappe.get_doc(
					{
						"doctype": "Payment Receipt",
						"service_contract": contract_id,
						"payment_date": today(),
						"mode_of_payment": "Combined",
						"payment_methods": [
							{
								"payment_method": "Custodial Reapplication",
								"amount": 150.0,
								"custodial_source_receipt": pr_orig.name,
							}
						],
						"payment_items": [{"debt_ledger_entry": dle_id, "amount": 150.0}],
					}
				)
				doc.insert()
				doc.submit()
				return doc.name

			return _fn

		res_cust = _run_two_threads_isolated(
			self.site,
			reapply_to(c_a, dle_a),
			reapply_to(c_b, dle_b),
			cashier,
			cashier,
		)
		self.assertEqual([r[0] for r in res_cust].count("ok"), 1, f"Custodial double spend must fail: {res_cust}")
		frappe.db.rollback()
		self.assertEqual(Decimal(str(frappe.db.get_value("Payment Receipt", pr_orig.name, "custodial_remaining_amount"))), Decimal("0.00"))

		# Now race two Expense Receipts of 200.00 each against Bank's 300.00 available balance!
		frappe.set_user("Administrator")
		cat = frappe.get_doc({"doctype": "Expense Category", "category_name": f"ConcCat {self.tag}", "is_active": 1}).insert()
		ben = frappe.get_doc({"doctype": "Treasury Beneficiary", "beneficiary_name": f"ConcBen {self.tag}", "beneficiary_type": "Individual", "enabled": 1}).insert()
		frappe.db.commit()

		def submit_expense(ref_no: str):
			def _fn():
				exp = frappe.get_doc(
					{
						"doctype": "Expense Receipt",
						"posting_date": today(),
						"expense_category": cat.name,
						"treasury_beneficiary": ben.name,
						"funding_source_type": "Treasury Account",
						"treasury_account": bank.name,
						"payment_method": "Bank Transfer",
						"reference_no": ref_no,
						"amount": 200.0,
						"description": "Concurrent expense check",
					}
				)
				exp.insert()
				exp.submit()
				return exp.name

			return _fn

		res_exp = _run_two_threads_isolated(
			self.site,
			submit_expense("EXP-REF-1"),
			submit_expense("EXP-REF-2"),
			mgr,
			mgr,
		)
		self.assertEqual([r[0] for r in res_exp].count("ok"), 1, f"Overdraft expense must fail: {res_exp}")
		frappe.db.rollback()
		self.assertEqual(get_container_balances("Treasury Account", bank.name, cycle)["available_balance"], Decimal("100.00"))

	def _corrective_receipt(self, contract, debt, amount, *, methods=None):
		return frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": contract, "payment_date": today(),
			"mode_of_payment": "Combined" if methods else "Cash",
			"payment_methods": methods or [],
			"payment_items": [{"debt_ledger_entry": debt, "amount": amount}],
		}).insert()

	def _corrective_custody(self, suffix="A"):
		from qota.collections.doctype.payment_receipt.payment_receipt import cancel_payment_receipt_with_reason

		cashier = self._create_user("corrective", ["Collections User"])
		frappe.get_doc({"doctype": "Collection User", "user": cashier, "enabled": 1}).insert()
		point = self._setup_enabled_point(f"Corrective {suffix}")
		cycle = self._enable_and_open_point(point.name, 100)
		bank = frappe.get_doc({
			"doctype": "Treasury Account", "account_name": f"Corrections Bank {self.tag} {suffix}",
			"account_type": "Bank", "bank_name": "Synth Bank", "enabled": 1,
		}).insert()
		frappe.get_doc({
			"doctype": "Treasury Opening Balance", "target_type": "Treasury Account",
			"target_name": bank.name, "opening_amount": 300, "justification": "Custody fixture",
		}).insert().submit()
		contract, debt = self._seed_contract_and_debt_committed(f"CORR-ORIG-{suffix}", 150)
		frappe.set_user(cashier)
		open_cash_session(point.name, counted_opening_cash=100)
		source = self._corrective_receipt(contract, debt, 150).submit()
		frappe.set_user("Administrator")
		cancel_payment_receipt_with_reason(
			source.name, "Wrong contract", "Retain in Custody", "Treasury Account", bank.name,
		)
		frappe.db.commit()
		return source.name, bank.name, cycle, cashier

	def test_corrective_refund_index_is_server_managed(self):
		from frappe.permissions import setup_custom_perms
		from qota.collections.doctype.payment_receipt.payment_receipt import refund_custodial_receipt_balance

		role = frappe.get_doc({"doctype": "Role", "role_name": f"Refund Index {self.tag}"}).insert()
		permission_filter = {"parent": "Payment Receipt"}
		original_permissions = set(frappe.get_all("Custom DocPerm", permission_filter, pluck="name"))
		setup_custom_perms("Payment Receipt")
		frappe.get_doc({
			"doctype": "Custom DocPerm", "parent": "Payment Receipt", "role": role.name,
			"permlevel": 1, "read": 1, "write": 1,
		}).insert()
		added_permissions = set(frappe.get_all("Custom DocPerm", permission_filter, pluck="name")) - original_permissions

		def remove_permission_fixture():
			frappe.db.delete("Custom DocPerm", {"name": ["in", sorted(added_permissions)]})
			frappe.delete_doc("Role", role.name)
			frappe.db.commit()
			frappe.clear_cache(doctype="Payment Receipt")

		self.addCleanup(remove_permission_fixture)
		frappe.clear_cache(doctype="Payment Receipt")
		custom_user = self._create_user("refund-index", ["Collections Manager", role.name])
		for user in ("Administrator", custom_user):
			with self.subTest(user=user):
				frappe.set_user("Administrator")
				frappe.get_doc({"doctype": "Collection User", "user": user, "enabled": 1}).insert()
				point = self._setup_enabled_point(user)
				cycle = self._enable_and_open_point(point.name, 100)
				contract, debt = self._seed_contract_and_debt_committed(point.name, 150)
				first, second = uuid.uuid4(), uuid.uuid4()
				opening_entry = frappe.db.get_value(
					"Treasury Ledger Entry", {"collection_point": point.name}, "name",
				)
				self.assertTrue(opening_entry)
				external_index = json.dumps({first.hex: opening_entry})

				frappe.set_user(user)
				open_cash_session(point.name, counted_opening_cash=100)
				source = frappe.get_doc({
					"doctype": "Payment Receipt", "service_contract": contract, "payment_date": today(),
					"mode_of_payment": "Cash", "payment_items": [{"debt_ledger_entry": debt, "amount": 150}],
					"custodial_refund_entries": "[]",
				})
				if user == custom_user:
					self.assertIn(1, source.get_permlevel_access("write"))
				source.insert().reload()
				self.assertFalse(source.custodial_refund_entries)
				for incoming in (external_index, "null"):
					source.custodial_refund_entries = incoming
					source.save().reload()
					self.assertFalse(source.custodial_refund_entries)
				source.custodial_refund_entries = external_index
				source.submit().reload()
				self.assertEqual(source.status, "Paid")
				self.assertFalse(source.custodial_refund_entries)
				frappe.db.commit()

				source.custodial_refund_entries = external_index
				with self.assertRaises(frappe.ValidationError):
					source.save()
				frappe.db.rollback()
				source.reload()
				self.assertFalse(source.custodial_refund_entries)

				source.cancellation_reason = "Wrong contract"
				source.cancellation_fund_treatment = "Retain in Custody"
				source.custodial_container_type = "Collection Point"
				source.custodial_container_name = point.name
				source.custodial_refund_entries = external_index
				source.cancel().reload()
				self.assertEqual(source.status, "Cancelled")
				self.assertEqual(source.custodial_refund_entries, "{}")
				frappe.db.commit()

				def assert_custody(remaining, entries):
					source.reload()
					self.assertEqual(source.custodial_remaining_amount, remaining)
					self.assertEqual(source.custodial_pending_amount, 0)
					balances = get_container_balances("Collection Point", point.name, cycle)
					self.assertEqual(balances["custodial_reserved"], remaining)
					self.assertEqual(balances["physical_balance"], 100 + remaining)
					self.assertEqual(balances["available_balance"], 100)
					self.assertEqual(
						frappe.db.count("Treasury Ledger Entry", {
							"reference_doctype": source.doctype, "reference_name": source.name,
							"movement_type": "Custodial Refund",
						}), len(entries),
					)
					self.assertEqual(json.loads(source.custodial_refund_entries or "{}"), entries)

				def refund(operation):
					result = refund_custodial_receipt_balance(source.name, 30, "Return custody", str(operation))
					frappe.db.commit()
					entry = frappe.get_doc("Treasury Ledger Entry", result["treasury_ledger_entry"])
					self.assertEqual(entry.idempotency_key, f"PREC-CUST-REF:{operation.hex}")
					self.assertEqual((entry.reference_doctype, entry.reference_name), (source.doctype, source.name))
					self.assertEqual((entry.container_type, entry.container_name), ("Collection Point", point.name))
					self.assertEqual((entry.amount, entry.physical_delta, entry.custodial_reserve_delta), (30, -30, -30))
					return result

				assert_custody(150, {})
				result = refund(first)
				entries = {first.hex: result["treasury_ledger_entry"]}
				assert_custody(120, entries)

				source.custodial_refund_entries = external_index
				with self.assertRaises(frappe.ValidationError):
					source.save()
				frappe.db.rollback()
				assert_custody(120, entries)

				self.assertEqual(refund(first), result)
				assert_custody(120, entries)
				entries[second.hex] = refund(second)["treasury_ledger_entry"]
				assert_custody(90, entries)

	def test_corrective_refund_identity_commits_lost_response_and_rollback(self):
		from qota.collections.doctype.payment_receipt.payment_receipt import (
			PaymentReceipt, refund_custodial_receipt_balance,
		)

		source, bank, cycle, _ = self._corrective_custody()
		first, second, failure = (str(uuid.uuid4()) for _ in range(3))

		def refund(op_id, amount=30):
			return refund_custodial_receipt_balance(source, amount, "Return residual custody", op_id)

		def assert_state(remaining, movements):
			frappe.db.rollback()
			self.assertEqual(frappe.db.get_value("Payment Receipt", source, "custodial_remaining_amount"), remaining)
			balance = get_container_balances("Treasury Account", bank, cycle)
			self.assertEqual(balance["custodial_reserved"], remaining)
			self.assertEqual(balance["physical_balance"], 150 + remaining)
			self.assertEqual(frappe.db.count("Treasury Ledger Entry", {
				"movement_type": "Custodial Refund", "reference_name": source,
			}), movements)

		# The independent caller discards the response after the first transaction commits.
		results = self._run_after_snapshot(
			lambda: self.assertEqual(frappe.db.get_value("Payment Receipt", source, "custodial_remaining_amount"), 150),
			lambda: refund(first),
			lambda: refund(first), "Administrator",
		)
		self.assertEqual([result[0] for result in results], ["ok", "ok"], results)
		self.assertEqual(refund(first), results[1][1])
		assert_state(120, 1)
		with self.assertRaisesRegex(frappe.ValidationError, "different parameters"):
			refund(first, 31)
		frappe.db.rollback()

		start = threading.Barrier(2, timeout=10)

		def simultaneous():
			self.assertEqual(frappe.db.get_value("Payment Receipt", source, "custodial_remaining_amount"), 120)
			start.wait()
			return refund(second)

		results = _run_two_threads_isolated(self.site, simultaneous, simultaneous)
		self.assertEqual([result[0] for result in results], ["ok", "ok"], results)
		self.assertEqual(results[0][1], results[1][1])
		self.assertEqual(refund(first)["custodial_remaining_amount"], 120)
		assert_state(90, 2)
		entries_before_failure = frappe.db.get_value("Payment Receipt", source, "custodial_refund_entries")

		original_db_set = PaymentReceipt.db_set

		def fail_before_source_update(doc, field, *args, **kwargs):
			if isinstance(field, dict) and "custodial_refund_entries" in field:
				raise RuntimeError("Simulated interruption after ledger append")
			return original_db_set(doc, field, *args, **kwargs)

		with patch.object(PaymentReceipt, "db_set", fail_before_source_update):
			with self.assertRaisesRegex(RuntimeError, "after ledger append"):
				refund(failure)
		assert_state(90, 2)
		self.assertEqual(frappe.db.get_value("Payment Receipt", source, "custodial_refund_entries"), entries_before_failure)
		self.assertEqual(refund(failure)["custodial_remaining_amount"], 60)
		frappe.db.commit()
		assert_state(60, 3)

	def test_corrective_refunds_on_independent_accounts(self):
		from qota.collections.doctype.payment_receipt import payment_receipt

		sources = [self._corrective_custody(label)[0] for label in ("A", "B")]
		keys = [str(uuid.uuid4()) for _ in sources]
		ready = threading.Barrier(2, timeout=10)
		append = payment_receipt.record_treasury_movement

		def together(**values):
			ready.wait()
			return append(**values)

		def refund(idx):
			return payment_receipt.refund_custodial_receipt_balance(
				sources[idx], 30, "Refund from independent account", keys[idx],
			)

		with patch.object(payment_receipt, "record_treasury_movement", together):
			results = _run_two_threads_isolated(self.site, lambda: refund(0), lambda: refund(1))
		self.assertEqual([result[0] for result in results], ["ok", "ok"], results)
		self.assertEqual([result[1]["custodial_remaining_amount"] for result in results], [120, 120])
		with self.assertRaisesRegex(frappe.ValidationError, "different parameters|collision"):
			payment_receipt.refund_custodial_receipt_balance(
				sources[1], 30, "Refund from independent account", keys[0],
			)


	def test_corrective_pending_custody_uses_current_source_commitment(self):
		from qota.collections.doctype.payment_receipt.payment_receipt import refund_custodial_receipt_balance
		from qota.collections.doctype.payment_verification.payment_verification import reject_payment_verification

		source, bank, cycle, cashier = self._corrective_custody()
		a = self._seed_contract_and_debt_committed("CORR-CLAIM-A", 150)
		b = self._seed_contract_and_debt_committed("CORR-CLAIM-B", 150)

		def draft(record, suffix):
			return self._corrective_receipt(*record, 150, methods=[
				{"payment_method": "Custodial Reapplication", "amount": 100, "custodial_source_receipt": source},
				{"payment_method": "Bank Transfer", "amount": 50, "reference_no": f"PENDING-{suffix}-{self.tag}"},
			]).name

		frappe.set_user(cashier)
		first = draft(a, "A")
		second = draft(b, "B")
		frappe.db.commit()
		frappe.set_user("Administrator")

		def old_snapshot():
			self.assertEqual(frappe.db.get_value("Payment Receipt", source, "custodial_pending_amount"), 0)

		def submit_first():
			frappe.set_user(cashier)
			frappe.get_doc("Payment Receipt", first).submit()

		results = self._run_after_snapshot(
			old_snapshot, submit_first, lambda: frappe.get_doc("Payment Receipt", second).submit(), cashier,
		)
		self.assertEqual(results[0][0], "ok", results)
		self.assertEqual(results[1][0], "err", results)
		self.assertIn("exceeds available custodial balance", results[1][1][1])
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Payment Receipt", source, "custodial_pending_amount"), 100)
		with self.assertRaisesRegex(frappe.ValidationError, "between"):
			refund_custodial_receipt_balance(source, 51, "Reserved for verification", str(uuid.uuid4()))
		frappe.db.rollback()
		verification = frappe.db.get_value("Payment Receipt", first, "payment_verification")
		reject_payment_verification(verification, "Failed transfer")
		frappe.db.commit()
		self.assertEqual(frappe.db.get_value("Payment Receipt", source, "custodial_pending_amount"), 0)
		self.assertEqual(get_container_balances("Treasury Account", bank, cycle)["custodial_reserved"], 150)
		frappe.set_user(cashier)
		self.assertEqual(frappe.get_doc("Payment Receipt", second).submit().status, "Pending Verification")
		frappe.db.commit()

	def test_corrective_treasury_transitions_order_complete_receipts(self):
		from qota.treasury.doctype.treasury_settings import treasury_settings

		cashier = self._create_user("transition", ["Collections User"])
		frappe.get_doc({"doctype": "Collection User", "user": cashier, "enabled": 1}).insert()
		point = self._setup_enabled_point("Transition")
		records = [self._seed_contract_and_debt_committed(f"CORR-TR-{n}", 20) for n in range(5)]
		frappe.set_user(cashier)
		drafts = [self._corrective_receipt(*record, 20).name for record in records]
		frappe.db.commit()
		frappe.set_user("Administrator")

		def set_active(value):
			settings = frappe.get_single("Treasury Settings")
			settings.enable_treasury = value
			settings.save()

		def submit(name):
			return frappe.get_doc("Payment Receipt", name).submit().cash_session

		def disabled_snapshot():
			self.assertFalse(treasury_settings.is_treasury_enabled())

		results = self._run_after_snapshot(disabled_snapshot, lambda: set_active(1), lambda: submit(drafts[0]), cashier)
		self.assertEqual(results[0][0], "ok", results)
		self.assertIn("No Open Cash Session", results[1][1][1])
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Payment Receipt", drafts[0], "docstatus"), 0)

		def enabled_snapshot():
			self.assertTrue(treasury_settings.is_treasury_enabled())

		results = self._run_after_snapshot(enabled_snapshot, lambda: set_active(0), lambda: submit(drafts[1]), cashier)
		self.assertEqual(results, (("ok", None), ("ok", None)))

		receipt_submitted = threading.Event()
		activation_started = threading.Event()

		def receipt_first():
			session = submit(drafts[2])
			receipt_submitted.set()
			if not activation_started.wait(10):
				raise TimeoutError("Activation did not overlap the receipt")
			return session

		def activation_second():
			if not receipt_submitted.wait(10):
				raise TimeoutError("The receipt did not take the shared transition lock")
			set_active(1)

		lock_transition = treasury_settings.lock_enablement_transition

		def observe_activation(*args, **kwargs):
			if not kwargs.get("shared"):
				activation_started.set()
			return lock_transition(*args, **kwargs)

		with patch.object(treasury_settings, "lock_enablement_transition", observe_activation):
			results = _run_two_threads_isolated(self.site, receipt_first, activation_second, cashier)
		self.assertEqual(results, (("ok", None), ("ok", None)))
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Payment Receipt", drafts[2], "status"), "Paid")
		self.assertEqual(frappe.db.count("Treasury Ledger Entry", {"reference_name": ["in", drafts[:3]]}), 0)

		def open_session():
			self._enable_and_open_point(point.name, 100)
			frappe.set_user(cashier)
			open_cash_session(point.name, counted_opening_cash=100)

		set_active(0)
		frappe.db.commit()
		results = self._run_after_snapshot(disabled_snapshot, open_session, lambda: submit(drafts[3]), cashier)
		self.assertEqual([result[0] for result in results], ["ok", "ok"], results)
		self.assertTrue(results[1][1])
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Payment Receipt", drafts[3], "status"), "Paid")
		self.assertEqual(frappe.db.count("Treasury Ledger Entry", {"reference_name": drafts[3]}), 1)

		results = _run_two_threads_isolated(self.site, lambda: set_active(0), lambda: submit(drafts[4]),
			user_b=cashier)
		self.assertEqual(results[0][0], "err", results)
		self.assertIn("is Open", results[0][1][1])
		self.assertEqual(results[1][0], "ok", results)
		self.assertTrue(results[1][1])

	def test_corrective_receipt_and_same_point_opening_follow_lock_order(self):
		cashier = self._create_user("active-cashier", ["Collections User"])
		contender = self._create_user("contender", ["Collections User"])
		for actor in (cashier, contender):
			frappe.get_doc({"doctype": "Collection User", "user": actor, "enabled": 1}).insert()
		point = self._setup_enabled_point("Opening-race")
		self._enable_and_open_point(point.name, 100)
		contract, debt = self._seed_contract_and_debt_committed("CORR-OPEN-RACE", 20)
		frappe.set_user(cashier)
		receipt = self._corrective_receipt(contract, debt, 20).name
		frappe.db.commit()
		frappe.set_user("Administrator")

		snapshot = threading.Event()
		opened = threading.Event()
		point_locked = threading.Event()
		receipt_needs_point = threading.Event()
		assert_no_session = cash_session._assert_no_other_open_session
		lock_point = cash_session.lock_and_validate_point_access

		def at_opening_check(**args):
			if frappe.session.user == contender and args["for_update"]:
				point_locked.set()
				if not receipt_needs_point.wait(10):
					raise TimeoutError("Receipt did not reach the point lock")
			return assert_no_session(**args)

		def at_point_lock(*args, **kwargs):
			if frappe.session.user == cashier and point_locked.is_set():
				receipt_needs_point.set()
			return lock_point(*args, **kwargs)

		def competing_open():
			self.assertFalse(frappe.db.exists("Cash Session", {"collection_point": point.name}))
			snapshot.set()
			if not opened.wait(10):
				raise TimeoutError("Original session did not open")
			return open_cash_session(point.name, counted_opening_cash=100)

		def submit_at_open_point():
			if not snapshot.wait(10):
				raise TimeoutError("Competing operator did not establish the snapshot")
			session = open_cash_session(point.name, counted_opening_cash=100)
			frappe.db.commit()
			opened.set()
			if not point_locked.wait(10):
				raise TimeoutError("Competing operator did not lock the point")
			doc = frappe.get_doc("Payment Receipt", receipt).submit()
			return (doc.status, bool(doc.cash_session == session["name"]))

		with (
			patch.object(cash_session, "_assert_no_other_open_session", at_opening_check),
			patch.object(cash_session, "lock_and_validate_point_access", at_point_lock),
		):
			results = _run_two_threads_isolated(self.site, competing_open, submit_at_open_point, contender, cashier)
		self.assertEqual(results[0][0], "err", results)
		self.assertIn("already has an Open Cash Session", results[0][1][1])
		self.assertEqual(results[1], ("ok", ("Paid", True)), results)


	def test_corrective_daily_collection_permissions_at_desk_endpoint(self):
		import secrets

		import frappe.app
		from frappe.utils.password import update_password
		from werkzeug.test import Client

		from qota.collections.report.daily_collection.daily_collection import execute

		role = "Collections Manager"
		actors = [self._create_user(label, [role]) for label in ("report-a", "report-b", "report-all")]
		password = secrets.token_urlsafe(24)
		amounts = (50, 80)
		receipts = []
		for idx, amount in enumerate(amounts):
			contract, debt = self._seed_contract_and_debt_committed(f"CORR-REPORT-{idx}", amount)
			receipts.append(self._corrective_receipt(contract, debt, amount).submit().name)
			frappe.get_doc({
				"doctype": "User Permission", "user": actors[idx], "allow": "Service Contract",
				"for_value": contract, "apply_to_all_doctypes": 1,
			}).insert()
			frappe.db.commit()
		for user in actors:
			update_password(user, password)
		frappe.db.commit()

		def via_desk(user):
			client = Client(frappe.app.application)
			base = f"https://{self.site}"
			response = client.post("/api/method/login", base_url=base, json={"usr": user, "pwd": password})
			self.assertEqual(response.status_code, 200)
			response = client.get(
				"/api/method/frappe.desk.query_report.run", base_url=base,
				query_string={"report_name": "Daily Collection", "ignore_prepared_report": 1},
			)
			self.assertEqual(response.status_code, 200)
			return response.json["message"]

		original_init = frappe.init

		def init_request(site, *args, **kwargs):
			self.assertEqual(site, self.site)
			original_init(site, *args, **kwargs)
			# Exercise the HTTP endpoint on only this disposable request context.
			frappe.local.conf.maintenance_mode = 0

		with (
			patch.object(frappe.app, "_site", self.site),
			patch.object(frappe, "init", init_request),
			ThreadPoolExecutor(max_workers=1) as pool,
		):
			for idx, actor in enumerate(actors):
				expected = set(receipts if idx == 2 else [receipts[idx]])
				total = sum(amounts) if idx == 2 else amounts[idx]
				frappe.set_user(actor)
				self.assertEqual({row["name"] for row in execute()[1]}, expected)
				result = pool.submit(via_desk, actor).result()
				self.assertEqual({row["name"] for row in result["result"]}, expected)
				self.assertEqual(result["chart"]["data"]["datasets"][0]["values"], [total])
				summary = {row["label"]: row["value"] for row in result["report_summary"]}
				self.assertEqual(summary["Net Cash Received"], total)
				self.assertEqual(summary["Total Economic Settled"], total)
		frappe.set_user("Administrator")


if __name__ == "__main__":
	unittest.main()

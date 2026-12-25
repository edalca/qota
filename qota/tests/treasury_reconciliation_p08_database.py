# Copyright (c) 2026, Edwin Carrillo and Contributors
# For license information, please see license.txt

"""Targeted treasury reconciliation tests for the isolated, explicitly connected site."""

from __future__ import annotations

import os
import unittest
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.utils import add_days, getdate

from qota.common.dates import local_today
from qota.tests.treasury_concurrency_database import _run_two_threads_isolated
from qota.treasury.doctype.cash_session.cash_session import close_session, open_cash_session
from qota.treasury.doctype.treasury_account_reconciliation.treasury_account_reconciliation import (
	cancel_account_reconciliation_with_reason,
)
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import get_container_balances
from qota.treasury.doctype.treasury_reconciliation_operation.treasury_reconciliation_operation import (
	cancel_reconciliation_operation_with_reason,
)

_OPERATION = "Treasury Reconciliation Operation"
_ITEM = "Treasury Reconciliation Item"
_RECONCILIATION = "Treasury Account Reconciliation"
_LEDGER = "Treasury Ledger Entry"
_POINT = "Collection Point"
_ACCOUNT = "Treasury Account"


class TreasuryReconciliationP08DatabaseTests(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		site = os.environ.get("QOTA_TEST_SITE")
		if not site or site == "qota.localhost" or not site.endswith(".localhost"):
			raise RuntimeError("Configure a disposable QOTA_TEST_SITE before running these tests.")
		if not getattr(frappe.local, "site", None):
			frappe.init(site=site, sites_path="/home/frappe/frappe-bench/sites")
			frappe.connect()
			cls.addClassCleanup(frappe.destroy)
		if frappe.local.site != site:
			raise RuntimeError("The connected site is not the designated disposable site.")

	def setUp(self):
		if getattr(frappe.local, "site", None) in (None, "qota.localhost"):
			raise RuntimeError("Treasury reconciliation tests require an explicitly connected disposable site.")
		frappe.set_user("Administrator")
		frappe.db.rollback()
		self.tag = uuid4().hex[:10]
		self.addCleanup(self._cleanup)
		self.today = getdate(local_today())

	def _cleanup(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.clear_document_cache("Treasury Settings", "Treasury Settings")

	def _user(self, *roles):
		email = f"p08-reconciliation-{uuid4().hex[:12]}@example.invalid"
		frappe.get_doc({
			"doctype": "User",
			"email": email,
			"first_name": "Treasury Reconciliation",
			"user_type": "System User",
			"send_welcome_email": 0,
			"roles": [{"role": role} for role in roles],
		}).insert()
		return email

	def _point(self):
		self.operator = self._user("Collections User")
		frappe.get_doc({"doctype": "Collection User", "user": self.operator, "enabled": 1}).insert()
		return frappe.get_doc({
			"doctype": _POINT,
			"point_name": f"Treasury reconciliation {self.tag}",
			"access_mode": "Open Access",
			"enabled": 1,
		}).insert().name

	def _account(self, label="cash"):
		return frappe.get_doc({
			"doctype": _ACCOUNT,
			"account_name": f"Reconciliation {label} {self.tag}",
			"account_type": "Main Cash",
			"enabled": 1,
		}).insert().name

	def _bank_account(self, label="bank"):
		return frappe.get_doc({
			"doctype": "Bank Account",
			"account_name": f"Bank {label} {self.tag}",
			"bank_name": "Test Bank",
			"account_number": f"BA-{label}-{self.tag[:6]}",
			"enabled": 1,
		}).insert().name

	def _enable(self):
		settings = frappe.get_single("Treasury Settings")
		settings.enable_treasury = 1
		settings.cash_count_mode = "Total Amount"
		settings.status_change_reason = "Treasury reconciliation test"
		settings.save()
		self.cycle = settings.current_enablement_cycle

	def _opening(self, kind, name, amount, date=None):
		payload = {
			"doctype": "Treasury Opening Balance",
			"target_type": kind,
			"target_name": name,
			"posting_date": date or self.today,
			"opening_amount": amount,
			"justification": "Reconciliation test opening",
		}
		if kind == "Bank Account":
			payload["cutoff_date"] = date or self.today
			payload["cutoff_reference"] = f"CUT-{self.tag[:6]}"
		frappe.get_doc(payload).insert().submit()

	def _cash_difference(self, point, opening, closing):
		frappe.set_user(self.operator)
		try:
			opened = open_cash_session(point, counted_opening_cash=opening, opening_difference_reason="Test cash count")
			closed = close_session(opened["name"], closing, closing_difference_reason="Test cash count")
		finally:
			frappe.set_user("Administrator")
		return (
			frappe.db.get_value("Cash Session", opened["name"], "opening_reconciliation_item"),
			closed.get("closing_reconciliation_item"),
		)

	def _operation(self, operation_type, point, allocations, **fields):
		return frappe.get_doc({
			"doctype": _OPERATION,
			"operation_type": operation_type,
			"container_type": _POINT,
			"container_name": point,
			"posting_date": self.today,
			"reason": "Treasury reconciliation verified evidence",
			"allocations": [{"reconciliation_item": name, "amount": amount} for name, amount in allocations],
			**fields,
		})

	def _account_comparison(self, bank, observed, **fields):
		return frappe.get_doc({
			"doctype": _RECONCILIATION,
			"target_type": _ACCOUNT,
			"target_name": bank,
			"posting_date": self.today,
			"observed_balance": observed,
			"reference_no": f"Test statement {self.tag}",
			**fields,
		})

	def _assert_item(self, name, original, pending, status):
		item = frappe.get_doc(_ITEM, name)
		self.assertEqual((item.original_amount, item.pending_amount, item.status), (original, pending, status))
		self.assertEqual(item.resolved_amount, original - pending)

	def _assert_balances(self, kind, name, physical, surplus, available):
		balance = get_container_balances(kind, name, self.cycle, for_update=True)
		self.assertEqual(
			(balance["physical_balance"], balance["surplus_reserved"], balance["available_balance"]),
			(physical, surplus, available),
		)

	def _posted(self, operation):
		return frappe.get_all(
			_LEDGER,
			filters={"reference_doctype": _OPERATION, "reference_name": operation},
			fields=["movement_type", "physical_delta", "surplus_reserve_delta", "reverses_entry", "name"],
			order_by="creation asc",
		)

	def test_01_partial_recovery_writeoff_and_surplus_recognition(self):
		point, bank = self._point(), self._account()
		self._enable()
		self._opening(_POINT, point, 200)
		self._opening(_ACCOUNT, bank, 50)
		shortage, surplus = self._cash_difference(point, 0, 90)

		recovery = self._operation(
			"Recovery", point, [(shortage, 120)],
			recovery_destination_type=_ACCOUNT, recovery_destination_name=bank,
		).insert().submit()
		self._assert_item(shortage, 200, 80, "Partially Resolved")
		self._assert_balances(_POINT, point, 90, 90, 0)
		self._assert_balances(_ACCOUNT, bank, 170, 0, 170)
		recovery_entry, = self._posted(recovery.name)
		self.assertEqual((recovery_entry.physical_delta, recovery_entry.surplus_reserve_delta), (120, 0))

		writeoff = self._operation("Write-off", point, [(shortage, 80)]).insert().submit()
		self._assert_item(shortage, 200, 0, "Resolved")
		self.assertEqual(self._posted(writeoff.name), [])

		recognition = self._operation("Surplus Recognition", point, [(surplus, 90)]).insert().submit()
		self._assert_item(surplus, 90, 0, "Resolved")
		self._assert_balances(_POINT, point, 90, 0, 90)
		recognition_entry, = self._posted(recognition.name)
		self.assertEqual((recognition_entry.physical_delta, recognition_entry.surplus_reserve_delta), (0, -90))

		comparison = self._account_comparison(
			bank, 180, registered_balance=999,
			items=[{"description": "Bank credit received", "reference_doctype": _OPERATION, "reference_name": recovery.name}],
		).insert().submit()
		comparison.reload()
		self.assertEqual((comparison.registered_balance, comparison.difference, comparison.result), (170, 10, "Discrepancy Identified"))
		self._assert_balances(_ACCOUNT, bank, 170, 0, 170)
		cancel_account_reconciliation_with_reason(comparison.name, "Statement evidence superseded")
		self._assert_balances(_ACCOUNT, bank, 170, 0, 170)

		cancel_reconciliation_operation_with_reason(recovery.name, "Recovery evidence withdrawn")
		self._assert_item(shortage, 200, 120, "Partially Resolved")
		self._assert_balances(_ACCOUNT, bank, 50, 0, 50)
		self.assertEqual(self._posted(recovery.name)[1].reverses_entry, recovery_entry.name)

	def test_02_compensation_with_impaired_reserve_and_reversal(self):
		point = self._point()
		self._enable()
		self._opening(_POINT, point, 0)
		surplus, shortage = self._cash_difference(point, 30, 10)
		self._assert_balances(_POINT, point, 10, 30, 0)

		with self.assertRaises(frappe.ValidationError):
			self._operation("Compensation", point, [(shortage, 20), (surplus, 10)]).insert()
		with self.assertRaises(frappe.ValidationError):
			self._operation("Compensation", point, [(shortage, 20), (surplus, 20), (surplus, 2)]).insert()

		compensation = self._operation("Compensation", point, [(shortage, 20), (surplus, 20)]).insert().submit()
		self._assert_item(shortage, 20, 0, "Resolved")
		self._assert_item(surplus, 30, 10, "Partially Resolved")
		self._assert_balances(_POINT, point, 10, 10, 0)
		entry, = self._posted(compensation.name)
		self.assertEqual((entry.physical_delta, entry.surplus_reserve_delta), (0, -20))
		with self.assertRaises(frappe.ValidationError):
			cancel_reconciliation_operation_with_reason(compensation.name, "Balance insufficient for release reversal")

		recognition = self._operation("Surplus Recognition", point, [(surplus, 10)]).insert().submit()
		self._assert_balances(_POINT, point, 10, 0, 10)
		cancel_reconciliation_operation_with_reason(recognition.name, "Restore disputed reserve")
		self._assert_balances(_POINT, point, 10, 10, 0)
		self._assert_item(surplus, 30, 10, "Partially Resolved")

	def test_03_account_statement_cutoff_and_permission_scope(self):
		point, bank, private_bank = self._point(), self._account(), self._account("restricted")
		self._enable()
		cutoff = getdate(add_days(self.today, -1))
		self._opening(_ACCOUNT, bank, 100, cutoff)
		self._opening(_ACCOUNT, private_bank, 25)
		self._opening(_POINT, point, 10)
		shortage, _ = self._cash_difference(point, 0, 0)
		recovery = self._operation(
			"Recovery", point, [(shortage, 1)],
			recovery_destination_type=_ACCOUNT, recovery_destination_name=bank,
		).insert().submit()
		hidden_operation = self._operation(
			"Recovery", point, [(shortage, 2)],
			recovery_destination_type=_ACCOUNT, recovery_destination_name=private_bank,
		).insert()
		matched = self._account_comparison(bank, 100, posting_date=cutoff).insert().submit()
		hidden = self._account_comparison(private_bank, 25).insert()
		self.assertEqual((matched.registered_balance, matched.difference, matched.result), (100, 0, "Matched"))
		self._assert_balances(_ACCOUNT, bank, 101, 0, 101)

		restricted = self._user("Treasury User")
		frappe.get_doc({
			"doctype": "User Permission",
			"user": restricted,
			"allow": _ACCOUNT,
			"for_value": bank,
			"apply_to_all_doctypes": 0,
			"applicable_for": _ACCOUNT,
		}).insert()
		frappe.clear_cache(user=restricted)
		frappe.set_user(restricted)
		try:
			self.assertIn(matched.name, frappe.get_list(_RECONCILIATION, pluck="name"))
			self.assertTrue(frappe.has_permission(_RECONCILIATION, "read", doc=matched.name))
			self.assertNotIn(hidden.name, frappe.get_list(_RECONCILIATION, pluck="name"))
			self.assertIn(recovery.name, frappe.get_list(_OPERATION, pluck="name"))
			self.assertTrue(frappe.has_permission(_OPERATION, "read", doc=recovery.name))
			self.assertTrue(frappe.has_permission(_ITEM, "read", doc=shortage))
			self.assertNotIn(hidden_operation.name, frappe.get_list(_OPERATION, pluck="name"))
			self.assertFalse(frappe.has_permission(_RECONCILIATION, "read", doc=hidden.name))
			self.assertFalse(frappe.has_permission(_OPERATION, "read", doc=hidden_operation.name))
			with self.assertRaises(frappe.PermissionError):
				self._account_comparison(private_bank, 25, treasury_account=bank).insert()
			hidden.target_name = bank
			hidden.treasury_account = bank
			with self.assertRaises(frappe.PermissionError):
				hidden.save()
		finally:
			frappe.set_user("Administrator")

		other_point = frappe.get_doc({
			"doctype": _POINT, "point_name": f"Treasury reconciliation foreign {self.tag}",
			"access_mode": "Open Access", "enabled": 1,
		}).insert().name
		self._opening(_POINT, other_point, 10)
		other_shortage, _ = self._cash_difference(other_point, 0, 0)
		writeoff = self._operation("Write-off", point, [(shortage, 1)]).insert()
		foreign = self._operation("Write-off", other_point, [(other_shortage, 1)]).insert()
		manager = self._user("Treasury Manager")
		auditor = self._user("Auditor")
		frappe.get_doc({
			"doctype": "User Permission", "user": manager, "allow": _POINT,
			"for_value": point, "apply_to_all_doctypes": 0, "applicable_for": _POINT,
		}).insert()
		frappe.clear_cache(user=manager)
		self.assertTrue(frappe.has_permission(_OPERATION, "read", doc=writeoff.name, user=manager))
		self.assertTrue(frappe.has_permission(_OPERATION, "write", doc=writeoff.name, user=manager))
		self.assertTrue(frappe.has_permission(_OPERATION, "read", doc=writeoff.name, user=auditor))
		self.assertFalse(frappe.has_permission(_OPERATION, "write", doc=writeoff.name, user=auditor))
		self.assertFalse(frappe.has_permission(_OPERATION, "submit", doc=writeoff.name, user=auditor))
		self.assertFalse(frappe.has_permission(_OPERATION, "read", doc=foreign.name, user=manager))
		self.assertFalse(frappe.has_permission(_ITEM, "read", doc=other_shortage, user=manager))
		frappe.set_user(manager)
		try:
			names = frappe.get_list(_OPERATION, pluck="name")
			self.assertIn(writeoff.name, names)
			self.assertNotIn(foreign.name, names)
		finally:
			frappe.set_user("Administrator")

	def test_04_period_scope_reinstatement_and_atomicity(self):
		point, bank = self._point(), self._account()
		self._enable()
		self._opening(_POINT, point, 20)
		self._opening(_ACCOUNT, bank, 0)
		shortage, _ = self._cash_difference(point, 0, 0)
		with self.assertRaises(frappe.ValidationError):
			self._operation("Reinstatement", point, [(shortage, 5)], reference_no="Real receipt required").insert()

		recovery = self._operation(
			"Recovery", point, [(shortage, 12)],
			recovery_destination_type=_ACCOUNT, recovery_destination_name=bank,
		).insert()
		frappe.db.savepoint("p08_reconciliation_period")
		frappe.get_doc({
			"doctype": "Treasury Period Lock",
			"from_date": self.today,
			"to_date": self.today,
			"reason": "Temporary test lock",
		}).insert()
		with self.assertRaises(frappe.ValidationError):
			recovery.submit()
		self.assertEqual(self._posted(recovery.name), [])
		self._assert_item(shortage, 20, 20, "Open")

		tomorrow = getdate(add_days(self.today, 1))
		recovery.reload()
		recovery.posting_date = tomorrow
		with patch(
			"qota.treasury.doctype.treasury_reconciliation_operation.treasury_reconciliation_operation.local_today",
			return_value=tomorrow,
		):
			recovery.submit()
		self._assert_item(shortage, 20, 8, "Partially Resolved")
		self._assert_balances(_ACCOUNT, bank, 12, 0, 12)
		frappe.db.rollback(save_point="p08_reconciliation_period")

		frappe.db.savepoint("p08_reconciliation_atomicity")
		with (
			patch(
				"qota.treasury.doctype.treasury_reconciliation_operation.treasury_reconciliation_operation.apply_reconciliation_resolution",
				side_effect=RuntimeError("Injected failure after ledger creation"),
			),
			self.assertRaisesRegex(RuntimeError, "Injected failure"),
		):
			recovery.reload().submit()
		frappe.db.rollback(save_point="p08_reconciliation_atomicity")
		self.assertEqual(self._posted(recovery.name), [])
		self._assert_item(shortage, 20, 20, "Open")
		self._assert_balances(_ACCOUNT, bank, 0, 0, 0)
		recovery.reload().submit()
		self.assertEqual(len(self._posted(recovery.name)), 1)
		self._assert_balances(_ACCOUNT, bank, 12, 0, 12)

	def test_05_concurrent_resolution_of_one_item(self):
		"""This last test commits synthetic records so two DB connections can race."""
		point, bank = self._point(), self._account("race")
		self._enable()
		self._opening(_POINT, point, 20)
		self._opening(_ACCOUNT, bank, 0)
		shortage, _ = self._cash_difference(point, 0, 0)
		names = [
			self._operation(
				"Recovery", point, [(shortage, 15)],
				recovery_destination_type=_ACCOUNT, recovery_destination_name=bank,
			).insert().name
			for _ in range(2)
		]
		frappe.db.commit()

		def submit(name):
			return lambda: frappe.get_doc(_OPERATION, name).submit().name

		results = _run_two_threads_isolated(frappe.local.site, *(submit(name) for name in names))
		self.assertEqual(sum(status == "ok" for status, _ in results), 1, results)
		error_type, message = next(result for status, result in results if status == "err")
		self.assertTrue(issubclass(error_type, frappe.ValidationError), results)
		self.assertIn("exceeds the balance", message)
		frappe.db.rollback()
		self._assert_item(shortage, 20, 5, "Partially Resolved")
		self._assert_balances(_ACCOUNT, bank, Decimal("15"), 0, Decimal("15"))
		self.assertEqual(sum(len(self._posted(name)) for name in names), 1)

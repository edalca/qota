# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Run by name against the authorized disposable P08 database."""

from datetime import timedelta
from decimal import Decimal
import json
import os
import unittest
from unittest.mock import patch

import frappe

from qota.common.dates import local_today
from qota.tests.treasury_foundations_database import TreasuryFoundationsDatabaseTests
from qota.treasury.doctype.cash_session.cash_session import close_session, open_cash_session
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import (
	get_container_balances,
	get_container_registered_balance_at_date,
)
from qota.treasury.doctype.treasury_transfer.treasury_transfer import (
	accept_transfer,
	cancel_pending_transfer,
	get_transfer_actions,
	reject_transfer,
)


class TreasuryTransfersDatabaseTests(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		requested = os.environ.get("QOTA_TEST_SITE")
		if not requested or not requested.startswith("qota-p08-") or not requested.endswith(".localhost"):
			raise RuntimeError("Set QOTA_TEST_SITE to the disposable P08 site.")
		if not getattr(frappe.local, "site", None):
			sites_path = "/home/frappe/frappe-bench/sites"
			frappe.init(site=requested, sites_path=sites_path)
			os.chdir(sites_path)
			frappe.connect()
		if frappe.local.site != requested:
			raise RuntimeError("Refusing Treasury transfer tests on a different site.")

	def setUp(self):
		self.fixtures = TreasuryFoundationsDatabaseTests()
		self.fixtures.setUp()
		self.addCleanup(self.fixtures.doCleanups)

	def _accounts(self):
		origin = self.fixtures._create_treasury_account("transfer-origin")
		dest = self.fixtures._create_treasury_account("transfer-destination")
		other = self.fixtures._create_treasury_account("unrelated")
		self.cycle = self.fixtures._enable_treasury().current_enablement_cycle
		for account, balance in ((origin, 1000), (dest, 200), (other, 0)):
			self.fixtures._confirm_opening_balance("Treasury Account", account.name, balance)
		sender, receiver, stranger = [
			self.fixtures._create_user(label, ["Treasury User"])
			for label in ("sender", "receiver", "stranger")
		]
		for user, account in ((sender, origin), (receiver, dest), (stranger, other)):
			self.fixtures._restrict_user_to_record(user, "Treasury Account", account.name)
		return origin.name, dest.name, sender, receiver, stranger

	def _issue(self, origin, dest, *, origin_type="Treasury Account", dest_type="Treasury Account", amount=400):
		doc = frappe.get_doc({
			"doctype": "Treasury Transfer",
			"origin_type": origin_type,
			"origin_name": origin,
			"destination_type": dest_type,
			"destination_name": dest,
			"amount": amount,
		})
		doc.insert()
		doc.submit()
		return doc

	def _balances(self, name, *, kind="Treasury Account"):
		balances = get_container_balances(kind, name, self.cycle, for_update=True)
		return tuple(balances[key] for key in ("physical_balance", "available_balance", "transfer_reserved"))

	def _movements(self, transfer):
		return frappe.get_all(
			"Treasury Ledger Entry",
			filters={"reference_doctype": "Treasury Transfer", "reference_name": transfer},
			fields=["movement_type", "physical_delta", "transfer_reserve_delta", "cash_session", "actor_user"],
			order_by="name asc",
		)

	def test_reserve_accept_and_permissions_on_each_side(self):
		origin, dest, sender, receiver, stranger = self._accounts()
		frappe.set_user(sender)
		doc = self._issue(origin, dest)
		self.assertEqual(doc.status, "Pending Receipt")
		self.assertEqual(doc.emitted_by, sender)
		self.assertTrue(doc.reservation_entry)
		self.assertEqual(self._balances(origin), (1000, 600, 400))
		self.assertEqual(self._balances(dest), (200, 200, 0))
		self.assertIn(doc.name, frappe.get_list("Treasury Transfer", pluck="name"))
		self.assertEqual(get_transfer_actions(doc.name), {"Cancelled": True})
		with self.assertRaises(frappe.PermissionError):
			accept_transfer(doc.name, 400)

		frappe.set_user(stranger)
		self.assertNotIn(doc.name, frappe.get_list("Treasury Transfer", pluck="name"))
		self.assertFalse(frappe.has_permission("Treasury Transfer", "read", doc=doc.name))
		with self.assertRaises(frappe.PermissionError):
			accept_transfer(doc.name, 400)

		frappe.set_user(receiver)
		self.assertIn(doc.name, frappe.get_list("Treasury Transfer", pluck="name"))
		self.assertTrue(frappe.has_permission("Treasury Transfer", "read", doc=doc.name))
		self.assertEqual(get_transfer_actions(doc.name), {"Received": True, "Rejected": True})
		with self.assertRaises(frappe.ValidationError):
			accept_transfer(doc.name, 399)
		with self.assertRaises(frappe.PermissionError):
			cancel_pending_transfer(doc.name, "Custody retained", True)
		self.assertEqual(accept_transfer(doc.name, 400)["status"], "Received")
		self.assertEqual(accept_transfer(doc.name, 400)["status"], "Received")
		self.assertEqual(self._balances(origin), (600, 600, 0))
		self.assertEqual(self._balances(dest), (600, 600, 0))
		accepted = frappe.get_doc("Treasury Transfer", doc.name)
		self.assertEqual(accepted.decided_by, receiver)
		self.assertTrue(accepted.origin_entry and accepted.destination_entry)
		self.assertEqual(
			[(entry.movement_type, entry.physical_delta, entry.transfer_reserve_delta) for entry in self._movements(doc.name)],
			[("Transfer Reservation", 0, 400), ("Transfer Out", -400, -400), ("Transfer In", 400, 0)],
		)
		self.assertEqual(get_container_registered_balance_at_date(
			"Treasury Account", dest, self.cycle, local_today(), for_update=True
		), Decimal(600))
		self.assertIsNone(get_container_registered_balance_at_date(
			"Treasury Account", dest, self.cycle, local_today() - timedelta(days=1), for_update=True
		))

	def test_rejection_and_cancellation_only_release_reserve(self):
		origin, dest, sender, receiver, _ = self._accounts()
		frappe.set_user(sender)
		rejected = self._issue(origin, dest)
		cancelled = self._issue(origin, dest)
		self.assertEqual(self._balances(origin), (1000, 200, 800))
		with self.assertRaises(frappe.ValidationError):
			cancel_pending_transfer(cancelled.name, "Custody retained", False)
		self.assertEqual(cancel_pending_transfer(cancelled.name, "Custody retained", True)["status"], "Cancelled")
		self.assertEqual(cancel_pending_transfer(cancelled.name, "Custody retained", True)["status"], "Cancelled")
		frappe.set_user(receiver)
		with self.assertRaises(frappe.ValidationError):
			reject_transfer(rejected.name, " ")
		self.assertEqual(reject_transfer(rejected.name, "Funds were never received")["status"], "Rejected")
		self.assertEqual(reject_transfer(rejected.name, "Funds were never received")["status"], "Rejected")
		self.assertEqual(self._balances(origin), (1000, 1000, 0))
		self.assertEqual(self._balances(dest), (200, 200, 0))
		for doc in (rejected, cancelled):
			self.assertEqual(len(self._movements(doc.name)), 2)
			self.assertEqual(self._movements(doc.name)[-1].physical_delta, 0)
			self.assertEqual(self._movements(doc.name)[-1].transfer_reserve_delta, -400)
			self.assertFalse(frappe.db.exists("Treasury Reconciliation Item", {"reference_name": doc.name}))
		self.assertEqual(frappe.db.get_value("Treasury Transfer", cancelled.name, "docstatus"), 2)
		self.assertTrue(frappe.db.get_value("Treasury Transfer", cancelled.name, "custody_confirmed"))

	def test_acceptance_failure_rolls_back_both_effects(self):
		origin, dest, sender, receiver, _ = self._accounts()
		frappe.set_user(sender)
		doc = self._issue(origin, dest)
		frappe.set_user(receiver)
		module = "qota.treasury.doctype.treasury_transfer.treasury_transfer.record_transfer_movement"
		from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import record_transfer_movement

		def fail_on_credit(name, movement_type, at, **kwargs):
			if movement_type == "Transfer In":
				raise RuntimeError("Injected destination posting failure")
			return record_transfer_movement(name, movement_type, at, **kwargs)

		frappe.db.savepoint("transfer_acceptance")
		with patch(module, side_effect=fail_on_credit), self.assertRaisesRegex(RuntimeError, "Injected"):
			accept_transfer(doc.name, 400)
		frappe.db.rollback(save_point="transfer_acceptance")
		self.assertEqual(self._balances(origin), (1000, 600, 400))
		self.assertEqual(self._balances(dest), (200, 200, 0))
		self.assertEqual(frappe.db.get_value("Treasury Transfer", doc.name, "status"), "Pending Receipt")
		self.assertEqual(len(self._movements(doc.name)), 1)
		self.assertEqual(accept_transfer(doc.name, 400)["status"], "Received")

	def test_disabling_destination_allows_rejection_and_origin_stays_protected(self):
		origin, dest, sender, receiver, _ = self._accounts()
		frappe.set_user(sender)
		doc = self._issue(origin, dest)
		frappe.set_user("Administrator")
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc("Treasury Account", origin).db_set("enabled", 0)
		with self.assertRaises(frappe.ValidationError):
			self.fixtures._disable_treasury()
		frappe.get_doc("Treasury Account", dest).db_set("enabled", 0)
		frappe.set_user(receiver)
		with self.assertRaises(frappe.ValidationError):
			accept_transfer(doc.name, 400)
		self.assertEqual(reject_transfer(doc.name, "Destination disabled")["status"], "Rejected")
		self.assertEqual(self._balances(origin), (1000, 1000, 0))

	def test_linked_cash_sessions_block_ordinary_and_exceptional_closure(self):
		sender = self.fixtures._create_user("cash-sender", ["Collections User"])
		receiver = self.fixtures._create_user("cash-receiver", ["Collections User"])
		self.fixtures._create_collection_user(sender)
		self.fixtures._create_collection_user(receiver)
		origin = self.fixtures._create_collection_point("transfer-origin")
		dest = self.fixtures._create_collection_point("transfer-destination")
		self.cycle = self.fixtures._enable_treasury().current_enablement_cycle
		self.fixtures._confirm_opening_balance("Collection Point", origin.name, 1000)
		self.fixtures._confirm_opening_balance("Collection Point", dest.name, 200)
		frappe.set_user(sender)
		opened_origin = open_cash_session(origin.name, counted_opening_cash=1000)
		frappe.set_user(receiver)
		opened_dest = open_cash_session(dest.name, counted_opening_cash=200)
		frappe.set_user(sender)
		doc = self._issue(origin.name, dest.name, origin_type="Collection Point", dest_type="Collection Point")
		self.assertEqual(doc.origin_session, opened_origin["name"])
		self.assertEqual(doc.destination_session, opened_dest["name"])
		before = frappe.db.get_value("Cash Session", doc.origin_session, "opened_at")
		frappe.db.set_value("Cash Session", doc.origin_session, "opened_at", before - timedelta(days=1))
		with self.assertRaisesRegex(frappe.ValidationError, "Pending Receipt"):
			close_session(doc.origin_session, counted_closing_cash=1000)
		frappe.set_user(receiver)
		with self.assertRaisesRegex(frappe.ValidationError, "Pending Receipt"):
			close_session(doc.destination_session, counted_closing_cash=200)
		frappe.set_user("Administrator")
		exceptional = frappe.get_doc({
			"doctype": "Cash Session Exceptional Closure",
			"cash_session": doc.origin_session,
			"reason": "Custodian is unavailable",
			"counted_closing_cash": 1000,
		}).insert()
		frappe.db.savepoint("exceptional_close")
		with self.assertRaisesRegex(frappe.ValidationError, "Pending Receipt"):
			exceptional.submit()
		frappe.db.rollback(save_point="exceptional_close")
		frappe.set_user(receiver)
		self.assertEqual(accept_transfer(doc.name, 400)["status"], "Received")
		frappe.set_user(sender)
		close_session(doc.origin_session, counted_closing_cash=600)
		snapshot = json.loads(frappe.db.get_value("Cash Session", doc.origin_session, "closing_snapshot_json"))
		self.assertEqual(Decimal(snapshot["cash_movements_summary"]["transfer_outflows"]), Decimal(400))

	def test_locked_effective_date_blocks_issue_and_resolution(self):
		origin, dest, sender, receiver, _ = self._accounts()
		frappe.set_user(sender)
		doc = self._issue(origin, dest)
		frappe.set_user("Administrator")
		frappe.get_doc({
			"doctype": "Treasury Period Lock", "from_date": local_today(),
			"to_date": local_today(), "reason": "Audited financial period",
		}).insert()
		frappe.set_user(receiver)
		with self.assertRaisesRegex(frappe.ValidationError, "Treasury Period Lock"):
			accept_transfer(doc.name, 400)
		frappe.set_user(sender)
		with self.assertRaisesRegex(frappe.ValidationError, "Treasury Period Lock"):
			self._issue(origin, dest)
		self.assertEqual(self._balances(origin), (1000, 600, 400))
		self.assertEqual(len(self._movements(doc.name)), 1)

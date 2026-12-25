"""Protect transaction-scoped authorizations and document history on MariaDB."""

from dataclasses import dataclass
import unittest

import frappe

from qota.billing.doctype.meter_reading.meter_reading import preview_meter_consumption
from qota.common.transactions import (
	authorized_execution_plan,
	get_active_capability,
	get_tx_generation,
	isolated_savepoint,
	pop_transaction_authorization,
	register_transaction_authorization,
)


@dataclass
class Authorization:
	valid: bool = True
	consumed: bool = False


class TransactionBoundariesDatabaseTests(unittest.TestCase):
	def setUp(self):
		if not frappe.local.site or frappe.local.site == "qota.localhost":
			raise RuntimeError("A disposable site is required for transaction boundary tests.")
		frappe.set_user("Administrator")
		frappe.db.rollback()
		self.addCleanup(frappe.db.rollback)

	def test_first_authorization_is_invalidated_by_savepoint_and_commit(self):
		created = Authorization()
		callbacks = []
		with self.assertRaisesRegex(ValueError, "discard unit"):
			with isolated_savepoint("first_authorization"):
				register_transaction_authorization("created", created)
				frappe.db.after_commit.add(lambda: callbacks.append("discarded"))
				raise ValueError("discard unit")
		self.assertFalse(created.valid)
		self.assertIsNone(pop_transaction_authorization("created"))
		generation = get_tx_generation()
		next_authorization = Authorization()
		register_transaction_authorization("next", next_authorization)
		frappe.db.commit()
		self.assertGreater(get_tx_generation(), generation)
		self.assertFalse(next_authorization.valid)
		self.assertEqual(callbacks, [])

	def test_nested_rollback_preserves_unaffected_authorization(self):
		outer = Authorization()
		inner = Authorization()
		register_transaction_authorization("outer", outer)
		with isolated_savepoint("outer_unit"):
			with self.assertRaises(ValueError):
				with isolated_savepoint("inner_unit"):
					register_transaction_authorization("inner", inner)
					raise ValueError("discard inner unit")
			self.assertIs(pop_transaction_authorization("outer"), outer)
			self.assertTrue(outer.valid)
			self.assertFalse(inner.valid)
		retry = Authorization()
		register_transaction_authorization("inner", retry)
		frappe.db.rollback()
		self.assertFalse(retry.valid)

	def test_document_capability_ends_when_connection_is_replaced(self):
		doc = frappe.new_doc("Payment Receipt")
		with self.assertRaisesRegex(frappe.PermissionError, "did not complete"):
			with authorized_execution_plan(doc, operation="cancel_payment_receipt", action="cancel"):
				self.assertIsNotNone(get_active_capability(doc))
				frappe.db.close()
				frappe.connect()
				self.assertIsNone(get_active_capability(doc))

	def test_zero_and_rollover_use_the_same_reading_limits(self):
		self.assertEqual(preview_meter_consumption(0, 0, 100, "Termination Final")["consumption"], 0)
		self.assertEqual(preview_meter_consumption(0, 99, 100, "Periodic", 1, "Meter rolled over")["consumption"], 1)
		self.assertIsNone(preview_meter_consumption(0, 100, 100, "Periodic", 1, "Meter rolled over")["consumption"])

	def test_billing_cycle_keeps_cancelled_history_and_can_delete_draft(self):
		year = "2025"
		if not frappe.db.exists("Billing Year", year):
			frappe.get_doc({
				"doctype": "Billing Year", "year_name": year, "start_date": "2025-01-01",
				"end_date": "2025-12-31",
			}).insert()
		values = {
			"doctype": "Billing Cycle", "fiscal_year": year, "fiscal_month": "January",
			"start_date": "2025-01-01", "end_date": "2025-01-31", "billing_basis": "All",
			"posting_date": "2025-02-15",
		}
		draft = frappe.get_doc(values).insert()
		frappe.delete_doc("Billing Cycle", draft.name)
		self.assertFalse(frappe.db.exists("Billing Cycle", draft.name))

		finalized = frappe.get_doc(values).insert().submit()
		finalized.cancel()
		with self.assertRaises(frappe.PermissionError):
			frappe.delete_doc("Billing Cycle", finalized.name, force=True)
		self.assertEqual(frappe.db.get_value("Billing Cycle", finalized.name, "docstatus"), 2)

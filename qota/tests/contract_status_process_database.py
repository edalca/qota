"""Real business lifecycle probes on isolated synthetic records using Service Status Cycle."""

from contextlib import ExitStack
from datetime import datetime, timedelta
import os
import sys
import unittest
import uuid
from unittest.mock import patch

import frappe

from qota.service_management.service_policy_weekdays import WEEKDAY_NAMES
from qota.service_management.doctype.service_charge_type.service_charge_type import get_native_charge_type
from qota.service_management.doctype.contract_service.contract_service import activate_service
from qota.service_management.doctype.service_status_cycle.service_status_cycle import (
	cancel_scheduled_suspension,
	execute_reconnection,
	execute_suspension,
	issue_reconnection_order,
	schedule_reconnection,
)


def connect_local():
	site = os.environ.get("QOTA_TEST_SITE", "qota.localhost")
	sites_path = "/home/frappe/frappe-bench/sites"
	frappe.init(site=site, sites_path=sites_path)
	os.chdir(sites_path)
	frappe.connect()
	frappe.set_user("Administrator")


class _Fixtures:
	def __init__(self):
		self.prefix = f"QOTA-PROC-{uuid.uuid4().hex[:8]}-"
		self.rows = []

	def insert(self, doctype, **values):
		name = values.pop("name", f"{self.prefix}{uuid.uuid4().hex[:8]}")
		doc = frappe.get_doc(dict(doctype=doctype, name=name, **values))
		doc.db_insert()
		self.rows.append((doctype, doc.name))
		return doc.name

	def contract(self):
		code = str(uuid.uuid4().int)[:5].zfill(5)
		name = f"SC-{code}"
		while frappe.db.exists("Service Contract", name):
			code = str(uuid.uuid4().int)[:5].zfill(5)
			name = f"SC-{code}"
		doc = frappe.get_doc(dict(doctype="Service Contract", name=name, docstatus=0, status="Draft"))
		doc.db_insert()
		self.rows.append(("Service Contract", name))
		return name, code


class ContractProcessTests(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		self.stack = ExitStack()
		self.stack.enter_context(patch.object(frappe.db, "commit", lambda: None))
		self.addCleanup(self.stack.close)
		self.addCleanup(frappe.db.rollback)
		self.fx = _Fixtures()
		# Monday 2026-10-12 so weekday policies pass cleanly
		self.clock = datetime(2026, 10, 12, 10, 0, 0)
		self.day = self.clock.date()
		self.stack.enter_context(patch("frappe.utils.today", return_value=str(self.day)))
		frappe.db.set_single_value("Billing Settings", "reading_window_days", 5)

		self.st = frappe.get_doc(
			{
				"doctype": "Service Type",
				"service_name": f"SVC-{self.fx.prefix}",
				"policy_effective_from": "2026-01-01",
				"allowed_billing_modalities": "Both",
				"incomplete_period_policy": "Full Charge",
				"is_suspendable": 1,
				"allow_suspension_for_arrears": 1,
				"allow_suspension_for_refinancing_arrears": 1,
				"allow_suspension_on_request": 1,
				"allow_suspension_for_infraction": 1,
				"requires_technical_cut": 1,
				"requires_technical_reconnection": 1,
				"requires_connection_charge": 0,
				"reconnection_charge_on_arrears": 1,
				"reconnection_charge_on_infraction": 1,
				"reconnection_charge_on_request": 0,
				"allowed_suspension_weekdays": [{"weekday": day} for day in WEEKDAY_NAMES[:5]],
				"allowed_reconnection_weekdays": [{"weekday": day} for day in WEEKDAY_NAMES[:5]],
			}
		).insert()
		self.cat = frappe.get_doc(
			{
				"doctype": "Service Category",
				"service_name": f"CAT-{self.fx.prefix}",
				"service_type": self.st.name,
				"is_active": 1,
			}
		).insert()

		self.contract, self.code = self.fx.contract()
		subscriber = self.fx.insert("Subscriber", full_name="Synthetic status fixture")
		premises = self.fx.insert("Premises", sector="Center", block="1", house_number=self.code)
		frappe.db.set_value(
			"Service Contract",
			self.contract,
			dict(
				subscriber=subscriber,
				premises=premises,
				service_category=self.cat.name,
				billing_basis="Flat Rate",
				start_date=self.day - timedelta(days=30),
				status="Active",
			),
		)
		frappe.get_doc("Service Contract", self.contract).submit()
		self.cs = self._make_contract_service(metered=False)

	def _make_contract_service(self, metered=False):
		cs = frappe.get_doc(
			{
				"doctype": "Contract Service",
				"service_contract": self.contract,
				"service_type": self.st.name,
				"service_category": self.cat.name,
				"billing_basis": "Metered" if metered else "Flat Rate",
				"start_date": self.day - timedelta(days=30),
				"activation_date": self.day - timedelta(days=30),
				"status": "Active",
				"meter_id": f"MTR-{self.fx.prefix}" if metered else None,
				"initial_reading": 0 if metered else 0,
				"meter_max_reading": 1000 if metered else 0,
			}
		)
		cs.insert()
		activate_service(cs.name, str(self.day - timedelta(days=30)))
		cs.reload()
		return cs

	def _ensure_reconn_rate(self, reason="Subscriber Request", amount=0):
		ct = get_native_charge_type("Reconnection")
		rate = frappe.get_doc(
			{
				"doctype": "Service Charge Rate",
				"charge_type": ct,
				"scope": "Service Type",
				"service_type": self.st.name,
				"suspension_reason": reason,
				"effective_from": "2026-01-01",
				"amount": amount,
			}
		).insert()
		rate.submit()
		return rate

	def fingerprint(self, cs_name):
		return (
			frappe.db.get_value("Contract Service", cs_name, ["status"]),
			frappe.get_all(
				"Service Status Cycle",
				filters={"contract_service": cs_name},
				fields=["name", "docstatus", "status", "executed_suspension_date", "executed_reconnection_date", "reconnection_final_amount"],
				order_by="name",
			),
			frappe.get_all(
				"Debt Ledger Entry",
				filters={"service_contract": self.contract},
				fields=["name", "paid_amount", "outstanding_amount", "status"],
				order_by="name",
			),
			frappe.db.count("Meter Reading", {"contract_service": cs_name}),
		)

	def cycle(self, cs=None, metered=False, execute=False, exec_offset=0):
		target_cs = cs or (self._make_contract_service(metered=True) if metered else self.cs)
		doc = frappe.get_doc(
			{
				"doctype": "Service Status Cycle",
				"service_contract": self.contract,
				"contract_service": target_cs.name,
				"suspension_reason": "Subscriber Request",
				"suspension_order_date": str(self.day),
				"scheduled_suspension_date": str(self.day),
			}
		).insert()
		doc.submit()
		if execute:
			execute_suspension(
				doc.name,
				str(self.day + timedelta(days=exec_offset)),
				evidence="Crew cut confirmed",
				closing_reading=10 if target_cs.billing_basis == "Metered" else None,
			)
			doc.reload()
		return doc, target_cs

	def pay(self, cycle_doc, amount):
		debt = cycle_doc.reconnection_dle
		doc = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": self.contract,
				"payment_date": self.clock,
				"mode_of_payment": "Cash",
				"payment_items": [
					{
						"payment_concept": "Reconnection Fee",
						"amount": amount,
						"debt_ledger_entry": debt,
					}
				],
			}
		).insert()
		doc.submit()
		return doc, debt

	def test_formal_contract_and_cycle_suspension_execute_flat(self):
		self.assertEqual(frappe.db.get_value("Service Contract", self.contract, ["docstatus", "status"]), (1, "Active"))
		doc, cs = self.cycle()
		self.assertEqual(doc.status, "Suspension Scheduled")
		self.assertEqual(frappe.db.get_value("Contract Service", cs.name, "status"), "Active")
		execute_suspension(doc.name, str(self.day + timedelta(days=2)), evidence="Valves locked")
		self.assertEqual(frappe.db.get_value("Service Contract", self.contract, "status"), "Active")
		self.assertEqual(frappe.db.get_value("Contract Service", cs.name, "status"), "Suspended")
		self.assertEqual(
			frappe.db.get_value(doc.doctype, doc.name, ["status", "executed_suspension_date"]),
			("Suspension Executed", self.day + timedelta(days=2)),
		)
		doc.reload()
		with self.assertRaises(frappe.ValidationError):
			doc.cancel()
		with self.assertRaises(frappe.ValidationError):
			cancel_scheduled_suspension(doc.name, "Too late")

	def test_scheduled_cancel_via_action_and_new_cycle(self):
		doc, cs = self.cycle()
		cancel_scheduled_suspension(doc.name, "Subscriber updated data")
		doc.reload()
		self.assertEqual((doc.docstatus, doc.status), (1, "Cancelled"))
		new_cycle, _ = self.cycle(cs=cs)
		self.assertEqual(new_cycle.status, "Suspension Scheduled")

	def test_pending_cycle_duplicate_rejected(self):
		self.cycle()
		with self.assertRaises(frappe.ValidationError):
			self.cycle(cs=self.cs)

	def test_metered_cut_uses_execution_date_and_rollback(self):
		doc, cs = self.cycle(metered=True)
		frappe.db.savepoint("metered_cut")
		execute_suspension(doc.name, str(self.day), evidence="Meter sealed", closing_reading=10)
		self.assertEqual(frappe.db.get_value("Contract Service", cs.name, "status"), "Suspended")
		self.assertEqual(frappe.db.get_value("Meter Reading", {"contract_service": cs.name}, "reading_date"), self.day)
		frappe.db.rollback(save_point="metered_cut")
		self.assertEqual(frappe.db.get_value("Contract Service", cs.name, "status"), "Active")
		self.assertEqual(frappe.db.count("Meter Reading", {"contract_service": cs.name}), 0)

	def test_zero_fee_reconnection_and_payment_status_sync(self):
		c, cs = self.cycle(execute=True)
		issue_reconnection_order(c.name, order_date=str(self.day))
		c.reload()
		self.assertEqual(c.status, "Pending Reconnection Payment")
		self.assertEqual(c.reconnection_payment_status, "Not Applicable")
		self.assertEqual(frappe.db.count("Debt Ledger Entry", {"reference_name": c.name}), 0)
		schedule_reconnection(c.name, scheduled_date=str(self.day))
		execute_reconnection(c.name, executed_date=str(self.day), evidence="Valve reopened")
		self.assertEqual(frappe.db.get_value("Contract Service", cs.name, "status"), "Active")
		c.reload()
		self.assertEqual(c.status, "Completed")

	def test_partial_full_payment_and_cancel_restores_unpaid(self):
		from qota.collections.doctype.payment_receipt.payment_receipt import cancel_payment_receipt_with_reason

		settings = frappe.get_single("Collections Settings")
		settings.allow_partial_payments = 1
		settings.save()
		frappe.db.set_value("Service Type", self.st.name, "reconnection_charge_on_request", 1)
		self._ensure_reconn_rate("Subscriber Request", 100)
		c, cs = self.cycle(execute=True)
		issue_reconnection_order(c.name, order_date=str(self.day))
		c.reload()
		self.assertEqual(c.reconnection_payment_status, "Unpaid")
		partial, debt = self.pay(c, 35)
		c.reload()
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "status"), "Partially Paid")
		self.assertEqual(c.reconnection_payment_status, "Partially Paid")
		with self.assertRaises(frappe.ValidationError):
			schedule_reconnection(c.name, scheduled_date=str(self.day))
		full, _ = self.pay(c, 65)
		c.reload()
		self.assertEqual(c.reconnection_payment_status, "Paid")
		cancel_payment_receipt_with_reason(full.name, "Reverse final payment")
		cancel_payment_receipt_with_reason(partial.name, "Reverse partial payment")
		c.reload()
		self.assertEqual(c.reconnection_payment_status, "Unpaid")
		with self.assertRaises(frappe.ValidationError):
			schedule_reconnection(c.name, scheduled_date=str(self.day))

	def test_fee_payment_composition_reversal_and_dates(self):
		from qota.billing.doctype.service_charge_rate.service_charge_rate import MissingServiceChargeRate
		from qota.collections.doctype.payment_receipt.payment_receipt import cancel_payment_receipt_with_reason
		from qota.service_management.doctype.service_contract.service_contract import terminate_service

		frappe.db.set_single_value("Collections Settings", {
			"allow_partial_payments": 1,
			"enable_change_calculation": 0,
		})
		frappe.db.set_single_value("Billing Settings", "allow_reconnection_charge_modification", 0)

		frappe.db.set_value("Service Type", self.st.name, "reconnection_charge_on_request", 1)
		c, cs = self.cycle()
		with self.assertRaises(frappe.ValidationError):
			issue_reconnection_order(c.name, str(self.day))
		self.assertFalse(frappe.db.exists("Debt Ledger Entry", {"reference_name":c.name}))
		with self.assertRaises(frappe.ValidationError):
			execute_suspension(c.name, str(self.day - timedelta(days=3)), evidence="Too early")
		execute_suspension(c.name, str(self.day), evidence="Closed valve")
		with self.assertRaises(MissingServiceChargeRate):
			issue_reconnection_order(c.name, str(self.day))
		rate = self._ensure_reconn_rate("Subscriber Request", 100)
		with self.assertRaises(frappe.ValidationError):
			issue_reconnection_order(c.name, str(self.day), 95, "Approved discount")
		frappe.db.set_single_value("Billing Settings","allow_reconnection_charge_modification",1)
		with self.assertRaises(frappe.ValidationError):
			issue_reconnection_order(c.name, str(self.day), 95)
		issue_reconnection_order(c.name, str(self.day), 95, "Approved discount")
		c.reload()
		self.assertEqual(
			(
				c.reconnection_charge_rate,
				c.reconnection_default_amount,
				c.reconnection_final_amount,
				c.reconnection_allow_modification_applied,
				c.reconnection_amount_modified_by,
				c.reconnection_modification_reason,
			),
			(rate.name, 100, 95, 1, "Administrator", "Approved discount"),
		)
		with self.assertRaises(frappe.ValidationError):
			issue_reconnection_order(c.name, str(self.day))
		self.assertEqual(frappe.db.count("Debt Ledger Entry", {"reference_name": c.name}), 1)
		with self.assertRaisesRegex(frappe.ValidationError, "Settlement must be verified"):
			terminate_service(cs.name, str(self.day), "Pending reconnection charge")
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc({"doctype":"Debt Refinancing","service_contract":self.contract,
				"posting_date":self.day,"installments":1,"down_payment":0,"start_payment_date":self.day}).insert()
		fee = frappe.get_doc("Debt Ledger Entry", c.reconnection_dle)
		fee.flags._authorized_ledger_write = True
		fee.adjustment_credit_amount = 95
		fee.save()
		self.assertEqual(c.reload().reconnection_payment_status, "Unpaid")
		with self.assertRaises(frappe.ValidationError):
			schedule_reconnection(c.name, str(self.day))
		fee.adjustment_credit_amount = 0
		fee.advance_applied_amount = 15
		fee.save()
		partial, _ = self.pay(c, 35)
		with self.assertRaises(frappe.ValidationError):
			schedule_reconnection(c.name, str(self.day))
		final, _ = self.pay(c, 45)
		cancel_payment_receipt_with_reason(final.name, "Reverse synthetic reconnection settlement")
		self.assertEqual(c.reload().reconnection_payment_status, "Partially Paid")
		with self.assertRaises(frappe.ValidationError):
			schedule_reconnection(c.name, str(self.day))
		self.assertEqual(cs.reload().status, "Suspended")
		final, _ = self.pay(c, 45)
		tomorrow = str(self.day + timedelta(days=1))
		schedule_reconnection(c.name, tomorrow)
		with self.assertRaises(frappe.ValidationError):
			execute_reconnection(c.name, str(self.day), evidence="Early")
		with self.assertRaisesRegex(frappe.ValidationError, "Reconnection Scheduled"):
			cancel_payment_receipt_with_reason(final.name, "Reverse scheduled reconnection settlement")
		execute_reconnection(c.name, tomorrow, evidence="Reopened")
		with self.assertRaisesRegex(frappe.ValidationError, "Completed"):
			cancel_payment_receipt_with_reason(partial.name, "Reverse completed reconnection settlement")
		self.assertEqual((c.reload().status, c.reconnection_payment_status), ("Completed", "Paid"))

	def test_metered_reconnection_rollback_and_repeated_execution(self):
		c, cs = self.cycle(metered=True, execute=True)
		issue_reconnection_order(c.name, str(self.day))
		schedule_reconnection(c.name, str(self.day))
		before = self.fingerprint(cs.name)
		frappe.db.savepoint("before_reconnection")
		execute_reconnection(c.name, str(self.day),evidence="Meter open",initial_reading=10)
		with self.assertRaises(frappe.ValidationError):
			execute_reconnection(c.name, str(self.day),evidence="Repeated",initial_reading=10)
		self.assertEqual(frappe.db.count("Meter Reading", {"contract_service":cs.name,"reading_type":"Reconnection Start"}),1)
		frappe.db.rollback(save_point="before_reconnection")
		self.assertEqual(self.fingerprint(cs.name),before)

	def test_legacy_doctypes_rejected_operationally(self):
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Service Suspension",
					"service_contract": self.contract,
					"suspension_type": "Subscriber Request",
					"effective_date": str(self.day),
				}
			).insert()
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Service Fine",
					"service_contract": self.contract,
					"fine_type": "Legacy",
					"amount": 50,
				}
			).insert()


def run_local_tests():
	connect_local()
	try:
		suite = (
			unittest.defaultTestLoader.loadTestsFromNames(sys.argv[1:], module=sys.modules[__name__])
			if len(sys.argv) > 1
			else unittest.defaultTestLoader.loadTestsFromTestCase(ContractProcessTests)
		)
		return unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()
	finally:
		frappe.db.rollback()
		frappe.destroy()


if __name__ == "__main__":
	raise SystemExit(0 if run_local_tests() else 1)

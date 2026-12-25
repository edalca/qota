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


class ContractProcessTests(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		self.stack = ExitStack()
		self.stack.enter_context(patch.object(frappe.db, "commit", lambda: None))
		self.addCleanup(self.stack.close)
		self.addCleanup(frappe.db.rollback)
		self.tag = uuid.uuid4().hex[:8]
		self.reason = frappe.get_doc({
			"doctype": "Suspension Reason", "reason_name": f"Request {self.tag}", "enabled": 1,
		}).insert().name
		# Monday 2026-10-12 so weekday policies pass cleanly
		self.clock = datetime(2026, 10, 12, 10, 0, 0)
		self.day = self.clock.date()
		self.stack.enter_context(patch("frappe.utils.today", return_value=str(self.day)))
		frappe.db.set_single_value("Billing Settings", "reading_window_days", 5)

		policy = {
			"doctype": "Service Type",
			"policy_effective_from": "2026-01-01",
			"allowed_billing_modalities": "Both",
			"incomplete_period_policy": "Full Charge",
			"is_suspendable": 1,
			"allow_suspension_for_arrears": 1,
			"allow_suspension_for_refinancing_arrears": 1,
			"allowed_reasons": [{"administrative_reason": self.reason}],
			"requires_technical_cut": 1,
			"requires_technical_reconnection": 1,
			"allowed_suspension_weekdays": [{"weekday": day} for day in WEEKDAY_NAMES[:5]],
			"allowed_reconnection_weekdays": [{"weekday": day} for day in WEEKDAY_NAMES[:5]],
		}
		self.st = frappe.get_doc(dict(policy, service_name=f"Flat {self.tag}")).insert()
		metered = frappe.get_doc(dict(policy, service_name=f"Metered {self.tag}")).insert()
		category = frappe.get_doc({
			"doctype": "Service Category", "service_name": f"Category {self.tag}",
			"members": [
				{"service_type": self.st.name, "billing_basis": "Flat Rate"},
				{"service_type": metered.name, "billing_basis": "Metered"},
			],
		}).insert()
		for member in category.members:
			frappe.get_doc({
				"doctype": "Service Rate", "rate_name": f"{member.billing_basis} {self.tag}", "rate_scope": "Standard",
				"service_category": category.name, "service_type": member.service_type, "billing_basis": member.billing_basis,
				"effective_from": "2026-01-01", "flat_rate_price": 100 if member.billing_basis == "Flat Rate" else 0,
				"fixed_charge": 100 if member.billing_basis == "Metered" else 0,
			}).insert().submit()
		subscriber = frappe.get_doc({
			"doctype": "Subscriber", "full_name": f"Synthetic status {self.tag}", "id_type": "Passport",
			"id_number": f"PROC{self.tag}", "subscriber_type": "Natural Person", "birth_date": "1990-01-01",
			"gender": "Male", "primary_phone_region": "HN", "primary_phone": "99998888",
		}).insert()
		premises = frappe.get_doc({
			"doctype": "Premises", "sector": "Center", "block": self.tag, "house_number": "1",
		}).insert()
		self.contract = frappe.get_doc({
			"doctype": "Service Contract", "subscriber": subscriber.name, "premises": premises.name,
			"service_category": category.name, "start_date": self.day - timedelta(days=30),
		}).insert().submit().name
		self.cs = frappe.get_doc("Contract Service", {"service_contract": self.contract, "service_type": self.st.name})
		self.metered = frappe.get_doc("Contract Service", {"service_contract": self.contract, "service_type": metered.name})

	def _activate_metered_service(self):
		activate_service(self.metered.name, str(self.metered.start_date),
			meter_id=f"MTR-{self.tag}", initial_reading=0, meter_max_reading=1000)
		return self.metered.reload()

	def _ensure_reconn_rate(self, amount=0, *, service_type=None, effective_from="2026-01-01", reason=None):
		ct = get_native_charge_type("Reconnection")
		rate = frappe.get_doc(
			{
				"doctype": "Service Charge Rate",
				"charge_type": ct,
				"scope": "Service Type",
				"service_type": service_type or self.st.name,
				"suspension_reason": "Administrative",
				"administrative_reason": reason or self.reason,
				"effective_from": effective_from,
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
		target_cs = cs or (self._activate_metered_service() if metered else self.cs)
		doc = frappe.get_doc(
			{
				"doctype": "Service Status Cycle",
				"service_contract": self.contract,
				"contract_service": target_cs.name,
				"suspension_reason": "Administrative",
				"administrative_reason": self.reason,
				"suspension_notes": "Requested",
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

	def test_dated_administrative_permissions_and_filtered_reasons(self):
		from qota.service_management.doctype.service_status_cycle.service_status_cycle import (
			administrative_reason_query, evaluate_service_suspension_eligibility,
		)
		from qota.service_management.doctype.service_type.service_type import record_policy_revision

		other = frappe.get_doc({"doctype": "Suspension Reason", "reason_name": f"Other {self.tag}"}).insert()
		with self.assertRaises(frappe.ValidationError):
			record_policy_revision(self.st.name, "2026-02-01", 1, "Full Charge", change_reason="Duplicate",
				allowed_reasons=[self.reason, self.reason])
		record_policy_revision(self.st.name, "2026-02-01", 1, "Full Charge", change_reason="New options",
			allow_suspension_for_arrears=0, allow_suspension_for_refinancing_arrears=0,
			allowed_reasons=[self.reason, other.name])
		self.assertTrue(self.st.allows_suspension_reason("Arrears", "2026-01-31"))
		self.assertFalse(self.st.allows_suspension_reason("Arrears", self.day))
		self.assertFalse(self.st.allows_suspension_reason("Administrative", "2026-01-31", other.name))
		self.assertTrue(self.st.allows_suspension_reason("Administrative", self.day, other.name))
		self.assertFalse(evaluate_service_suspension_eligibility(
			self.cs.name, "Arrears", eval_date=self.day)["eligible"])
		def choices(service):
			return {row[0] for row in administrative_reason_query("Suspension Reason", "", "name", 0, 20,
				{"contract_service": service.name, "order_date": str(self.day)})}
		self.assertEqual(choices(self.cs), {self.reason, other.name})
		self.assertEqual(choices(self.metered), {self.reason})
		other.enabled = 0
		other.save()
		self.assertEqual(choices(self.cs), {self.reason})
		self.assertFalse(self.st.allows_suspension_reason("Administrative", self.day, other.name))
		with self.assertRaises(frappe.ValidationError):
			frappe.delete_doc("Suspension Reason", other.name, force=True)

	def test_invalid_or_forged_suspension_has_no_economic_effect(self):
		foreign = frappe.get_doc({"doctype": "Suspension Reason", "reason_name": f"Foreign {self.tag}"}).insert()
		tables = ("Debt Ledger Entry", "Advance Ledger Entry", "Payment Receipt", "Treasury Ledger Entry")
		before = [frappe.db.count(dt) for dt in tables]
		for reason, notes, extra in ((None, "Reason", {}), (foreign.name, "Reason", {}),
			(self.reason, "", {}), (self.reason, "Reason", {"reconnection_final_amount": 1})):
			with self.assertRaises(frappe.ValidationError):
				frappe.get_doc({
					"doctype": "Service Status Cycle", "service_contract": self.contract, "contract_service": self.cs.name,
					"suspension_reason": "Administrative", "administrative_reason": reason, "suspension_notes": notes,
					"suspension_order_date": self.day, "scheduled_suspension_date": self.day, **extra,
				}).insert()
		doc, _service = self.cycle(execute=True)
		self.assertEqual(before, [frappe.db.count(dt) for dt in tables])
		doc.administrative_reason = foreign.name
		with self.assertRaises(frappe.ValidationError):
			doc.save()
		self.assertEqual(doc.reload().administrative_reason, self.reason)

	def test_missing_tariff_and_retroactive_category_override(self):
		from qota.billing.doctype.service_charge_rate.service_charge_rate import MissingServiceChargeRate

		cycle, service = self.cycle(execute=True)
		with self.assertRaises(MissingServiceChargeRate):
			issue_reconnection_order(cycle.name, str(self.day))
		self.assertFalse(cycle.reload().reconnection_order_date)
		rate = self._ensure_reconn_rate(0)
		issue_reconnection_order(cycle.name, str(self.day))
		self.assertEqual(cycle.reload().valuation_currency, frappe.db.get_single_value("Billing Settings", "default_currency"))
		with self.assertRaises(frappe.ValidationError):
			rate.cancel()
		override = frappe.get_doc({
			"doctype": "Service Charge Rate", "charge_type": rate.charge_type,
			"scope": "Service Category", "service_type": service.service_type,
			"service_category": service.service_category, "effective_from": self.day, "amount": 30,
			"suspension_reason": "Administrative", "administrative_reason": self.reason,
		}).insert()
		with self.assertRaises(frappe.ValidationError):
			override.submit()
		self.assertFalse(cycle.reload().reconnection_dle)

	def test_request_date_rates_and_atomicity(self):
		from qota.billing.doctype.service_charge_rate.service_charge_rate import (
			MissingServiceChargeRate, resolve_service_charge_rate,
		)
		from qota.service_management.doctype.service_status_cycle import service_status_cycle as cycles

		day = self.day + timedelta(days=1)
		later = self.day + timedelta(days=2)
		with self.assertRaises(frappe.ValidationError):
			self._ensure_reconn_rate(-1)
		first = self._ensure_reconn_rate(15)
		cycle, _service = self.cycle(execute=True)
		reason = frappe.get_doc("Suspension Reason", self.reason)
		reason.enabled = 0
		reason.save()
		second = self._ensure_reconn_rate(25, effective_from=day)
		with self.assertRaises(frappe.ValidationError):
			self._ensure_reconn_rate(30, effective_from=day)
		self._ensure_reconn_rate(0, service_type=self.metered.service_type, effective_from=later)
		def rate(service, when):
			return resolve_service_charge_rate(first.charge_type, when, service_type=service,
				suspension_reason="Administrative", administrative_reason=self.reason)
		self.assertEqual(rate(self.st.name, self.day).name, first.name)
		with self.assertRaises(MissingServiceChargeRate):
			rate(self.metered.service_type, day)
		self.assertEqual(rate(self.metered.service_type, later).amount, 0)
		with self.assertRaises(frappe.ValidationError):
			issue_reconnection_order(cycle.name, str(day), expected_rate=first.name)
		with patch.object(cycles, "queue_domain_event", side_effect=RuntimeError("Interrupted")):
			with self.assertRaises(RuntimeError):
				issue_reconnection_order(cycle.name, str(day))
		self.assertFalse(cycle.reload().reconnection_order_date)
		self.assertFalse(frappe.db.exists("Debt Ledger Entry", {"reference_name": cycle.name}))
		issue_reconnection_order(cycle.name, str(day))
		self.assertEqual(cycle.reload().reconnection_charge_rate, second.name)
		self.assertEqual(cycle.reconnection_final_amount, 25)
		self.assertEqual(cycle.reconnection_order_date, day)
		self._ensure_reconn_rate(35, effective_from=later)
		self.assertEqual(cycle.reload().reconnection_final_amount, 25)
		with self.assertRaises(frappe.ValidationError):
			second.reload().cancel()
		with self.assertRaises(frappe.ValidationError):
			issue_reconnection_order(cycle.name, str(later))
		self.assertEqual(frappe.db.count("Debt Ledger Entry", {"reference_name": cycle.name}), 1)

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

	def test_explicit_reconnection_date_and_atomic_history(self):
		self._ensure_reconn_rate()
		cycle, service = self.cycle(execute=True)
		issue_reconnection_order(cycle.name, str(self.day))
		schedule_reconnection(cycle.name, str(self.day))
		with self.assertRaises(frappe.ValidationError):
			execute_reconnection(cycle.name, evidence="Confirmed")
		before = self.fingerprint(service.name)
		with patch.object(type(cycle), "before_update_after_submit", side_effect=RuntimeError):
			with self.assertRaises(RuntimeError):
				execute_reconnection(cycle.name, str(self.day), evidence="Confirmed")
		self.assertEqual(before, self.fingerprint(service.name))
		self.assertEqual(service.reload().plan_history[-1].event_type, "Suspension")
		execute_reconnection(cycle.name, str(self.day), evidence="Confirmed")
		row = service.reload().plan_history[-1]
		self.assertEqual((row.effective_from, row.actor), (self.day, frappe.session.user))
		self.assertEqual(row.reference_name, cycle.name)
		self.assertTrue(row.recorded_at)
		self.assertEqual(self.metered.reload().status, "Pending Activation")

	def test_zero_fee_reconnection_and_payment_status_sync(self):
		self._ensure_reconn_rate()
		c, cs = self.cycle(execute=True)
		issue_reconnection_order(c.name, order_date=str(self.day))
		c.reload()
		self.assertEqual(c.status, "Reconnection Requested")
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
		self._ensure_reconn_rate(100)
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
		cancel_payment_receipt_with_reason(full.name, "Reverse final payment", request_id=frappe.generate_hash(length=24))
		cancel_payment_receipt_with_reason(partial.name, "Reverse partial payment", request_id=frappe.generate_hash(length=24))
		c.reload()
		self.assertEqual(c.reconnection_payment_status, "Unpaid")
		with self.assertRaises(frappe.ValidationError):
			schedule_reconnection(c.name, scheduled_date=str(self.day))

	def test_fee_payment_composition_reversal_and_dates(self):
		from qota.billing.doctype.service_charge_rate.service_charge_rate import MissingServiceChargeRate
		from qota.collections.doctype.payment_receipt.payment_receipt import cancel_payment_receipt_with_reason
		from qota.service_management.doctype.contract_service.contract_service import terminate_service

		frappe.db.set_single_value("Collections Settings", {
			"allow_partial_payments": 1,
			"enable_change_calculation": 0,
		})
		frappe.db.set_single_value("Billing Settings", "allow_reconnection_charge_modification", 0)

		c, cs = self.cycle()
		with self.assertRaises(frappe.ValidationError):
			issue_reconnection_order(c.name, str(self.day))
		self.assertFalse(frappe.db.exists("Debt Ledger Entry", {"reference_name":c.name}))
		with self.assertRaises(frappe.ValidationError):
			execute_suspension(c.name, str(self.day - timedelta(days=3)), evidence="Too early")
		execute_suspension(c.name, str(self.day), evidence="Closed valve")
		with self.assertRaises(MissingServiceChargeRate):
			issue_reconnection_order(c.name, str(self.day))
		rate = self._ensure_reconn_rate(100)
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
		cancel_payment_receipt_with_reason(final.name, "Reverse synthetic reconnection settlement", request_id=frappe.generate_hash(length=24))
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
			cancel_payment_receipt_with_reason(final.name, "Reverse scheduled reconnection settlement", request_id=frappe.generate_hash(length=24))
		execute_reconnection(c.name, tomorrow, evidence="Reopened")
		with self.assertRaisesRegex(frappe.ValidationError, "Completed"):
			cancel_payment_receipt_with_reason(partial.name, "Reverse completed reconnection settlement", request_id=frappe.generate_hash(length=24))
		self.assertEqual((c.reload().status, c.reconnection_payment_status), ("Completed", "Paid"))

	def test_metered_reconnection_rollback_and_repeated_execution(self):
		self._ensure_reconn_rate(service_type=self.metered.service_type)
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

	def test_only_current_suspensions_appear_after_partial_reactivation(self):
		from qota.service_management.doctype.service_status_cycle.service_status_cycle import (
			current_suspension_statuses,
		)

		def state():
			rows = frappe.get_all("Contract Service", filters={"service_contract": self.contract},
				fields=["service_contract", "status"])
			return current_suspension_statuses(rows).get(self.contract)

		self._activate_metered_service()
		self._ensure_reconn_rate()
		cycle, service = self.cycle(execute=True)
		self.assertEqual(state(), frappe._("Partially Suspended"))
		issue_reconnection_order(cycle.name, str(self.day))
		schedule_reconnection(cycle.name, str(self.day))
		self.assertIn(frappe._("Reconnection Scheduled"), state())
		execute_reconnection(cycle.name, str(self.day), evidence="Service restored")
		self.assertIsNone(state())
		other, service = self.cycle()
		cancel_scheduled_suspension(other.name, reason="Order withdrawn")
		self.assertIsNone(state())

	def test_absorbed_suspension_stays_resolved_after_cancellation(self):
		from qota.service_management.doctype.service_contract.service_contract import evaluate_contract_closure
		from qota.service_management.doctype.contract_service.contract_service import terminate_service

		def gate():
			return evaluate_contract_closure(self.contract, self.day, lock=True)["conditions"]["operational_orders"]

		# Reproduce the pre-existing source row without running obsolete lifecycle hooks.
		source = frappe.get_doc({"doctype": "Service Suspension", "name": f"Legacy-{self.tag}",
			"service_contract": self.contract, "docstatus": 1, "status": "Scheduled"})
		source.db_insert()
		self.assertFalse(gate()["ok"])
		cycle, service = self.cycle()
		frappe.db.set_value("Service Status Cycle", cycle.name, "source_legacy_suspension", source.name)
		self.assertFalse(gate()["ok"])
		cancel_scheduled_suspension(cycle.name, reason="Order withdrawn")
		self.assertTrue(gate()["ok"])
		terminate_service(service.name, str(self.day), reason="End of service", service_contract=self.contract)
		self.assertEqual(service.reload().status, "Terminated")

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

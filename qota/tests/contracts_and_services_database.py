"""Database integration, security, concurrency, and migration tests for contracts and services."""

from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from queue import Queue
from threading import Event
from time import monotonic, sleep
import os
import sys
import unittest
import uuid
from unittest.mock import patch

import frappe
from frappe.modules.patch_handler import PatchError
from frappe.utils import add_days, today

from qota.setup import DOMAIN_ROLES

from qota.service_management.contract_closure import evaluate_contract_closure
from qota.service_management.doctype.contract_service.contract_service import (
	activate_service,
	change_service_plan,
	reconnect_service,
	suspend_service,
	update_pending_service,
)
from qota.service_management.doctype.premises.premises import premises_search
from qota.service_management.doctype.service_contract import service_contract as sc_module
from qota.service_management.doctype.service_contract.service_contract import (
	terminate_service,
	check_contract_closure_eligibility,
	close_contract,
	get_contract_services_overview,
	service_contract_data,
	service_contract_query,
)
from qota.service_management.doctype.service_type.service_type import (
	get_effective_policy_revision,
	get_policy_revisions,
	record_controlled_historical_policy_revision,
	record_policy_revision,
)
from qota.patches import v16_x_x_migrate_contracts_to_contract_services as contract_service_migration


def connect_local():
	site = os.environ.get("QOTA_TEST_SITE", "qota.localhost")
	sites_path = "/home/frappe/frappe-bench/sites"
	frappe.init(site=site, sites_path=sites_path)
	os.chdir(sites_path)
	frappe.connect()
	frappe.set_user("Administrator")


class ContractsAndServicesDatabaseTests(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		self.stack = ExitStack()
		self.stack.enter_context(patch.object(frappe.db, "commit", lambda: None))
		self.addCleanup(self.stack.close)
		self.addCleanup(self._cleanup)
		self.tag = uuid.uuid4().hex[:8].upper()
		self.counter = 0

	def _cleanup(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def _next_num(self) -> int:
		self.counter += 1
		return 900000 + int(self.tag[:4], 16) + self.counter

	def _make_user(self, roles: list[str]) -> str:
		email = f"contract-test-{self.tag.lower()}-{self._next_num()}@example.invalid"
		u = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "Contract",
				"last_name": "Tester",
				"user_type": "System User",
				"send_welcome_email": 0,
				"roles": [{"doctype": "Has Role", "role": r} for r in roles],
			}
		)
		u.flags.no_welcome_email = True
		u.insert(ignore_permissions=True)
		return u.name

	def _make_subscriber(self, name: str | None = None, id_num: str | None = None) -> str:
		doc = frappe.get_doc(
			{
				"doctype": "Subscriber",
				"subscriber_type": "Natural Person",
				"full_name": name or f"Contract Subscriber {self.tag}-{self._next_num()}",
				"id_type": "Passport",
				"id_number": id_num or f"P{self.tag}{self._next_num()}",
				"birth_date": "1985-05-10",
				"gender": "Male",
				"primary_phone_region": "HN",
				"primary_phone": "99998888",
			}
		).insert()
		return doc.name

	def _make_premises(self, sector: str | None = None, block: str | None = None, house: str | None = None) -> str:
		n = self._next_num()
		doc = frappe.get_doc(
			{
				"doctype": "Premises",
				"sector": sector or str(n),
				"block": block or str(n + 1),
				"house_number": house or str(n + 2),
				"address_reference": "Synthetic premises for contract tests",
			}
		).insert()
		return doc.name

	def _make_service_type(self, name: str, **overrides) -> str:
		payload = {
			"doctype": "Service Type",
			"service_name": f"{name} {self.tag}-{self._next_num()}",
			"is_active": 1,
			"policy_effective_from": "2026-01-01",
			"allowed_billing_modalities": "Both",
			"allow_discounts": 1,
			"incomplete_period_policy": "Full Charge",
			"incomplete_period_threshold_days": 0,
			"is_suspendable": 1,
			"allow_suspension_for_arrears": 1,
			"allow_suspension_on_request": 1,
			"allow_suspension_for_infraction": 1,
			"requires_technical_cut": 1,
			"requires_technical_reconnection": 1,
			"allows_fines": 1,
			"requires_connection_charge": 0,
		}
		payload.update(overrides)
		return frappe.get_doc(payload).insert().name

	def _make_category(self, service_type: str, label: str = "Standard") -> str:
		return frappe.get_doc(
			{
				"doctype": "Service Category",
				"service_name": f"{label} {self.tag}-{self._next_num()}",
				"service_type": service_type,
				"is_active": 1,
			}
		).insert().name

	def _make_contract(self, subscriber: str, premises: str, start_date: str = "2026-01-01", submit: bool = True):
		doc = frappe.get_doc(
			{
				"doctype": "Service Contract",
				"subscriber": subscriber,
				"premises": premises,
				"start_date": start_date,
			}
		).insert()
		if submit:
			doc.submit()
		return doc

	def _ensure_billing_year(self, year_num: int) -> str:
		existing = frappe.db.get_value("Billing Year", {"year_name": str(year_num)}, "name")
		if existing:
			return existing
		return frappe.get_doc(
			{
				"doctype": "Billing Year",
				"year_name": str(year_num),
				"start_date": f"{year_num}-01-01",
				"end_date": f"{year_num}-12-31",
				"is_closed": 0,
			}
		).insert().name

	def _ensure_standard_rate(self, service_category: str, service_type: str, billing_basis: str, eff_from: str):
		existing = frappe.db.exists(
			"Service Rate",
			{
				"rate_scope": "Standard",
				"service_category": service_category,
				"service_type": service_type,
				"billing_basis": billing_basis,
				"docstatus": 1,
				"effective_from": ["<=", eff_from],
			},
		)
		if existing:
			return existing
		rate = frappe.get_doc(
			{
				"doctype": "Service Rate",
				"rate_name": f"Rate-{service_category}-{self.tag}",
				"rate_scope": "Standard",
				"service_type": service_type,
				"service_category": service_category,
				"billing_basis": billing_basis,
				"effective_from": eff_from,
				"flat_rate_price": 100.0 if billing_basis == "Flat Rate" else 0.0,
				"fixed_charge": 100.0 if billing_basis == "Metered" else 0.0,
				"min_consumption": 0,
				"metered_calculation_method": "Progressive Tiered",
			}
		)
		rate.flags.allow_historical_rate = True
		rate.insert()
		rate.submit()
		return rate.name

	def _make_submitted_bill(self, contract_name: str, year_num: int, month_name: str, start_d: str, end_d: str):
		fy = self._ensure_billing_year(year_num)
		cs_rows = frappe.get_all(
			"Contract Service",
			filters={"service_contract": contract_name},
			fields=["name", "service_category", "service_type", "billing_basis"],
		)
		for cs in cs_rows:
			self._ensure_standard_rate(cs.service_category, cs.service_type, cs.billing_basis, start_d)

		bill = frappe.get_doc(
			{
				"doctype": "Monthly Bill",
				"service_contract": contract_name,
				"fiscal_year": fy,
				"fiscal_month": month_name,
				"start_date": start_d,
				"end_date": end_d,
				"posting_date": frappe.utils.today(),
				**(
					{"grand_total": 100, "items": [{"description": "Synthetic charge", "amount": 100}]}
					if not cs_rows
					else {}
				),
			}
		)
		bill.flags.skip_billing_continuity_check = True
		if not cs_rows:
			bill.flags.skip_engine_calculation = True
		bill.insert()
		bill.submit()
		return bill

	def test_modules_and_nine_native_roles_exist(self):
		self.assertTrue(frappe.db.exists("Module Def", "Collections"))
		for role in (
			"Governance Manager",
			"Governance User",
			"Billing Manager",
			"Billing User",
			"Collections Manager",
			"Collections User",
			"Treasury Manager",
			"Treasury User",
			"Auditor",
		):
			self.assertTrue(frappe.db.exists("Role", role), f"Missing role {role}")

	def test_scn01_contract_without_services_and_independent_service_states(self):
		sub = self._make_subscriber()
		prem = self._make_premises()
		contract = self._make_contract(sub, prem, "2026-01-01", submit=True)
		self.assertEqual((contract.docstatus, contract.status), (1, "Active"))
		self.assertEqual(get_contract_services_overview(contract.name), [])

		st_water = self._make_service_type("Water")
		cat_water = self._make_category(st_water, "Domestic")
		st_trash = self._make_service_type("Garbage", is_suspendable=0, allowed_billing_modalities="Flat Rate Only")
		cat_trash = self._make_category(st_trash, "Garbage Flat")
		st_contrib = self._make_service_type("Contribution", is_suspendable=0, allowed_billing_modalities="Flat Rate Only")
		cat_contrib = self._make_category(st_contrib, "Contrib Flat")

		cs_water = frappe.get_doc(
			{
				"doctype": "Contract Service",
				"service_contract": contract.name,
				"service_type": st_water,
				"service_category": cat_water,
				"billing_basis": "Flat Rate",
				"start_date": "2026-01-05",
			}
		).insert()
		cs_trash = frappe.get_doc(
			{
				"doctype": "Contract Service",
				"service_contract": contract.name,
				"service_type": st_trash,
				"service_category": cat_trash,
				"billing_basis": "Flat Rate",
				"start_date": "2026-01-05",
			}
		).insert()
		cs_contrib = frappe.get_doc(
			{
				"doctype": "Contract Service",
				"service_contract": contract.name,
				"service_type": st_contrib,
				"service_category": cat_contrib,
				"billing_basis": "Flat Rate",
				"start_date": "2026-01-05",
			}
		).insert()

		self.assertEqual(cs_water.status, "Pending Activation")
		activate_service(cs_water.name, "2026-01-05")
		activate_service(cs_trash.name, "2026-01-05")
		activate_service(cs_contrib.name, "2026-01-05")

		# Suspending Water keeps Garbage, Contribution, and Service Contract Active
		suspend_service(cs_water.name, "2026-02-01", "Arrears")
		self.assertEqual(frappe.db.get_value("Contract Service", cs_water.name, "status"), "Suspended")
		self.assertEqual(frappe.db.get_value("Contract Service", cs_trash.name, "status"), "Active")
		self.assertEqual(frappe.db.get_value("Contract Service", cs_contrib.name, "status"), "Active")
		self.assertEqual(frappe.db.get_value("Service Contract", contract.name, "status"), "Active")

		# Terminating Contribution does not affect Water or Garbage
		terminate_service(cs_contrib.name, "2026-02-10", "Subscriber ended contribution")
		self.assertEqual(frappe.db.get_value("Contract Service", cs_contrib.name, "status"), "Terminated")
		self.assertEqual(frappe.db.get_value("Contract Service", cs_water.name, "status"), "Suspended")
		self.assertEqual(frappe.db.get_value("Contract Service", cs_trash.name, "status"), "Active")

		reconnect_service(cs_water.name, "2026-02-15")
		self.assertEqual(frappe.db.get_value("Contract Service", cs_water.name, "status"), "Active")

	def test_scn04_policy_revisions_and_contract_service_plan_history(self):
		st_name = self._make_service_type(
			"Water Policy",
			policy_effective_from="2026-01-01",
			allow_discounts=1,
			incomplete_period_policy="Full Charge",
		)
		revs = get_policy_revisions(st_name)
		self.assertEqual(len(revs), 1)
		self.assertEqual(revs[0].revision_number, 1)

		# Direct modification on Service Type policy fields is blocked
		st_doc = frappe.get_doc("Service Type", st_name)
		st_doc.allow_discounts = 0
		with self.assertRaises(frappe.ValidationError):
			st_doc.save()

		# Direct insert / delete / rename on Service Type Policy Revision is blocked
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Service Type Policy Revision",
					"service_type": st_name,
					"revision_number": 99,
					"effective_from": "2026-01-01",
					"incomplete_period_policy": "Full Charge",
					"recorded_by": "Administrator",
					"recorded_at": "2026-01-01 00:00:00",
					"change_reason": "Bypass",
				}
			).insert()
		rev1_doc = frappe.get_doc("Service Type Policy Revision", revs[0].name)
		with self.assertRaises(frappe.ValidationError):
			rev1_doc.delete()
		with self.assertRaises(frappe.ValidationError):
			rev1_doc.before_rename(rev1_doc.name, "NEW-NAME")

		# Ordinary revisions must be strictly ascending
		record_policy_revision(
			st_name,
			effective_from="2026-02-01",
			allow_discounts=1,
			incomplete_period_policy="Proportional",
			incomplete_period_threshold_days=0,
			change_reason="February policy",
		)
		record_policy_revision(
			st_name,
			effective_from="2026-03-01",
			allow_discounts=0,
			incomplete_period_policy="Minimum Days Threshold",
			incomplete_period_threshold_days=15,
			change_reason="Board resolution March",
		)
		# Ordinary retroactive or same-start revisions must fail
		with self.assertRaises(frappe.ValidationError):
			record_policy_revision(
				st_name,
				effective_from="2026-02-15",
				allow_discounts=0,
				incomplete_period_policy="Full Charge",
				incomplete_period_threshold_days=0,
				change_reason="Retroactive attempt",
			)
		with self.assertRaises(frappe.ValidationError):
			record_policy_revision(
				st_name,
				effective_from="2026-03-01",
				allow_discounts=1,
				incomplete_period_policy="Full Charge",
				incomplete_period_threshold_days=0,
				change_reason="Same start attempt",
			)
		jan = get_effective_policy_revision(st_name, "2026-01-15")
		feb = get_effective_policy_revision(st_name, "2026-02-15")
		mar = get_effective_policy_revision(st_name, "2026-03-15")
		self.assertEqual(jan["incomplete_period_policy"], "Full Charge")
		self.assertEqual(feb["incomplete_period_policy"], "Proportional")
		self.assertEqual(mar["incomplete_period_policy"], "Minimum Days Threshold")
		self.assertEqual((mar["allow_discounts"], mar["incomplete_period_threshold_days"]), (0, 15))

		# Contract Service category & modality transitions
		cat1 = self._make_category(st_name, "Normal")
		cat2 = self._make_category(st_name, "Cistern")
		other_st = self._make_service_type("Trash")
		other_cat = self._make_category(other_st, "Trash Cat")

		sub = self._make_subscriber()
		prem = self._make_premises()
		contract = self._make_contract(sub, prem, "2026-01-01")

		# Incompatible category/service_type rejected
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Contract Service",
					"service_contract": contract.name,
					"service_type": st_name,
					"service_category": other_cat,
					"billing_basis": "Flat Rate",
					"start_date": "2026-01-01",
				}
			).insert()

		cs = frappe.get_doc(
			{
				"doctype": "Contract Service",
				"service_contract": contract.name,
				"service_type": st_name,
				"service_category": cat1,
				"billing_basis": "Flat Rate",
				"start_date": "2026-01-01",
			}
		).insert()
		update_pending_service(cs.name, service_category=cat2)
		activate_service(cs.name, "2026-01-01")
		change_service_plan(
			cs.name,
			effective_date="2026-02-01",
			service_category=cat1,
			billing_basis="Metered",
			meter_id=f"MTR-{self.tag}",
			initial_reading=10,
			notes="Installed meter and moved to Normal",
		)
		cs.reload()
		self.assertEqual(cs.billing_basis, "Metered")
		self.assertEqual(cs.service_category, cat1)
		self.assertEqual(len(cs.plan_history), 3)
		self.assertEqual([h.event_type for h in cs.plan_history], ["Registration", "Activation", "Plan Change"])
		self.assertEqual(cs.plan_history[1].effective_to, date(2026, 1, 31))

		# Narrowing Service Type allowed modalities blocked while Metered service exists
		st_doc.reload()
		st_doc.allowed_billing_modalities = "Flat Rate Only"
		with self.assertRaises(frappe.ValidationError):
			st_doc.save()

		# Direct bypass edit & deleting activated Contract Service blocked
		cs.service_category = cat2
		with self.assertRaises(frappe.ValidationError):
			cs.save()
		cs.reload()
		with self.assertRaises(frappe.ValidationError):
			cs.delete()

	def test_scn19_premises_exclusivity_and_six_closure_conditions(self):
		self._ensure_billing_year(2026)
		sub1 = self._make_subscriber()
		sub2 = self._make_subscriber()
		prem = self._make_premises()
		c1 = self._make_contract(sub1, prem, "2026-01-01", submit=True)

		# Draft on occupied premises is also rejected early
		c2 = frappe.get_doc(
			{"doctype": "Service Contract", "subscriber": sub2, "premises": prem, "start_date": "2026-01-10"}
		)
		with self.assertRaises(frappe.ValidationError):
			c2.insert()

		st = self._make_service_type("Water Close")
		cat = self._make_category(st, "Domestic Close")
		cs = frappe.get_doc(
			{
				"doctype": "Contract Service",
				"service_contract": c1.name,
				"service_type": st,
				"service_category": cat,
				"billing_basis": "Flat Rate",
				"start_date": "2026-01-01",
			}
		).insert()

		# 1. Pending Activation service blocks closure
		eval_pending = evaluate_contract_closure(c1.name, "2026-01-31")
		self.assertFalse(eval_pending["can_close"])
		self.assertEqual(eval_pending["conditions"]["services"]["status"], "impediment")

		activate_service(cs.name, "2026-01-01")
		# Even when service is Suspended, Premises remains exclusive and contract cannot close
		suspend_service(cs.name, "2026-01-15", "Arrears")
		self.assertEqual(frappe.db.get_value("Service Contract", c1.name, "status"), "Active")
		with self.assertRaises(frappe.ValidationError):
			close_contract(c1.name, "2026-01-31", "Attempt while suspended")

		terminate_service(cs.name, "2026-01-31", "Subscriber moved")

		# 3. Unbilled accrued period blocks closure; bill and settle DLE to proceed
		eval_unbilled = evaluate_contract_closure(c1.name, "2026-01-31")
		self.assertFalse(eval_unbilled["can_close"])
		self.assertEqual(eval_unbilled["conditions"]["accrued_periods"]["status"], "impediment")

		bill = self._make_submitted_bill(c1.name, 2026, "January", "2026-01-01", "2026-01-31")
		dle_name = frappe.db.get_value(
			"Debt Ledger Entry", {"reference_doctype": "Monthly Bill", "reference_name": bill.name}, "name"
		)

		# 2. 0.01 outstanding obligation blocks closure
		frappe.db.set_value("Debt Ledger Entry", dle_name, {"paid_amount": 99.99, "outstanding_amount": 0.01, "status": "Partially Paid"})
		eval_cent = evaluate_contract_closure(c1.name, "2026-01-31")
		self.assertFalse(eval_cent["can_close"])
		self.assertEqual(eval_cent["conditions"]["obligations"]["status"], "impediment")

		# Settle DLE to 0.00 via Payment Receipt
		frappe.db.set_value("Debt Ledger Entry", dle_name, {"paid_amount": 0.00, "outstanding_amount": 100.00, "status": "Pending"})
		receipt = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": c1.name,
				"payment_date": "2026-01-20 10:00:00",
				"mode_of_payment": "Cash",
				"payment_items": [{"debt_ledger_entry": dle_name, "amount": 100.00}],
			}
		).insert()
		receipt.submit()

		# 6. 0.01 unused Available Credit in Advance Ledger Entry blocks closure even with 0.00 debt
		adj = frappe.get_doc(
			{
				"doctype": "Payment Receipt Adjustment",
				"payment_receipt": receipt.name,
				"posting_date": "2026-01-20",
				"discrepancy_cause": "Subscriber Cash Delivery Difference",
				"actual_delivered_amount": 100.01,
				"reason": "Advance cent",
			}
		).insert()
		adj.submit()
		eval_adv = evaluate_contract_closure(c1.name, "2026-01-31")
		self.assertFalse(eval_adv["can_close"])
		self.assertEqual(eval_adv["conditions"]["advances"]["status"], "impediment")
		adj.cancel()

		# 5. Pending operational order blocks closure
		susp_order = frappe.get_doc(
			{
				"doctype": "Service Status Cycle",
				"name": f"SSC-CL-{self.tag}",
				"service_contract": c1.name,
				"contract_service": cs.name,
				"suspension_reason": "Subscriber Request",
				"suspension_order_date": "2026-01-20",
				"scheduled_suspension_date": "2026-02-02",
				"status": "Draft",
				"docstatus": 0,
			}
		)
		susp_order.db_insert()
		eval_ord = evaluate_contract_closure(c1.name, "2026-01-31")
		self.assertFalse(eval_ord["can_close"])
		self.assertEqual(eval_ord["conditions"]["operational_orders"]["status"], "impediment")
		frappe.db.delete("Service Status Cycle", {"name": susp_order.name})

		# 4. Unsettled refinancing blocks closure
		ref = frappe.get_doc(
			{
				"doctype": "Debt Refinancing",
				"service_contract": c1.name,
				"docstatus": 1,
				"status": "Active",
				"posting_date": "2026-01-20",
				"down_payment": 0,
				"installments": 1,
				"start_payment_date": "2026-02-01",
				"current_total_debt": 100,
				"new_financed_debt": 100,
				"monthly_installment_amount": 100,
				"amortization_schedule": [{"installment_number": 1, "due_date": "2026-02-01", "amount": 100}],
			}
		)
		ref.db_insert()
		eval_ref = evaluate_contract_closure(c1.name, "2026-01-31")
		self.assertFalse(eval_ref["can_close"])
		self.assertEqual(eval_ref["conditions"]["refinancings"]["status"], "impediment")
		frappe.db.delete("Debt Refinancing", {"name": ref.name})

		# Ambiguous history returns indeterminate and blocks closure
		frappe.db.set_value("Contract Service", cs.name, "has_ambiguous_history", 1)
		eval_indet = evaluate_contract_closure(c1.name, "2026-01-31")
		self.assertFalse(eval_indet["can_close"])
		self.assertEqual(eval_indet["conditions"]["services"]["status"], "indeterminate")
		frappe.db.set_value("Contract Service", cs.name, "has_ambiguous_history", 0)

		# Successful closure opens Premises for a new subscriber contract
		history = frappe.get_all("Contract Service History", filters={"parent": cs.name}, pluck="name", order_by="idx")
		res = close_contract(c1.name, "2026-01-31", "All settled and terminated")
		self.assertEqual(res["status"], "Closed")
		self.assertEqual(frappe.db.get_value("Service Contract", c1.name, "status"), "Closed")

		c_new = self._make_contract(sub2, prem, "2026-02-01", submit=True)
		self.assertEqual((c_new.docstatus, c_new.status), (1, "Active"))
		self.assertEqual(frappe.db.get_value("Service Contract", c1.name, ["status", "subscriber"]), ("Closed", sub1))
		self.assertEqual(frappe.db.get_value("Contract Service", cs.name, "service_contract"), c1.name)
		self.assertEqual(frappe.get_all(
			"Contract Service History", filters={"parent": cs.name}, pluck="name", order_by="idx",
		), history)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle_name, "service_contract"), c1.name)

	@unittest.skipUnless(
		os.environ.get("QOTA_TEST_SITE", "").startswith("contract-services-review-"),
		"The concurrent submit test commits synthetic records on a disposable review site.",
	)
	def test_concurrent_contract_submissions(self):
		self.stack.close()  # Both connections must observe real commits.
		premises = self._make_premises()
		first = self._make_contract(self._make_subscriber(), premises, submit=False)
		second = self._make_contract(self._make_subscriber(), premises, submit=False)
		frappe.db.commit()
		ready = Queue()
		start = Event()

		def submit_competing_draft():
			connect_local()
			try:
				draft = frappe.get_doc("Service Contract", second.name)
				ready.put(frappe.db.sql("SELECT CONNECTION_ID()")[0][0])
				if not start.wait(10):
					raise TimeoutError("First submit did not release the contender")
				draft.submit()
				frappe.db.commit()
			finally:
				frappe.db.rollback()
				frappe.destroy()

		with ThreadPoolExecutor(max_workers=1) as pool:
			attempt = pool.submit(submit_competing_draft)
			try:
				other = ready.get(timeout=10)
				self.assertNotEqual(other, frappe.db.sql("SELECT CONNECTION_ID()")[0][0])
				first.submit()
				start.set()
				deadline = monotonic() + 5
				while monotonic() < deadline:
					waiting = frappe.db.sql(
						"""SELECT COUNT(*) FROM information_schema.PROCESSLIST
						WHERE ID = %s AND COMMAND = 'Query' AND TIME_MS > 50
						AND UPPER(INFO) LIKE '%%FOR UPDATE%%'""", (other,)
					)[0][0]
					if waiting:
						break
					if attempt.done():
						attempt.result()
					sleep(0.02)
				self.assertTrue(waiting, "Second submit never waited on a locking read")
				frappe.db.commit()
				with self.assertRaisesRegex(frappe.ValidationError, first.name):
					attempt.result(timeout=10)
			finally:
				start.set()
				frappe.db.rollback()
		self.assertEqual(frappe.get_all("Service Contract", filters={
			"premises": premises, "docstatus": 1,
		}, pluck="name"), [first.name])
		self.assertEqual(frappe.db.get_value("Service Contract", second.name, "docstatus"), 0)

	def test_premises_subscriber_and_print_format_fnd16_fnd24_fnd17(self):
		# FND-16: same (block, house_number) allowed in different sector; same triple rejected; 573-2 allowed
		b, h = str(self._next_num()), f"{self._next_num()}-2"
		p1 = self._make_premises(sector="1", block=b, house=h)
		p2 = self._make_premises(sector="2", block=b, house=h)
		self.assertNotEqual(p1, p2)
		with self.assertRaises(frappe.ValidationError):
			self._make_premises(sector="1", block=b, house=h)

		# Sector immutability
		p1_doc = frappe.get_doc("Premises", p1)
		p1_doc.sector = "99"
		with self.assertRaises(frappe.ValidationError):
			p1_doc.save()

		# FND-24: normalized ID uniqueness & quick_entry disabled
		self.assertEqual(frappe.get_meta("Subscriber").quick_entry, 0)
		base_id = f"08011990{str(self._next_num())[-5:]}"
		self._make_subscriber(id_num=base_id)
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Subscriber",
					"subscriber_type": "Natural Person",
					"full_name": "Duplicate Zeroes",
					"id_type": "DNI",
					"id_number": "0000000000000",
					"birth_date": "1990-01-01",
					"gender": "Female",
				}
			).insert()
		dup_pass = f"AB-{self.tag}"
		self._make_subscriber(id_num=dup_pass)
		with self.assertRaises(frappe.ValidationError):
			self._make_subscriber(id_num=f"ab{self.tag.lower()}")

		# FND-17: Service Contract Print Format renders primary_phone & Contract Service table
		sub = self._make_subscriber()
		contract = self._make_contract(sub, p1, "2026-01-01")
		st = self._make_service_type("Water Print")
		cat = self._make_category(st, "Print Cat")
		cs = frappe.get_doc(
			{
				"doctype": "Contract Service",
				"service_contract": contract.name,
				"service_type": st,
				"service_category": cat,
				"billing_basis": "Flat Rate",
				"start_date": "2026-01-01",
			}
		).insert()
		activate_service(cs.name, "2026-01-01")
		html = frappe.get_print("Service Contract", contract.name, print_format="Service Contract")
		self.assertIn("+50499998888", html)
		self.assertIn(cs.name, html)

	def test_scn27_scn28_rbac_endpoints_and_sqli_protection(self):
		self.assertFalse(hasattr(sc_module, "update_contract_property"))
		sub = self._make_subscriber()
		prem = self._make_premises()
		contract = self._make_contract(sub, prem, "2026-01-01")
		st = self._make_service_type("Water Sec")
		cat = self._make_category(st, "Sec Cat")
		cs = frappe.get_doc(
			{
				"doctype": "Contract Service",
				"service_contract": contract.name,
				"service_type": st,
				"service_category": cat,
				"billing_basis": "Flat Rate",
				"start_date": "2026-01-01",
			}
		).insert()

		gov_mgr = self._make_user(["Governance Manager"])
		gov_usr = self._make_user(["Governance User"])
		auditor = self._make_user(["Auditor"])
		plain_usr = self._make_user([])

		# Guest and plain user rejected on all endpoints
		for user in ("Guest", plain_usr):
			frappe.set_user(user)
			with self.assertRaises(frappe.PermissionError):
				service_contract_query("Service Contract", "", "name", 0, 20, {})
			with self.assertRaises(frappe.PermissionError):
				service_contract_data([contract.name])
			with self.assertRaises(frappe.PermissionError):
				premises_search("Premises", "", "name", 0, 20, {})
			with self.assertRaises(frappe.PermissionError):
				close_contract(contract.name, "2026-01-31", "No auth")
			with self.assertRaises(frappe.PermissionError):
				record_policy_revision(st, "2026-02-01", 0, "Full Charge", 0, "No auth")

		# Auditor has read access but cannot mutate or close
		frappe.set_user(auditor)
		if frappe.has_permission("Service Contract", "read", doc=contract.name):
			self.assertTrue(service_contract_data([contract.name]))
			self.assertEqual(len(get_contract_services_overview(contract.name)), 1)
			self.assertIn("conditions", check_contract_closure_eligibility(contract.name, "2026-01-31"))
		else:
			with self.assertRaises(frappe.PermissionError):
				service_contract_data([contract.name])
			with self.assertRaises(frappe.PermissionError):
				get_contract_services_overview(contract.name)
		with self.assertRaises(frappe.PermissionError):
			close_contract(contract.name, "2026-01-31", "Auditor cannot close")
		with self.assertRaises(frappe.PermissionError):
			activate_service(cs.name, "2026-01-01")

		# Governance User can activate service, cannot terminate or close contract
		frappe.set_user(gov_usr)
		activate_service(cs.name, "2026-01-01")
		with self.assertRaises(frappe.PermissionError):
			terminate_service(cs.name, "2026-01-31", "Only manager")
		with self.assertRaises(frappe.PermissionError):
			close_contract(contract.name, "2026-01-31", "Only manager")

		# SQL injection payloads safely yield empty results
		frappe.set_user(gov_mgr)
		if frappe.has_permission("Service Contract", "read"):
			sqli_rows = service_contract_query("Service Contract", "' OR '1'='1' --", "name", 0, 20, {})
			self.assertEqual(list(sqli_rows), [])
		else:
			with self.assertRaises(frappe.PermissionError):
				service_contract_query("Service Contract", "", "name", 0, 20, {})
		sqli_prem = premises_search("Premises", "' UNION SELECT 1,2 --", "name", 0, 20, {})
		self.assertEqual(list(sqli_prem), [])

	def test_policy_history_and_future_effective_date(self):
		from qota.service_management.doctype.service_type.service_type import MissingPolicyRevision

		now = today()
		future = str(add_days(now, 7))
		later_future = str(add_days(now, 14))
		st = self._make_service_type("Scheduled policy", policy_effective_from=now)
		cat = self._make_category(st)
		current = get_effective_policy_revision(st, now)
		first = record_policy_revision(st, future, 0, "Full Charge", 0, "Scheduled")
		# Ordinary duplicate-start or earlier-than-future revisions are blocked
		with self.assertRaises(frappe.ValidationError):
			record_policy_revision(st, future, 0, "Proportional", 0, "Duplicate future")
		with self.assertRaises(frappe.ValidationError):
			record_policy_revision(st, str(add_days(now, 3)), 0, "Proportional", 0, "Inserted before future")
		# Controlled historical correction remains internal-only
		second = record_controlled_historical_policy_revision(st, future, 0, "Proportional", 0, "Controlled correction")
		historical = frappe.get_doc("Service Type Policy Revision", first.name)
		self.assertEqual(
			(historical.status, historical.superseded_by, historical.incomplete_period_policy, historical.change_reason),
			("Superseded", second.name, "Full Charge", "Scheduled"),
		)
		self.assertEqual(second.supersedes_revision, first.name)
		# Subsequent strictly ascending future revision succeeds
		third = record_policy_revision(st, later_future, 1, "Minimum Days Threshold", 10, "Later future policy")
		self.assertEqual(get_effective_policy_revision(st, future).name, second.name)
		self.assertEqual(get_effective_policy_revision(st, later_future).name, third.name)
		self.assertEqual(get_effective_policy_revision(st, now).name, current.name)
		for dt, name in (("Service Type", st), ("Service Category", cat)):
			self.assertEqual(frappe.db.get_value(dt, name, "allow_discounts"), 1)

		later = self._make_service_type("Future only", policy_effective_from=future)
		record_policy_revision(later, later_future, 0, "Proportional", 0, "Later change")
		with self.assertRaises(MissingPolicyRevision):
			get_effective_policy_revision(later, now)
		with patch("qota.service_management.doctype.service_category.service_category.today", return_value=now):
			with self.assertRaises(MissingPolicyRevision):
				self._make_category(later)
		self.assertEqual(frappe.db.get_value("Service Type", later, "incomplete_period_policy"), "Full Charge")

	def test_contract_submission_as_domain_users(self):
		subscriber = self._make_subscriber()
		for role in ("Governance Manager", "Governance User"):
			with self.subTest(role=role):
				frappe.set_user("Administrator")
				user = self._make_user([role])
				premises = self._make_premises()
				frappe.set_user(user)
				if not frappe.has_permission("Service Contract", "create"):
					with self.assertRaises(frappe.PermissionError):
						self._make_contract(subscriber, premises, submit=False)
					continue
				doc = self._make_contract(subscriber, premises, submit=False)
				if frappe.has_permission("Service Contract", "submit", doc=doc):
					doc.submit()
					self.assertEqual(doc.status, "Active")
				else:
					with self.assertRaises(frappe.PermissionError):
						doc.submit()

	def test_domain_actions_with_site_permissions(self):
		contract = self._make_contract(self._make_subscriber(), self._make_premises())
		st = self._make_service_type("Connection charge", requires_connection_charge=1)
		cs = frappe.get_doc({
			"doctype": "Contract Service", "service_contract": contract.name, "service_type": st,
			"service_category": self._make_category(st), "billing_basis": "Flat Rate",
			"start_date": contract.start_date,
		}).insert()
		for fn in (suspend_service, reconnect_service):
			self.assertNotIn(fn, frappe.whitelisted)
		for role in DOMAIN_ROLES:
			with self.subTest(role=role):
				frappe.set_user("Administrator")
				user = self._make_user([role])
				frappe.set_user(user)
				self.assertNotIn("System Manager", frappe.get_roles())
				if role.startswith("Treasury"):
					with self.assertRaises(frappe.PermissionError):
						get_policy_revisions(st)
				else:
					self.assertTrue(get_policy_revisions(st))
				if role == "Billing Manager":
					self._make_category(st)
				else:
					with self.assertRaises(frappe.PermissionError):
						self._make_category(st)
				if role == "Governance Manager":
					record_policy_revision(st, today(), 0, "Proportional", 0, "Domain revision")
				else:
					with self.assertRaises(frappe.PermissionError):
						record_policy_revision(st, today(), 0, "Proportional", 0, "Denied")
				if role.startswith("Governance"):
					with self.assertRaisesRegex(frappe.ValidationError, "connection charge"):
						activate_service(cs.name)
				else:
					with self.assertRaises(frappe.PermissionError):
						activate_service(cs.name)
		self.assertEqual(frappe.db.get_value("Contract Service", cs.name, "status"), "Pending Activation")

		frappe.set_user("Administrator")
		frappe.db.set_value("Service Type", st, "requires_connection_charge", 0)
		manager = self._make_user(["Governance Manager"])
		frappe.set_user(manager)
		activate_service(cs.name)
		frappe.set_user("Administrator")
		order = frappe.get_doc({
			"doctype": "Service Status Cycle",
			"service_contract": contract.name,
			"contract_service": cs.name,
			"suspension_reason": "Subscriber Request",
			"suspension_order_date": "2026-01-20",
			"scheduled_suspension_date": "2026-02-02",
		}).insert()
		frappe.set_user(manager)
		with self.assertRaisesRegex(frappe.ValidationError, order.name):
			terminate_service(cs.name, "2026-02-01", "Requested")
		frappe.set_user("Administrator")
		order.delete()
		frappe.set_user(manager)
		suspend_service(cs.name, "2026-02-01", "Subscriber Request")
		frappe.set_user("Administrator")
		self._make_submitted_bill(contract.name, 2026, "January", "2026-01-01", "2026-01-31")
		frappe.set_user(manager)
		with self.assertRaisesRegex(frappe.ValidationError, "Settlement"):
			terminate_service(cs.name, "2026-02-02", "Requested")
		self.assertEqual(frappe.db.get_value("Contract Service", cs.name, "status"), "Suspended")

	def test_migration_candidate_synthesis_ambiguity_and_idempotency(self):
		# Create isolated Service Category without service_type via db_insert to simulate 16.10.3 state
		base_cat = f"MigDom {self.tag}"
		frappe.get_doc({"doctype": "Service Category", "name": base_cat, "service_name": base_cat, "allow_discounts": 1}).db_insert()
		sub = self._make_subscriber()
		p_active = self._make_premises()
		p_closed = self._make_premises()
		p_ambig = self._make_premises()

		c_active = f"SC-MIG1-{self.tag}"
		c_closed = f"SC-MIG2-{self.tag}"
		c_ambig = f"SC-MIG3-{self.tag}"
		for cname, prem, docstatus, status, has_cist, end_d in (
			(c_active, p_active, 1, "Active", 1, None),
			(c_closed, p_closed, 2, "Active", 0, None),
			(c_ambig, p_ambig, 1, "Closed", 0, None),
		):
			frappe.get_doc(
				{
					"doctype": "Service Contract",
					"name": cname,
					"docstatus": docstatus,
					"status": status,
					"subscriber": sub,
					"premises": prem,
					"service_category": base_cat,
					"billing_basis": "Flat Rate",
					"start_date": "2026-01-01",
					"end_date": end_d,
					"has_cistern": has_cist,
				}
			).db_insert()

		# Executed suspension + reconnection on c_active, plus Cancelled suspension that must be ignored
		s_exec = frappe.get_doc(
			{
				"doctype": "Service Suspension",
				"name": f"SUS-E-{self.tag}",
				"service_contract": c_active,
				"docstatus": 1,
				"status": "Executed",
				"suspension_type": "Arrears",
				"posting_date": "2026-02-01 09:00:00",
				"effective_date": "2026-02-01",
				"executed_date": "2026-02-03",
			}
		)
		s_exec.db_insert()
		s_canc = frappe.get_doc(
			{
				"doctype": "Service Suspension",
				"name": f"SUS-C-{self.tag}",
				"service_contract": c_active,
				"docstatus": 2,
				"status": "Draft",
				"suspension_type": "Subscriber Request",
				"posting_date": "2026-03-01 09:00:00",
				"effective_date": "2026-03-01",
			}
		)
		s_canc.db_insert()
		r_exec = frappe.get_doc(
			{
				"doctype": "Service Reconnection",
				"name": f"REC-E-{self.tag}",
				"service_contract": c_active,
				"service_suspension": s_exec.name,
				"docstatus": 1,
				"status": "Executed",
				"execution_date": "2026-02-10",
			}
		)
		r_exec.db_insert()

		# Unmapped orthographic variants in Service Rate Additional Fee must abort with PatchError
		rate_name = f"SVT-MIG-{self.tag}"
		frappe.get_doc({"doctype": "Service Rate", "name": rate_name, "rate_name": rate_name, "service_category": base_cat, "billing_basis": "Flat Rate", "effective_from": "2026-01-01", "docstatus": 1}).db_insert()
		frappe.get_doc({"doctype": "Service Rate Additional Fee", "name": f"AF1-{self.tag}", "parent": rate_name, "parenttype": "Service Rate", "parentfield": "additional_fees", "description": "Recoleccion de Basura", "amount": 50}).db_insert()
		frappe.get_doc({"doctype": "Service Rate Additional Fee", "name": f"AF2-{self.tag}", "parent": rate_name, "parenttype": "Service Rate", "parentfield": "additional_fees", "description": "Recolección de basura", "amount": 60}).db_insert()

		with self.assertRaises(PatchError):
			contract_service_migration.execute(
				migration_profile={"primary_service_name": f"Water Mig {self.tag}"},
				contract_names=[c_active, c_closed, c_ambig],
			)

		profile = {
			"primary_service_name": f"Water Mig {self.tag}",
			"additional_fee_mapping": {
				"Recoleccion de Basura": f"Garbage Mig {self.tag}",
				"Recolección de basura": f"Garbage Mig {self.tag}",
			},
		}
		res1 = contract_service_migration.execute(
			migration_profile=profile,
			contract_names=[c_active, c_closed, c_ambig],
		)
		self.assertEqual(res1["contract_services_created"], 3)
		self.assertEqual(res1["normalized_cancelled_contracts"], 1)
		self.assertEqual(frappe.db.get_value("Service Contract", c_closed, "status"), "Cancelled")

		cs_active = frappe.get_doc("Contract Service", {"service_contract": c_active})
		self.assertEqual(cs_active.service_category, f"{base_cat} - With Cistern")
		self.assertEqual(cs_active.status, "Active")
		self.assertEqual(
			[h.event_type for h in cs_active.plan_history],
			["Activation", "Suspension", "Reconnection"],
		)
		self.assertEqual(cs_active.plan_history[1].effective_from, date(2026, 2, 3))
		self.assertEqual(cs_active.plan_history[2].effective_from, date(2026, 2, 10))

		cs_ambig = frappe.get_doc("Contract Service", {"service_contract": c_ambig})
		self.assertEqual(cs_ambig.has_ambiguous_history, 1)
		self.assertTrue(any(h.is_accredited == 0 for h in cs_ambig.plan_history))

		# Second run is strictly idempotent
		res2 = contract_service_migration.execute(
			migration_profile=profile,
			contract_names=[c_active, c_closed, c_ambig],
		)
		self.assertEqual(res2["contract_services_created"], 0)
		self.assertEqual(res2["skipped_existing"], 3)

	def test_terminate_service_correspondence_and_atomic_rollback(self):
		frappe.db.set_single_value("Billing Settings", "reading_window_days", 5)
		st = self._make_service_type("TermGuard", allowed_billing_modalities="Both")
		cat = self._make_category(st)
		sub = self._make_subscriber()
		c1 = self._make_contract(sub, self._make_premises())
		c2 = self._make_contract(sub, self._make_premises())
		cs = frappe.get_doc(
			{
				"doctype": "Contract Service",
				"service_contract": c1.name,
				"service_type": st,
				"service_category": cat,
				"billing_basis": "Metered",
				"start_date": "2026-01-01",
				"meter_id": f"MTR-TG-{self.tag}",
				"initial_reading": 10,
				"meter_max_reading": 1000,
			}
		).insert()
		activate_service(cs.name, "2026-01-01")
		cs.reload()

		with self.assertRaisesRegex(frappe.ValidationError, "does not belong to Service Contract"):
			terminate_service(
				cs.name,
				"2026-02-10",
				"Wrong contract check",
				final_reading=20,
				service_contract=c2.name,
			)
		with self.assertRaisesRegex(frappe.ValidationError, "does not belong to Service Contract"):
			terminate_service(
				cs.name,
				"2026-02-10",
				"Empty contract check",
				final_reading=20,
				service_contract="",
			)
		self.assertEqual(frappe.db.get_value("Contract Service", cs.name, "status"), "Active")
		self.assertEqual(
			frappe.db.count("Meter Reading", {"contract_service": cs.name, "reading_type": "Termination Final"}),
			0,
		)

		# Rollback integrity when closing meter reading fails validation
		frappe.db.savepoint("before_bad_termination_reading")
		with self.assertRaises(frappe.ValidationError):
			terminate_service(
				cs.name,
				"2026-02-10",
				"Invalid negative reading",
				final_reading=-5,
				service_contract=c1.name,
			)
		frappe.db.rollback(save_point="before_bad_termination_reading")
		self.assertEqual(frappe.db.get_value("Contract Service", cs.name, "status"), "Active")
		self.assertEqual(
			frappe.db.count("Contract Service History", {"parent": cs.name, "event_type": "Termination"}),
			0,
		)
		self.assertEqual(
			frappe.db.count("Meter Reading", {"contract_service": cs.name, "reading_type": "Termination Final"}),
			0,
		)

		# Valid termination with matching service_contract succeeds once and rejects replay
		res = terminate_service(
			cs.name,
			"2026-02-10",
			"Verified termination",
			final_reading=25,
			service_contract=c1.name,
		)
		self.assertEqual(res["status"], "Terminated")
		self.assertEqual(
			frappe.db.count("Meter Reading", {"contract_service": cs.name, "reading_type": "Termination Final", "docstatus": 1}),
			1,
		)
		self.assertEqual(
			frappe.db.count("Contract Service History", {"parent": cs.name, "event_type": "Termination"}),
			1,
		)
		with self.assertRaisesRegex(frappe.ValidationError, "already Terminated"):
			terminate_service(
				cs.name,
				"2026-02-11",
				"Duplicate termination",
				final_reading=30,
				service_contract=c1.name,
			)


def run_local_tests():
	connect_local()
	try:
		suite = (
			unittest.defaultTestLoader.loadTestsFromNames(sys.argv[1:], module=sys.modules[__name__])
			if len(sys.argv) > 1
			else unittest.defaultTestLoader.loadTestsFromTestCase(ContractsAndServicesDatabaseTests)
		)
		return unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()
	finally:
		frappe.db.rollback()
		frappe.destroy()


if __name__ == "__main__":
	raise SystemExit(0 if run_local_tests() else 1)

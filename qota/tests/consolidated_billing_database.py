"""Database integration and RBAC tests for consolidated billing."""

from contextlib import ExitStack
from datetime import date
import unittest
from unittest.mock import patch
import uuid

import frappe
from frappe.utils import add_days

from qota.billing.engine import evaluate_contract_gross_lines, execute_cycle_billing
from qota.billing.periods import BillingIssueError, ContractPeriodEvidence, billing_period
from qota.billing.doctype.billing_cycle.billing_cycle import (
	change_cycle_start_day,
	preview_cycle_start_day_change,
)
from qota.service_management.doctype.benefit_discount.benefit_discount import deactivate_benefit_discount
from qota.billing.doctype.service_rate.service_rate import end_individual_rate
from qota.billing.utils import (
	generate_bills_and_link_advances,
	get_monthly_billing_breakdown,
)
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	make_debt_ledger_entry,
	void_unsettled_debt_for_source,
)
from qota.service_management.doctype.contract_service.contract_service import terminate_service
from qota.service_management.doctype.contract_service.contract_service import (
	activate_service,
	change_service_plan,
	suspend_service,
)
from qota.service_management.doctype.service_type.service_type import record_controlled_historical_policy_revision


def _fake_today():
	return "2026-12-20"


class ConsolidatedBillingDatabaseTests(unittest.TestCase):
	def setUp(self):
		self.tag = uuid.uuid4().hex[:8].upper()
		self.seq = 0
		frappe.set_user("Administrator")
		frappe.db.rollback()
		self.reason = frappe.get_doc({
			"doctype": "Suspension Reason", "reason_name": f"Request {self.tag}", "enabled": 1,
		}).insert().name
		self.stack = ExitStack()
		self.stack.enter_context(patch.object(frappe.db, "commit", lambda: None))
		for module in (
			"qota.billing.doctype.billing_cycle.billing_cycle",
			"qota.billing.doctype.monthly_bill.monthly_bill",
		):
			self.stack.enter_context(patch(f"{module}.today", side_effect=_fake_today))

	def tearDown(self):
		self.stack.close()
		frappe.db.rollback()
		frappe.set_user("Administrator")

	def _next_num(self) -> int:
		self.seq += 1
		return self.seq

	def _isolate_cycle_timeline(self):
		if not frappe.local.site.startswith("test-"):
			self.skipTest("Billing Cycle timeline tests require a disposable test site.")
		frappe.db.set_value("Billing Cycle", {"docstatus": ["!=", 2]}, "docstatus", 2, update_modified=False)
		frappe.db.set_single_value("Billing Settings", {
			"cycle_start_day": 1, "reading_window_days": 5, "default_currency": "HNL",
			"company_name": "Billing Fixture", "water_service_label": "Water Fixture",
		})

	def _make_subscriber(self, name: str | None = None, birth_date: str | None = "1990-01-01", sub_type: str = "Natural Person"):
		idx = self._next_num()
		doc = frappe.get_doc(
			{
				"doctype": "Subscriber",
				"full_name": name or f"Sub {self.tag} {idx}",
				"subscriber_type": sub_type,
				"id_type": "Passport",
				"id_number": f"P3{self.tag}{idx:04d}",
				"birth_date": birth_date if sub_type == "Natural Person" else None,
				"gender": "Male",
				"primary_phone_region": "HN",
				"primary_phone": "99998888",
			}
		).insert()
		return doc.name

	def _make_premises(self):
		idx = self._next_num()
		n = 800000 + int(self.tag[:4], 16) + idx
		doc = frappe.get_doc(
			{
				"doctype": "Premises",
				"sector": str(n),
				"block": str(n + 1),
				"house_number": str(n + 2),
				"address_reference": "Synthetic premises for billing tests",
			}
		).insert()
		return doc.name

	def _make_contract(self, subscriber: str, premises: str, category: str, start_date: str = "2026-01-01"):
		doc = frappe.get_doc(
			{
				"doctype": "Service Contract",
				"subscriber": subscriber,
				"premises": premises,
				"service_category": category,
				"start_date": start_date,
			}
		).insert()
		doc.submit()
		return doc

	def _make_service_type(
		self,
		label: str,
		*,
		allow_discounts: int = 1,
		incomplete_policy: str = "Full Charge",
		threshold: int = 0,
		effective_from: str = "2026-01-01",
		modalities: str = "Both",
		requires_connection_charge: int = 0,
	):
		st = frappe.get_doc(
			{
				"doctype": "Service Type",
				"service_name": f"{label} {self.tag} {self._next_num()}",
				"is_active": 1,
				"allowed_billing_modalities": modalities,
				"allowed_reasons": [{"administrative_reason": self.reason}],
				"requires_connection_charge": requires_connection_charge,
				"allow_discounts": allow_discounts,
				"incomplete_period_policy": incomplete_policy,
				"incomplete_period_threshold_days": threshold,
				"policy_effective_from": effective_from,
			}
		).insert()
		return st.name

	def _make_category(self, label, *members):
		cat = frappe.get_doc(
			{
				"doctype": "Service Category",
				"service_name": f"{label} {self.tag} {self._next_num()}",
				"members": [{"service_type": service_type, "billing_basis": basis} for service_type, basis in members],
				"is_active": 1,
			}
		).insert()
		return cat.name

	def _make_service_rate(
		self,
		*,
		rate_scope: str = "Standard",
		service_type: str,
		service_category: str | None = None,
		contract_service: str | None = None,
		billing_basis: str = "Flat Rate",
		effective_from: str = "2026-01-01",
		flat_rate_price: float = 0.0,
		fixed_charge: float = 0.0,
		min_consumption: float = 0.0,
		metered_calculation_method: str = "Progressive Tiered",
		ranges: list[dict] | None = None,
		historical: bool = True,
	):
		doc = frappe.get_doc(
			{
				"doctype": "Service Rate",
				"rate_name": f"Rate {self.tag} {self._next_num()}",
				"rate_scope": rate_scope,
				"service_type": service_type,
				"service_category": service_category,
				"contract_service": contract_service,
				"billing_basis": billing_basis,
				"effective_from": effective_from,
				"flat_rate_price": flat_rate_price,
				"fixed_charge": fixed_charge,
				"min_consumption": min_consumption,
				"metered_calculation_method": metered_calculation_method,
				"ranges": ranges or [],
				"status": "Active",
			}
		)
		if historical:
			doc.flags.allow_historical_rate = True
		doc.insert()
		doc.submit()
		return doc

	def _get_service(self, contract_name, service_type):
		return frappe.get_doc("Contract Service", {"service_contract": contract_name, "service_type": service_type})

	def _make_user_with_role(self, role_name: str) -> str:
		email = f"billing_{role_name.lower().replace(' ', '_')}_{self.tag.lower()}@example.com"
		if not frappe.db.exists("User", email):
			user = frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": "Billing",
					"last_name": role_name,
					"enabled": 1,
					"user_type": "System User",
					"send_welcome_email": 0,
					"roles": [{"role": role_name}],
				}
			)
			user.flags.no_welcome_email = True
			user.insert(ignore_permissions=True)
		return email

	def _ensure_billing_year(self, year_num: int):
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

	def test_generated_bill_item_preserves_full_catalog_description(self):
		label = "Proportional monthly service with complete names in the bill"
		service_type = self._make_service_type(label, incomplete_policy="Proportional")
		category = self._make_category(label, (service_type, "Flat Rate"))
		self._make_service_rate(service_type=service_type, service_category=category, flat_rate_price=300)
		contract = self._make_contract(self._make_subscriber(), self._make_premises(), category, "2026-11-18")
		bill = frappe.get_doc({
			"doctype": "Monthly Bill",
			"service_contract": contract.name,
			"fiscal_year": self._ensure_billing_year(2026),
			"fiscal_month": "November",
			"start_date": "2026-11-01",
			"end_date": "2026-11-30",
			"posting_date": "2026-12-10",
		}).insert().submit().reload()
		self.assertEqual(bill.grand_total, 130)
		self.assertEqual(len(bill.items), 1)
		description = bill.items[0].description
		self.assertGreater(len(description), 140)
		self.assertIn(frappe.db.get_value("Service Type", service_type, "service_name"), description)
		self.assertIn(frappe.db.get_value("Service Category", category, "service_name"), description)
		self.assertEqual(
			frappe.db.get_value("Debt Ledger Entry", {"reference_doctype": "Monthly Bill", "reference_name": bill.name}, "amount"),
			130,
		)

	def test_01_dle_in_collections_invariants_and_status_sync(self):
		self.assertEqual(frappe.db.get_value("DocType", "Debt Ledger Entry", "module"), "Collections")
		sub = self._make_subscriber()
		prem = self._make_premises()
		st = self._make_service_type(f"ST-DLE-{self.tag}")
		cat = self._make_category("DLE", (st, "Flat Rate"))
		self._make_service_rate(service_type=st, service_category=cat, flat_rate_price=100, effective_from="2026-01-01")
		contract = self._make_contract(sub, prem, cat)
		cs = self._get_service(contract.name, st)
		ct = frappe.get_doc({
			"doctype": "Service Charge Type",
			"charge_name": f"Unauthorized Connection {self.tag}",
			"charge_code": f"UNAUTH_{self.tag}",
			"charge_category": "Fine",
			"is_active": 1,
		}).insert()
		cr = frappe.get_doc({
			"doctype": "Service Charge Rate",
			"charge_type": ct.name,
			"scope": "General",
			"effective_from": "2026-01-01",
			"amount": 250,
		}).insert()
		cr.submit()
		frappe.db.set_single_value("Billing Settings", "allow_fine_modification", 0)
		fine = frappe.get_doc(
			{
				"doctype": "Service Charge",
				"service_contract": contract.name,
				"contract_service": cs.name,
				"charge_type": ct.name,
				"amount": 250,
				"posting_date": "2026-11-05",
				"description": f"Test {self.tag}",
			}
		).insert()
		fine.submit()

		dle = frappe.get_doc(
			"Debt Ledger Entry",
			{"reference_doctype": "Service Charge", "reference_name": fine.name},
		)
		self.assertEqual(dle.amount, 250.0)
		self.assertEqual(dle.outstanding_amount, 250.0)
		self.assertEqual(dle.status, "Unpaid")

		# Reject direct manual edit & manual delete
		dle.paid_amount = 50
		with self.assertRaises(frappe.ValidationError):
			dle.save()
		dle.reload()
		with self.assertRaises(frappe.PermissionError):
			dle.delete()

		# Partial receipts follow the configured collections policy.
		frappe.db.set_single_value("Collections Settings", "allow_partial_payments", 1)
		receipt = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": contract.name,
				"payment_date": "2026-11-10",
				"mode_of_payment": "Cash",
				"payment_items": [
					{
						"payment_concept": "Service Fine",
						"debt_ledger_entry": dle.name,
						"amount": 100,
					}
				],
			}
		).insert()
		receipt.submit()
		dle.reload()
		self.assertEqual(dle.paid_amount, 100.0)
		self.assertEqual(dle.outstanding_amount, 150.0)
		self.assertEqual(dle.status, "Partially Paid")
		self.assertEqual(frappe.db.get_value("Service Charge", fine.name, "status"), "Partially Paid")

		# Cancelling fine with payment must block via void_unsettled_debt_for_source
		with self.assertRaises(frappe.ValidationError):
			void_unsettled_debt_for_source("Service Charge", fine.name)

	def test_02_cycle_lock_transition_and_reading_window_zero_guard(self):
		self._isolate_cycle_timeline()
		cycle = frappe.get_doc({
			"doctype": "Billing Cycle",
			"fiscal_year": self._ensure_billing_year(2026),
			"fiscal_month": "October",
			"billing_basis": "All",
			"start_date": "2026-10-01",
			"end_date": "2026-10-31",
			"posting_date": "2026-11-10",
		}).insert()
		with patch.object(frappe, "enqueue"):
			cycle.submit()
		cycle.db_set("status", "Completed")

		# Ensure ordinary edits cannot change the start day once a cycle exists.
		settings = frappe.get_single("Billing Settings")
		orig_day = settings.cycle_start_day
		settings.cycle_start_day = 2 if orig_day != 2 else 3
		with self.assertRaises(frappe.ValidationError):
			settings.save()
		settings.reload()

		# Check active Metered Contract Service blocks setting reading_window_days = 0
		sub = self._make_subscriber()
		prem = self._make_premises()
		st_m = self._make_service_type("WaterMeter", modalities="Both")
		cat_m = self._make_category("MeteredCat", (st_m, "Metered"))
		self._make_service_rate(service_type=st_m, service_category=cat_m, billing_basis="Metered", fixed_charge=100)
		contract = self._make_contract(sub, prem, cat_m, "2026-11-01")
		cs_m = self._get_service(contract.name, st_m)
		activate_service(cs_m.name, "2026-11-01", meter_id=f"M-{self.tag}")
		self.assertEqual(cs_m.reload().status, "Active")

		settings.reading_window_days = 0
		with self.assertRaises(frappe.ValidationError):
			settings.save()
		settings.reload()

		# Verify preview & controlled cycle start day change
		preview = preview_cycle_start_day_change(new_cycle_start_day=4, effective_date="2026-12-04")
		self.assertTrue(preview["transition_needed"])
		res = change_cycle_start_day(
			new_cycle_start_day=4,
			reason=f"Board resolution {self.tag}",
			effective_date="2026-12-04",
		)
		t_cycle_name = res["transition_cycle"]
		self.assertTrue(t_cycle_name)
		t_cycle = frappe.get_doc("Billing Cycle", t_cycle_name)
		self.assertEqual(t_cycle.is_transition_cycle, 1)
		self.assertEqual(t_cycle.applied_cycle_start_day, 4)
		self.assertEqual(str(t_cycle.start_date), "2026-11-01")
		self.assertEqual(str(t_cycle.end_date), "2026-12-03")
		self.assertEqual(str(t_cycle.reading_window_start), "2026-12-04")
		self.assertEqual(str(t_cycle.reading_window_end), "2026-12-08")
		self.assertEqual(str(t_cycle.earliest_billing_date), "2026-12-09")

		# Early periodic reading (before 2026-12-04) rejected
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Meter Reading",
					"contract_service": cs_m.name,
					"billing_cycle": t_cycle.name,
					"reading_type": "Periodic",
					"reading_date": "2026-12-03",
					"current_reading": 10,
				}
			).insert()

		# Early cycle submission before earliest_billing_date (2026-12-09) rejected
		with patch("qota.billing.doctype.billing_cycle.billing_cycle.today", return_value="2026-12-08"):
			with self.assertRaises(frappe.ValidationError):
				t_cycle.submit()

	def test_03_late_reading_replacement_and_a3_rollover(self):
		self._isolate_cycle_timeline()
		sub = self._make_subscriber()
		prem = self._make_premises()
		st = self._make_service_type("WaterR", modalities="Both")
		cat = self._make_category("MeteredR", (st, "Metered"))
		self._make_service_rate(
			service_type=st,
			service_category=cat,
			billing_basis="Metered",
			effective_from="2026-11-01",
			fixed_charge=100,
			min_consumption=10,
			metered_calculation_method="Progressive Tiered",
			ranges=[{"from_unit": 10, "to_unit": 0, "price_per_unit": 5}],
		)
		contract = self._make_contract(sub, prem, cat, "2026-11-01")
		cs = self._get_service(contract.name, st)
		activate_service(cs.name, "2026-11-01", meter_id=f"MR-{self.tag}",
			initial_reading=9950, meter_max_reading=10000)
		cs.reload()

		fy = self._ensure_billing_year(2026)
		cycle = frappe.get_doc(
			{
				"doctype": "Billing Cycle",
				"fiscal_year": fy,
				"fiscal_month": "November",
				"billing_basis": "All",
				"start_date": "2026-11-01",
				"end_date": "2026-11-30",
				"posting_date": "2026-12-10",
			}
		).insert()

		# 1. A3 rollover: 9950 -> 30 on max 10000 = 80 m3
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Meter Reading",
					"contract_service": cs.name,
					"reading_type": "Meter Replacement Final",
					"reading_date": "2026-11-15",
					"current_reading": 30,
				}
			).insert()

		rep_final = frappe.get_doc(
			{
				"doctype": "Meter Reading",
				"contract_service": cs.name,
				"reading_type": "Meter Replacement Final",
				"reading_date": "2026-11-15",
				"current_reading": 30,
				"is_rollover": 1,
				"exception_reason": "4-digit odometer rollover at replacement",
			}
		).insert()
		rep_final.submit()
		self.assertEqual(rep_final.consumption, 80.0)

		# 2. Meter Replacement Initial on new meter starts at 12 (0 m3 consumption accrued)
		rep_init = frappe.get_doc(
			{
				"doctype": "Meter Reading",
				"contract_service": cs.name,
				"reading_type": "Meter Replacement Initial",
				"meter_id": f"MR2-{self.tag}",
				"reading_date": "2026-11-15",
				"current_reading": 12,
			}
		).insert()
		rep_init.submit()
		self.assertEqual(rep_init.consumption, 0.0)

		# 3. Late periodic reading (2026-12-08 > window end 2026-12-05) without reason fails, with reason succeeds
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Meter Reading",
					"contract_service": cs.name,
					"billing_cycle": cycle.name,
					"reading_type": "Periodic",
					"reading_date": "2026-12-08",
					"current_reading": 22,
				}
			).insert()

		late_read = frappe.get_doc(
			{
				"doctype": "Meter Reading",
				"contract_service": cs.name,
				"billing_cycle": cycle.name,
				"reading_type": "Periodic",
				"reading_date": "2026-12-08",
				"current_reading": 22,
				"exception_reason": "Gate locked during ordinary reading window",
			}
		).insert()
		late_read.submit()
		self.assertEqual(late_read.is_late_reading, 1)
		self.assertEqual(late_read.consumption, 10.0)

		# Bill for November: total consumption = 80 + 0 + 10 = 90 m3 -> excess (90-10)*5 = 400 + 100 = 500
		with patch("qota.billing.doctype.monthly_bill.monthly_bill.today", return_value="2026-12-10"):
			bill = frappe.get_doc(
				{
					"doctype": "Monthly Bill",
					"service_contract": contract.name,
					"billing_cycle": cycle.name,
					"fiscal_year": fy,
					"fiscal_month": "November",
					"start_date": "2026-11-01",
					"end_date": "2026-11-30",
					"posting_date": "2026-12-10",
				}
			).insert()
			bill.submit()
		self.assertEqual(bill.grand_total, 500.0)

		import json
		from qota.service_management.doctype.service_type.service_type import (
			get_effective_policy_revision, record_policy_revision,
		)
		bill.reload()
		revision = get_effective_policy_revision(st, "2026-11-15")
		self.assertEqual(bill.items[0].policy_revision, revision.name)
		audit = json.loads(bill.billing_details_json)
		self.assertEqual(audit["items"][0]["policy_revision"], revision.name)
		self.assertEqual(audit["meter_readings_by_service"][cs.name], [rep_final.name, rep_init.name, late_read.name])
		self.assertEqual((bill.items[0].contract_service, bill.items[0].meter_reading), (cs.name, late_read.name))
		self.assertTrue(frappe.db.exists("Service Rate", bill.items[0].service_rate))
		with self.assertRaisesRegex(frappe.ValidationError, bill.name):
			record_policy_revision(st, "2026-11-15", 0, "Full Charge", 0, "Already billed")
		with self.assertRaises(frappe.PermissionError):
			frappe.is_whitelisted(record_controlled_historical_policy_revision)
		replacement = record_controlled_historical_policy_revision(st, str(revision.effective_from), 0, "Proportional", 0, "Historical correction")
		self.assertEqual(replacement.supersedes_revision, revision.name)
		bill.reload()
		self.assertEqual((bill.items[0].policy_revision, bill.grand_total), (revision.name, 500.0))

		# Cancelling a billed reading is blocked
		with self.assertRaises(frappe.ValidationError):
			late_read.cancel()

	def test_historical_ambiguity_only_blocks_overlapping_billing_periods(self):
		service_type = self._make_service_type("Legacy service")
		category = self._make_category("Legacy category", (service_type, "Flat Rate"))
		rate = self._make_service_rate(service_type=service_type, service_category=category, flat_rate_price=125)
		contract = self._make_contract(self._make_subscriber(), self._make_premises(), category)
		service = self._get_service(contract.name, service_type)
		service.has_ambiguous_history = 1
		service.ambiguity_notes = "Legacy category change has no effective date."
		service.plan_history[-1].effective_to = date(2026, 2, 28)
		next_sequence = service.plan_history[-1].sequence_no + 1
		service.append("plan_history", {
			"sequence_no": next_sequence, "event_type": "Historical Ambiguity", "operational_status": "Unknown",
			"is_accredited": 0, "effective_to": date(2026, 2, 28),
		})
		service.append("plan_history", {
			"sequence_no": next_sequence + 1, "event_type": "State Verification", "operational_status": "Active",
			"is_accredited": 1, "effective_from": date(2026, 3, 1),
			"service_category": category, "billing_basis": "Flat Rate",
		})
		service.flags._lifecycle_operation = True
		service.save()

		old = (date(2026, 2, 1), date(2026, 2, 28))
		current = (date(2026, 3, 1), date(2026, 3, 31))
		evidence = ContractPeriodEvidence(contract.name)
		self.assertTrue(evidence.classify(billing_period(*old)).get("issue"))
		self.assertFalse(evidence.classify(billing_period(*current)).get("issue"))
		with self.assertRaises(BillingIssueError):
			evaluate_contract_gross_lines(contract, None, *old, False, None)
		lines, days = evaluate_contract_gross_lines(contract, None, *current, False, None)
		self.assertEqual(days, 31)
		self.assertEqual(len(lines), 1)
		self.assertEqual(lines[0]["service_rate"], rate.name)
		suspend_service(service.name, "2026-04-01", "Administrative", administrative_reason=self.reason)
		service.reload()
		self.assertEqual(service.status, "Suspended")
		self.assertEqual(service.plan_history[-2].effective_to, date(2026, 3, 31))
		self.assertEqual(service.plan_history[-3].effective_to, date(2026, 2, 28))
		self.assertEqual(service.has_ambiguous_history, 1)

	def test_diagnostics_persist_only_on_writable_drafts(self):
		self._isolate_cycle_timeline()
		cycle = frappe.get_doc({
			"doctype": "Billing Cycle", "fiscal_year": self._ensure_billing_year(2026),
			"fiscal_month": "October", "billing_basis": "All", "start_date": "2026-10-01",
			"end_date": "2026-10-31", "posting_date": "2026-11-10",
		}).insert()
		auditor = self._make_user_with_role("Auditor")
		writer = self._make_user_with_role("Billing Manager")
		def simulate(*args, **kwargs):
			return {"issues": [{"issue_code": "MISSING_READING", "reason": "Meter reading required"}]}

		with patch("qota.billing.engine.execute_cycle_billing", side_effect=simulate):
			frappe.set_user("Guest")
			with self.assertRaises(frappe.PermissionError):
				cycle.get_billing_diagnostics()
			frappe.set_user(auditor)
			cycle.get_billing_diagnostics()
			self.assertEqual(len(cycle.issues), 1)
			self.assertFalse(cycle.reload().issues)
			frappe.set_user(writer)
			cycle.get_billing_diagnostics()
			self.assertEqual(len(cycle.reload().issues), 1)
			frappe.set_user("Administrator")
			with patch.object(frappe, "enqueue"):
				cycle.submit()
			prior = [row.name for row in cycle.reload().issues]
			for user in (writer, auditor):
				frappe.set_user(user)
				cycle.get_billing_diagnostics()
				self.assertEqual([row.name for row in cycle.reload().issues], prior)

	def test_full_suspension_is_not_a_cycle_issue(self):
		service_type = self._make_service_type("Seasonal")
		category = self._make_category("Seasonal", (service_type, "Flat Rate"))
		self._make_service_rate(service_type=service_type, service_category=category, flat_rate_price=125)
		contract = self._make_contract(self._make_subscriber(), self._make_premises(), category)
		service = self._get_service(contract.name, service_type)
		suspend_service(service.name, "2026-02-01", "Administrative", administrative_reason=self.reason)
		cycle = frappe.get_doc({
			"doctype": "Billing Cycle", "start_date": "2026-02-01", "end_date": "2026-02-28",
			"fiscal_month": "February", "billing_basis": "All",
		})
		result = execute_cycle_billing(cycle, is_dry_run=True)
		self.assertFalse(any(issue["service_contract"] == contract.name for issue in result["issues"]))
		self.assertFalse(frappe.db.exists("Monthly Bill", {"service_contract": contract.name}))
		cycle.docstatus = 1
		with patch.object(cycle, "save", side_effect=AssertionError("Submitted simulation persisted")):
			cycle.replace_cycle_issues([], is_dry_run=True)

	def test_04_service_rate_priority_ascending_block_and_a1_a2_cycle_execution(self):
		self._isolate_cycle_timeline()
		# Isolate synthetic Discount Rules inside this rolled-back test transaction
		frappe.db.sql("UPDATE `tabDiscount Rule` SET is_active = 0")
		# Setup Subscriber with 2 contracts competing for max_discounts_per_subscriber = 1 (A2)
		sub = self._make_subscriber(birth_date="1950-01-01")
		prem1 = self._make_premises()
		prem2 = self._make_premises()

		st_water = self._make_service_type(
			"WaterA1",
			allow_discounts=1,
			incomplete_policy="Minimum Days Threshold",
			threshold=10,
			effective_from="2026-11-01",
		)
		cat_water = self._make_category("DomA1", (st_water, "Flat Rate"))
		# Controlled policy revision mid-November (Nov 16 -> Prorate)
		record_controlled_historical_policy_revision(
			st_water,
			effective_from="2026-11-16",
			allow_discounts=1,
			incomplete_period_policy="Proportional",
			incomplete_period_threshold_days=0,
			change_reason="Mid-month policy transition test",
		)

		st_sewer = self._make_service_type("SewerA1", allow_discounts=0, incomplete_policy="Full Charge")
		cat_mixed = self._make_category("MixedA1", (st_water, "Metered"), (st_sewer, "Flat Rate"))

		self._make_service_rate(
			service_type=st_water,
			service_category=cat_water,
			billing_basis="Flat Rate",
			effective_from="2026-11-01",
			flat_rate_price=300,
		)
		# Verify ordinary non-ascending Service Rate rejected
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Service Rate",
					"rate_name": f"BadAsc {self.tag}",
					"rate_scope": "Standard",
					"service_type": st_water,
					"service_category": cat_water,
					"billing_basis": "Flat Rate",
					"effective_from": "2026-11-01",
					"flat_rate_price": 250,
				}
			).insert()

		self._make_service_rate(
			service_type=st_sewer,
			service_category=cat_mixed,
			billing_basis="Flat Rate",
			effective_from="2026-11-01",
			flat_rate_price=80,
		)

		c1 = self._make_contract(sub, prem1, cat_water, "2026-11-01")
		cs1 = self._get_service(c1.name, st_water)
		# Individual rate overrides Standard rate on c1 -> L 360.00
		indiv_rate = self._make_service_rate(
			rate_scope="Individual",
			service_type=st_water,
			contract_service=cs1.name,
			billing_basis="Flat Rate",
			effective_from="2026-11-01",
			flat_rate_price=360,
		)
		metered_rate = dict(
			service_type=st_water,
			billing_basis="Metered",
			effective_from="2026-11-01",
			fixed_charge=100,
			min_consumption=10,
			metered_calculation_method="Block Reached",
			ranges=[{"from_unit": 10, "to_unit": 20, "price_per_unit": 5}, {"from_unit": 20, "to_unit": 0, "price_per_unit": 12}],
		)
		# Standard tariff modalities can coexist for the same category and type.
		self._make_service_rate(service_category=cat_water, **metered_rate)
		self._make_service_rate(service_category=cat_mixed, **metered_rate)

		# The second contract has non-discountable sewer and metered water without a reading yet.
		c2 = self._make_contract(sub, prem2, cat_mixed, "2026-11-01")
		cs2_m = self._get_service(c2.name, st_water)
		activate_service(cs2_m.name, "2026-11-01", meter_id=f"MA2-{self.tag}")
		cs2_m.reload()

		# General Fixed Amount L 50 discount rule
		frappe.get_doc(
			{
				"doctype": "Discount Rule",
				"discount_name": f"Gen50-{self.tag}",
				"application_scope": "General",
				"condition_type": "All Subscribers",
				"discount_type": "Fixed Amount",
				"fixed_amount": 50,
				"is_active": 1,
			}
		).insert()

		# Unrelated subscriber billed cleanly even while C2 lacks reading
		sub_other = self._make_subscriber(birth_date="1990-01-01")
		prem_other = self._make_premises()
		# With service beginning November 10, the first six days use the threshold
		# policy and the last fifteen use proportional billing.
		c_other = self._make_contract(sub_other, prem_other, cat_water, "2026-11-10")

		fy = self._ensure_billing_year(2026)
		cycle = frappe.get_doc(
			{
				"doctype": "Billing Cycle",
				"fiscal_year": fy,
				"fiscal_month": "November",
				"billing_basis": "All",
				"start_date": "2026-11-01",
				"end_date": "2026-11-30",
				"posting_date": "2026-12-10",
			}
		).insert()

		with patch("qota.billing.engine.frappe.new_doc", wraps=frappe.new_doc):
			out = cycle.run_billing_engine(is_dry_run=False, only_pending=False)

		# c_other billed; c1 & c2 held Pending due to cs2_m missing reading!
		self.assertTrue(out["pending_count"] >= 2)
		self.assertTrue(frappe.db.exists("Monthly Bill", {"service_contract": c_other.name, "billing_cycle": cycle.name, "docstatus": 1}))
		self.assertFalse(frappe.db.exists("Monthly Bill", {"service_contract": c1.name, "billing_cycle": cycle.name, "docstatus": 1}))
		bill_other = frappe.get_doc("Monthly Bill", {"service_contract": c_other.name, "billing_cycle": cycle.name})
		self.assertAlmostEqual(bill_other.gross_services_total, 235.71, places=2)
		self.assertAlmostEqual(bill_other.general_fixed_discount_amount, 50.0, places=2)
		self.assertAlmostEqual(bill_other.grand_total, 185.71, places=2)

		# Now enter late Meter Reading for cs2_m (25 m3 -> Block Reached: (25-10)*12 = 180 + 100 fixed = 280 + 80 sewer = 360 == c1 total net 360 -> tie-breaker c1.name < c2.name wins!)
		late_r = frappe.get_doc(
			{
				"doctype": "Meter Reading",
				"contract_service": cs2_m.name,
				"billing_cycle": cycle.name,
				"reading_type": "Periodic",
				"reading_date": "2026-12-08",
				"current_reading": 25,
				"exception_reason": "Resolved late meter access",
			}
		).insert()
		late_r.submit()

		cycle.docstatus = 1
		cycle.db_update()
		with patch("qota.billing.doctype.billing_cycle.billing_cycle.today", return_value="2026-12-15"):
			with patch("qota.billing.doctype.monthly_bill.monthly_bill.today", return_value="2026-12-15"):
				res_pending = cycle._run_locked_execution(only_pending=True)

		b1 = frappe.get_doc("Monthly Bill", {"service_contract": c1.name, "billing_cycle": cycle.name})
		b2 = frappe.get_doc("Monthly Bill", {"service_contract": c2.name, "billing_cycle": cycle.name})
		# Both have applicable_eligible_base 360; c1 has higher discount or wins tie-break (310 vs 360)
		self.assertEqual(b1.grand_total, 310.0)
		self.assertEqual(b2.grand_total, 360.0)
		self.assertEqual(res_pending["count"], 2)
		self.assertEqual(frappe.db.count("Monthly Bill", {
			"billing_cycle": cycle.name, "docstatus": 1,
			"service_contract": ["in", [c1.name, c2.name, c_other.name]],
		}), 3)
		cycle.reload()
		synthetic_issues = [
			i for i in (cycle.issues or []) if i.service_contract in (c1.name, c2.name, c_other.name)
		]
		self.assertEqual(synthetic_issues, [])

		# End Individual Rate cleanly on future date after billed Nov 30
		end_res = end_individual_rate(indiv_rate.name, "2026-12-15", "End individual agreement")
		self.assertEqual(end_res["effective_to"], "2026-12-15")
		with self.assertRaises(frappe.ValidationError):
			end_individual_rate(indiv_rate.name, "2026-11-15", "Cannot truncate already billed period")

	def test_05_rbac_9_roles_and_whitelists(self):
		auditor = self._make_user_with_role("Auditor")
		billing_user = self._make_user_with_role("Billing User")

		frappe.set_user(auditor)
		self.assertTrue(frappe.has_permission("Debt Ledger Entry", "read"))
		self.assertFalse(frappe.has_permission("Debt Ledger Entry", "create"))
		self.assertFalse(frappe.has_permission("Monthly Bill", "create"))
		with self.assertRaises(frappe.PermissionError):
			change_cycle_start_day(5, "Unauthorized")
		with self.assertRaises(frappe.PermissionError):
			generate_bills_and_link_advances([])

		frappe.set_user(billing_user)
		self.assertTrue(frappe.has_permission("Meter Reading", "create"))
		self.assertTrue(frappe.has_permission("Monthly Bill", "submit"))
		with self.assertRaises(frappe.PermissionError):
			change_cycle_start_day(5, "Only manager")

	def test_priority_directions_ties_and_sequential_billing(self):
		from qota.billing.engine import build_contract_bill_payload
		# November is deliberately later than the synthetic tariff start and has no prior service days.
		start, end = "2026-11-01", "2026-11-30"
		subscriber = self._make_subscriber()
		type_e = self._make_service_type("Eligible")
		type_n = self._make_service_type("Ineligible", allow_discounts=0)
		contracts = []
		from qota.service_management.doctype.service_charge_type.service_charge_type import get_native_charge_type

		type_delayed = self._make_service_type("Delayed eligible", requires_connection_charge=1)
		frappe.get_doc({
			"doctype": "Service Charge Rate", "charge_type": get_native_charge_type("Connection"),
			"scope": "Service Type", "service_type": type_delayed, "effective_from": "2026-01-01", "amount": 0,
		}).insert().submit()
		for label, contract_start, eligible, ineligible in (
			("A", start, 30, 170), ("B", start, 80, 0),
			("C", "2026-10-30", 100, 0), ("D", start, 100, 0), ("E", start, 100, 0),
		):
			eligible_type = type_delayed if label == "C" else type_e
			prices = {eligible_type: eligible}
			if ineligible:
				prices[type_n] = ineligible
			category = self._make_category(label, *((st, "Flat Rate") for st in prices))
			for st, price in prices.items():
				self._make_service_rate(service_type=st, service_category=category, flat_rate_price=price)
			contract = self._make_contract(subscriber, self._make_premises(), category, contract_start)
			contracts.append(contract.name)
			if label == "C":
				service = self._get_service(contract.name, eligible_type)
				frappe.get_doc({
					"doctype": "Connection Bill", "service_contract": contract.name,
					"contract_service": service.name, "posting_date": start,
				}).insert().submit()
				activate_service(service.name, start)
		def add_rule(label, fixed):
			return frappe.get_doc(dict(doctype="Discount Rule", discount_name=f"{label}-{self.tag}",
			                           condition_type="All Subscribers", application_scope="General", is_active=1,
			                           discount_type="Fixed Amount" if fixed else "Percentage",
			                           fixed_amount=fixed, discount_percentage=0 if fixed else 10)).insert().name
		rule = add_rule("Fixed", 5)
		def setting(field, value):
			frappe.db.set_single_value("Billing Settings", field, value)
			frappe.clear_document_cache("Billing Settings", "Billing Settings")
		setting("max_discounts_per_subscriber", 3)
		setting("max_discounts_per_connection", 1)
		a,b,c,d,e = contracts
		tied = min(d,e)
		for priority, expected in (("Highest", {a,c,tied}), ("Lowest", {b,c,tied})):
			setting("contract_discount_selection_priority", priority)
			# Repeat with the opposite creation order of actual submitted bills.
			for order in (contracts, list(reversed(contracts))):
				frappe.db.savepoint("before_awards")
				winners = set()
				for name in order:
					with patch("qota.billing.doctype.monthly_bill.monthly_bill.today", return_value="2026-12-10"):
						doc = frappe.get_doc(dict(doctype="Monthly Bill", service_contract=name, fiscal_month="November",
						                          fiscal_year=self._ensure_billing_year(2026), start_date=start, end_date=end,
						                          posting_date="2026-11-25")).insert()
						doc.submit()
					if doc.general_fixed_discount_amount:
						winners.add(name)
				self.assertEqual(winners, expected)
				frappe.db.rollback(save_point="before_awards")
		# Without a general fixed rule the ineligible 170 no longer contributes to A2.
		frappe.db.set_value("Discount Rule", rule, "is_active", 0)
		add_rule("Pct", 0)
		setting("contract_discount_selection_priority", "Highest")
		for name, base in zip(contracts, (30,80,100,100,100)):
			out = build_contract_bill_payload(name, start, end)
			self.assertEqual(out["general_eligible_base"], base)
			self.assertEqual(bool(out["general_pct_discount_amount"]), name in {c,d,e})

	def test_origin_settlements_installments_and_monetary_precision(self):
		from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
		from qota.billing.engine import compute_discount_totals
		from decimal import Decimal
		st = self._make_service_type("Origin")
		cat = self._make_category("Origin", (st, "Flat Rate"))
		self._make_service_rate(service_type=st, service_category=cat, flat_rate_price=100, effective_from="2026-01-01")
		contract = self._make_contract(self._make_subscriber(), self._make_premises(), cat)
		other = self._make_contract(self._make_subscriber(), self._make_premises(), cat)
		cs = self._get_service(contract.name, st)
		ct = frappe.get_doc({
			"doctype": "Service Charge Type",
			"charge_name": f"Origin Fine {self.tag}",
			"charge_code": f"ORGFINE_{self.tag}",
			"charge_category": "Fine",
			"is_active": 1,
		}).insert()
		cr = frappe.get_doc({
			"doctype": "Service Charge Rate",
			"charge_type": ct.name,
			"scope": "General",
			"effective_from": "2026-01-01",
			"amount": 100,
		}).insert()
		cr.submit()
		frappe.db.set_single_value("Billing Settings", "allow_fine_modification", 1)
		def fine(amount):
			doc = frappe.get_doc(dict(doctype="Service Charge", service_contract=contract.name,
			                          contract_service=cs.name, charge_type=ct.name,
			                          amount=amount, modification_reason="Precision test",
			                          posting_date=today(), description="Precision test")).insert()
			doc.submit()
			return doc
		from frappe.utils import today
		doc = fine(100)
		for origin_contract, kind, amount, error in (
			(other.name, "Service Fine", 100, "same contract"),
			(contract.name, "Service Fine", 99, "source amount"),
			(contract.name, "Connection Fee", 100, "Invalid source"),
			(contract.name, "Service Fine", 100, "already exists"),
		):
			with self.subTest(kind=kind, error=error), self.assertRaisesRegex(frappe.ValidationError, error):
				make_debt_ledger_entry(
					origin_contract, kind, amount, doc.doctype, doc.name, skip_duplicate_check=True
				)
		debt = frappe.get_doc("Debt Ledger Entry", {"reference_doctype":doc.doctype, "reference_name":doc.name})
		for field in ("paid_amount","advance_applied_amount","refinanced_amount","waived_amount","adjustment_credit_amount"):
			debt.reload()
			debt.flags._authorized_ledger_write = True
			debt.set(field, -0.001)
			with self.assertRaises(frappe.ValidationError):
				debt.save()
		debt.reload()
		debt.flags._authorized_ledger_write = True
		debt.paid_amount, debt.waived_amount = 99, 1.01
		with self.assertRaises(frappe.ValidationError):
			debt.save()
		debt.reload()
		self.assertEqual(debt.outstanding_amount, 100)
		debt.flags._authorized_ledger_write = False
		debt.description = "Ordinary edit"
		with self.assertRaises(frappe.ValidationError):
			debt.save()
		ref = frappe.get_doc(dict(doctype="Debt Refinancing", service_contract=contract.name, posting_date=today(),
		                          down_payment=0, installments=3, start_payment_date="2026-12-01",
		                          settled_debts=[{"debt_ledger_entry": debt.name}])).insert()
		ref.submit()
		from qota.collections.doctype.debt_refinancing.debt_refinancing import generate_due_installments
		generate_due_installments(as_of_date="2027-03-01", refinancing_name=ref.name)
		installments = frappe.get_all("Debt Ledger Entry", filters={"reference_doctype":ref.doctype,
		                              "reference_name":ref.name}, fields=["amount","due_date"], order_by="due_date")
		self.assertEqual([i.amount for i in installments], [33.33,33.33,33.34])
		with self.assertRaises(frappe.ValidationError):
			make_debt_ledger_entry(contract.name, "Refinancing Installment", 33.33, ref.doctype, ref.name,
			                       reference_date=str(installments[0].due_date),skip_duplicate_check=True)
		for code, expected in (("HNL","1.24"),("KWD","1.235"),("JPY","1")):
			frappe.db.set_single_value("Billing Settings", "default_currency", code)
			quantum, precision = get_currency_quantum()
			out = compute_discount_totals([dict(gross_amount=Decimal("1.2354"))], [], quantum)
			self.assertEqual(Decimal(str(out["grand_total"])), Decimal(expected))
			# The same amount goes through the source controller and is read back from the ledger.
			origin = fine(out["grand_total"])
			self.assertEqual(Decimal(str(frappe.db.get_value("Debt Ledger Entry",
			                 {"reference_doctype":origin.doctype,"reference_name":origin.name},"amount"))), Decimal(expected))


	def test_annual_projection_preserves_currency_precision(self):
		from qota.billing.utils import get_annual_payment_projection

		st = self._make_service_type("Annual")
		cat = self._make_category("Annual", (st, "Flat Rate"))
		self._make_service_rate(service_type=st, service_category=cat, flat_rate_price=1.231)
		contract = self._make_contract(self._make_subscriber(), self._make_premises(), cat)
		year = self._ensure_billing_year(2026)
		frappe.db.set_single_value("Billing Settings", "default_currency", "KWD")
		with patch("qota.billing.engine.build_contract_bill_payload", return_value={"grand_total": 1.231}):
			projection = get_annual_payment_projection(contract.name, year)
			self.assertEqual(len(projection["periods"]), 12)
			self.assertEqual(projection["annual_total"], 14.772)
			self.assertEqual(projection["currency_precision"], 3)
			with patch.dict(frappe.local.form_dict, year=year), patch.object(
				frappe.local, "request", frappe._dict(method="GET"), create=True
			):
				for template, expected in (
					("annual_payment_breakdown", "14.772"),
					("annual_coupon_book", "1.231"),
				):
					html = frappe.render_template(
						f"qota/billing/print_format/{template}/{template}.html", {"doc": contract}
					)
					self.assertIn("KWD", html)
					self.assertIn(expected, html)

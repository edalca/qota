"""Focused unit checks for period evidence and historical tariff repricing."""

import json
import unittest
from datetime import date
from decimal import Decimal
from unittest.mock import Mock, patch

import frappe
from qota.billing.doctype.billing_cycle.billing_cycle import billing_periods_between

from qota.billing.historical_pricing import calculate_retroactive_bill, get_historical_discount_rules
from qota.billing.periods import (
	BILLED,
	EXCLUDED,
	PENDING,
	RESOLVED_WITHOUT_CHARGE,
	BillingIssueError,
	ContractPeriodEvidence,
	billing_period,
)


class Record(frappe._dict):
	def as_dict(self):
		return dict(self)


class Bill(Record):
	@property
	def items(self):
		return self["items"]


class ContractPeriodResolutionTests(unittest.TestCase):
	def setUp(self):
		self.db = Mock()
		self.db.exists.return_value = False
		self.db.sql.return_value = []
		self.start = date(2026, 1, 1)
		self.end = date(2026, 1, 31)
		self.period = billing_period(self.start, self.end, cycle="JAN", year="2026", month="January")
		for module in ("periods", "engine", "historical_pricing"):
			self.enterContext(patch(f"qota.billing.{module}._", side_effect=lambda message: message))
		self.enterContext(patch.object(frappe, "db", self.db))

	def test_approved_exclusion_is_used_without_loading_service_history(self):
		self.db.exists.return_value = True
		self.db.sql.return_value = [Record(name="BR", billing_cycle="JAN", fiscal_year="2026", fiscal_month="January")]
		with patch.object(frappe, "get_doc") as load_doc:
			result = ContractPeriodEvidence("SC", bills=[]).classify(self.period)
		self.assertEqual(result, {"state": EXCLUDED, "regularization": "BR"})
		load_doc.assert_not_called()
		query = self.db.sql.call_args.args[0]
		self.assertIn("item.result = 'Processed'", query)
		self.assertNotIn("regularization.status", query)

	def test_only_a_single_submitted_covering_bill_resolves_the_period(self):
		full_bill = Record(name="MB", docstatus=1, billing_cycle=None, fiscal_year="2026", fiscal_month="January",
			start_date=self.start, end_date=self.end)
		partial_bill = Record(full_bill, name="Partial", end_date=date(2026, 1, 14))
		cancelled = Record(full_bill, name="Cancelled", docstatus=2)
		self.assertEqual(ContractPeriodEvidence("SC", bills=[partial_bill, cancelled]).classify(
			self.period, existing_only=True,
		)["state"], PENDING)
		self.assertEqual(ContractPeriodEvidence("SC", bills=[full_bill, cancelled]).classify(self.period),
			{"state": BILLED, "monthly_bill": "MB"})
		duplicate = Record(full_bill, name="Copy")
		self.assertTrue(ContractPeriodEvidence("SC", bills=[full_bill, duplicate]).classify(
			self.period, existing_only=True,
		).get("issue"))

	def test_zero_days_requires_accredited_history_and_no_positive_consumption(self):
		history = Record(sequence_no=1, effective_from=self.start, operational_status="Suspended", is_accredited=1)
		service = Record(name="CS", status="Suspended", activation_date=self.start, plan_history=[history])
		evidence = ContractPeriodEvidence("SC", bills=[])
		evidence.services = [service]
		self.assertEqual(evidence.classify(self.period)["state"], RESOLVED_WITHOUT_CHARGE)
		self.db.exists.return_value = True
		self.assertEqual(evidence.classify(self.period)["state"], PENDING)
		self.db.exists.return_value = False
		history.is_accredited = 0
		self.assertTrue(evidence.classify(self.period).get("issue"))
		history.is_accredited = 1
		history.operational_status = "Active"
		history.billing_basis = "Metered"
		self.assertEqual(evidence.classify(self.period), {"state": PENDING})

	def test_partial_range_keeps_full_ordinary_period_and_established_transition(self):
		cycle = Record(name="Transition", start_date=date(2026, 2, 1), end_date=date(2026, 3, 3),
			fiscal_year="2026", fiscal_month="February", docstatus=1, status="Completed")
		with (
			patch.object(self.db, "sql", side_effect=[[cycle], [], [], [
				Record(name="2026", start_date=date(2026, 1, 1), end_date=date(2026, 12, 31), is_closed=0)
			]]),
			patch.object(frappe, "get_cached_doc", return_value=Record(cycle_start_day=4)),
		):
			periods = billing_periods_between(date(2026, 2, 8), date(2026, 3, 15), include_ordinary=True)
		self.assertEqual([(period["billing_cycle"], period["start_date"], period["end_date"]) for period in periods], [
			("Transition", date(2026, 2, 1), date(2026, 3, 3)),
			(None, date(2026, 3, 4), date(2026, 4, 3)),
		])

	def test_repricing_uses_awarded_discount_and_preserves_unaffected_service(self):
		cycle = Record(start_date=self.start, end_date=self.end)
		policy = Record(name="POLICY", service_type="WATER", allow_discounts=1, incomplete_period_policy="Full Charge")
		second_policy = Record(policy, name="SEWER-POLICY", service_type="SEWER", allow_discounts=0)
		old = Record(name="OLD", rate_name="Old", docstatus=1, rate_scope="Standard", effective_from=self.start,
			service_type="WATER", service_category="WATER-A", billing_basis="Flat Rate", flat_rate_price=300)
		new = Record(old, name="NEW", rate_name="New", flat_rate_price=400, effective_from=date(2026, 1, 16))
		other = Record(old, name="OTHER", service_type="SEWER", service_category="SEWER-A", flat_rate_price=100)
		item = Record(contract_service="CS-WATER", service_type="WATER", service_category="WATER-A",
			billing_basis="Flat Rate", rate_scope="Standard", service_rate="OLD", policy_revision="POLICY",
			segment_start=self.start, segment_end=self.end, active_days=31, allow_discounts=1)
		other_item = Record(item, contract_service="CS-SEWER", service_type="SEWER", service_category="SEWER-A",
			policy_revision="SEWER-POLICY", service_rate="OTHER", allow_discounts=0)
		discount = {"name": "FIXED-HISTORICAL", "application_scope": "General", "discount_type": "Percentage",
			"discount_percentage": "25", "fixed_amount": "0", "service_type": None, "service_category": None}
		bill = Bill(name="MB", docstatus=1, start_date=self.start, end_date=self.end, billing_cycle="JAN",
			items=[item, other_item], billing_details_json=json.dumps({"selected_rules": [discount]}),
			grand_total=325, gross_services_total=400, service_discounts_total=0, general_pct_discount_amount=75,
			general_fixed_discount_amount=0)
		docs = {"POLICY": policy, "SEWER-POLICY": second_policy, "OLD": old, "OTHER": other}
		self.db.get_value.side_effect = lambda doctype, *_args, **_kwargs: cycle if doctype == "Billing Cycle" else doctype
		with (
			patch.object(frappe, "get_doc", side_effect=lambda _doctype, name: docs[name]),
			patch("qota.billing.historical_pricing.get_currency_quantum", return_value=(Decimal("0.01"), 2)),
			patch("qota.billing.historical_pricing.resolve_rate_for_day", return_value=new),
		):
			result = calculate_retroactive_bill(new, bill)
			self.assertEqual(Decimal(str(result["target_amount"])), Decimal("363.71"))
			self.assertEqual(Decimal(str(result["target_discount"])), Decimal("87.90"))
			sewer = next(service for service in result["services"] if service["contract_service"] == "CS-SEWER")
			self.assertEqual(sewer["original_gross"], sewer["target_gross"])
			bill.billing_details_json = "{}"
			with self.assertRaisesRegex(BillingIssueError, "historical discount selection"):
				calculate_retroactive_bill(new, bill)

	def test_repricing_reuses_meter_evidence_and_a_fixed_historical_discount(self):
		cycle = Record(start_date=self.start, end_date=self.end)
		policy = Record(name="POLICY", service_type="WATER", allow_discounts=1, incomplete_period_policy="Full Charge")
		old = Record(name="OLD", rate_name="Old", docstatus=1, rate_scope="Standard", effective_from=self.start,
			service_type="WATER", service_category="WATER-A", billing_basis="Metered", fixed_charge=100,
			min_consumption=0, metered_calculation_method="Progressive Tiered")
		new = Record(old, name="NEW", rate_name="New", effective_from=date(2026, 1, 16))
		item = Record(contract_service="CS-WATER", service_type="WATER", service_category="WATER-A",
			billing_basis="Metered", rate_scope="Standard", service_rate="OLD", policy_revision="POLICY",
			segment_start=self.start, segment_end=self.end, active_days=31, allow_discounts=1, consumption_m3=30)
		rule = {"name": "FAMILY-FIXED", "application_scope": "General", "discount_type": "Fixed Amount",
			"discount_percentage": "0", "fixed_amount": "20", "service_type": None, "service_category": None}
		bill = Bill(name="MB", docstatus=1, start_date=self.start, end_date=self.end, billing_cycle="JAN", items=[item],
			billing_details_json=json.dumps({"selected_rules": [rule], "meter_readings_by_service": {"CS-WATER": ["MR"]}}),
			grand_total=110, gross_services_total=130, service_discounts_total=0, general_pct_discount_amount=0,
			general_fixed_discount_amount=20)
		docs = {"POLICY": policy, "OLD": old}
		reading = Record(name="MR", consumption=30)

		def evidence(doctype, *, filters, **_options):
			if doctype == "Meter Reading":
				self.assertEqual(filters["name"], ["in", ["MR"]])
				return [reading]
			self.assertEqual(doctype, "Service Rate Consumption Range")
			return [Record(from_unit=0, to_unit=0, price_per_unit=1 if filters["parent"] == "OLD" else 2)]

		self.db.get_value.return_value = cycle
		with (
			patch.object(frappe, "get_doc", side_effect=lambda _doctype, name: docs[name]),
			patch.object(frappe, "get_all", side_effect=evidence),
			patch("qota.billing.historical_pricing.get_currency_quantum", return_value=(Decimal("0.01"), 2)),
			patch("qota.billing.historical_pricing.resolve_rate_for_day", return_value=new),
		):
			result = calculate_retroactive_bill(new, bill)
			self.assertEqual(Decimal(str(result["target_amount"])), Decimal("125.48"))
			self.assertEqual(Decimal(str(result["target_discount"])), Decimal("20"))
			self.assertEqual({row["consumption_m3"] for row in result["target_items"]}, {30})
			reading.consumption = 31
			with self.assertRaisesRegex(BillingIssueError, "do not substantiate"):
				calculate_retroactive_bill(new, bill)

	def test_historical_benefit_selection_is_specific_to_the_original_property_and_period(self):
		rule = {"name": "AWARDED-ONLY-IN-FEBRUARY", "application_scope": "General", "discount_type": "Percentage",
			"discount_percentage": "25", "fixed_amount": "0", "service_type": None, "service_category": None}
		january = Bill(name="JAN-A", billing_details_json=json.dumps({"selected_rules": []}))
		february_awarded = Bill(name="FEB-A", billing_details_json=json.dumps({"selected_rules": [rule]}))
		february_other = Bill(name="FEB-B", billing_details_json=json.dumps({"selected_rules": []}))
		self.assertEqual(get_historical_discount_rules(january), [])
		self.assertEqual(get_historical_discount_rules(february_other), [])
		self.assertEqual(get_historical_discount_rules(february_awarded), [rule])
		self.db.get_value.assert_not_called()

"""Pure unit tests for billing cycles, transitions, rounding, discounts, and rollover."""

from datetime import date
from decimal import Decimal
import unittest
from unittest.mock import Mock, patch

import frappe

from qota.billing.doctype.billing_settings.billing_settings import (
	build_ordinary_reference_slices,
	compute_cycle_start_day_transition,
)
from qota.billing.engine import compute_discount_totals, reconcile_largest_remainder


def _fake_throw(msg="", exc=frappe.ValidationError, *args, **kwargs):
	raise exc(msg)


class ConsolidatedBillingUnitTests(unittest.TestCase):
	def setUp(self):
		self.patcher_throw = patch.object(frappe, "throw", side_effect=_fake_throw)
		self.patcher_lang = patch.object(
			frappe,
			"local",
			frappe._dict(lang="en", user_date_format="yyyy-mm-dd"),
		)
		self.patcher_throw.start()
		self.patcher_lang.start()

	def tearDown(self):
		self.patcher_throw.stop()
		self.patcher_lang.stop()

	def test_billing_transition_examples_and_proration_math(self):
		# Example 1: 1 -> 4 after Jan 1..31, transition Feb 1 .. Mar 3, ordinary Mar 4 .. Apr 3
		plan1 = compute_cycle_start_day_transition(
			new_cycle_start_day=4,
			previous_cycle_start_day=1,
			last_end_date="2026-01-31",
			effective_date="2026-03-04",
		)
		self.assertTrue(plan1["transition_needed"])
		self.assertEqual(plan1["transition_start"], "2026-02-01")
		self.assertEqual(plan1["transition_end"], "2026-03-03")
		self.assertEqual(plan1["first_ordinary_start"], "2026-03-04")
		self.assertEqual(plan1["first_ordinary_end"], "2026-04-03")

		slices1 = build_ordinary_reference_slices("2026-02-01", "2026-03-03", 1)
		total1 = sum(
			Decimal("300.00") * Decimal(s["overlap_days"]) / Decimal(s["ordinary_days"])
			for s in slices1
		).quantize(Decimal("0.01"))
		self.assertEqual(total1, Decimal("329.03"))

		# Example 2: 10 -> 1 after Jan 10..Feb 9, transition Feb 10 .. Feb 28 (ref 28 days)
		plan2 = compute_cycle_start_day_transition(
			new_cycle_start_day=1,
			previous_cycle_start_day=10,
			last_end_date="2026-02-09",
			effective_date="2026-03-01",
		)
		self.assertEqual(plan2["transition_start"], "2026-02-10")
		self.assertEqual(plan2["transition_end"], "2026-02-28")
		self.assertEqual(plan2["transition_days"], 19)

		slices2 = build_ordinary_reference_slices("2026-02-10", "2026-02-28", 10)
		self.assertEqual(len(slices2), 1)
		self.assertEqual(slices2[0]["ordinary_days"], 28)
		total2 = (Decimal("300.00") * Decimal(19) / Decimal(28)).quantize(Decimal("0.01"))
		self.assertEqual(total2, Decimal("203.57"))

		# Example 3: Real end date Feb 10 forces contiguous Feb 11 start
		plan3 = compute_cycle_start_day_transition(
			new_cycle_start_day=1,
			previous_cycle_start_day=10,
			last_end_date="2026-02-10",
			effective_date="2026-03-01",
		)
		self.assertEqual(plan3["transition_start"], "2026-02-11")

	def test_cycle_bounds_validation(self):
		with self.assertRaises(frappe.ValidationError):
			compute_cycle_start_day_transition(29, 1, "2026-01-31")
		with self.assertRaises(frappe.ValidationError):
			compute_cycle_start_day_transition(0, 1, "2026-01-31")
		with self.assertRaises(frappe.ValidationError):
			compute_cycle_start_day_transition(1, 1, "2026-01-31")
		with self.assertRaises(frappe.ValidationError):
			compute_cycle_start_day_transition(4, 1, "2026-01-31", effective_date="2026-03-05")
		with self.assertRaises(frappe.ValidationError):
			compute_cycle_start_day_transition(4, 1, "2026-01-31", effective_date="2026-05-04")

	def test_largest_remainder_reconciliation(self):
		raw = [
			Decimal("200") * Decimal(10) / Decimal(31),
			Decimal("200") * Decimal(10) / Decimal(31),
			Decimal("200") * Decimal(11) / Decimal(31),
		]
		reconciled = reconcile_largest_remainder(raw, Decimal("200.00"))
		self.assertEqual(reconciled, [Decimal("64.52"), Decimal("64.51"), Decimal("70.97")])
		self.assertEqual(sum(reconciled), Decimal("200.00"))

	def test_discount_seven_step_mandatory_example(self):
		lines = [
			{"description": "Water", "service_type": "ST-WATER", "service_category": "CAT-W", "gross_amount": Decimal("300.00"), "allow_discounts": 1},
			{"description": "Tank", "service_type": "ST-TANK", "service_category": "CAT-T", "gross_amount": Decimal("100.00"), "allow_discounts": 1},
			{"description": "Sewer", "service_type": "ST-SEWER", "service_category": "CAT-S", "gross_amount": Decimal("80.00"), "allow_discounts": 0},
		]
		rules = [
			{"name": "R-SVC", "discount_name": "Water Fixed", "application_scope": "Service", "service_type": "ST-WATER", "discount_type": "Fixed Amount", "fixed_amount": 75},
			{"name": "R-PCT", "discount_name": "Gen 10%", "application_scope": "General", "discount_type": "Percentage", "discount_percentage": 10},
			{"name": "R-FIX", "discount_name": "Gen 100", "application_scope": "General", "discount_type": "Fixed Amount", "fixed_amount": 100},
		]
		out = compute_discount_totals(lines, rules)
		self.assertEqual(out["gross_services_total"], 480.0)
		self.assertEqual(out["service_discounts_total"], 75.0)
		self.assertEqual(out["net_services_subtotal"], 405.0)
		self.assertEqual(out["general_eligible_base"], 325.0)
		self.assertEqual(out["general_pct_discount_amount"], 32.5)
		self.assertEqual(out["general_fixed_discount_amount"], 100.0)
		self.assertEqual(out["grand_total"], 272.5)
		# General discounts remain in header, not distributed to individual service lines
		self.assertEqual([i["amount"] for i in out["items"]], [225.0, 100.0, 80.0])

	def test_discount_general_fixed_independent_of_allow_discounts_and_floor(self):
		lines = [
			{"description": "Sewer", "service_type": "ST-SEWER", "service_category": "CAT-S", "gross_amount": Decimal("80.00"), "allow_discounts": 0},
		]
		rules = [
			{"name": "R-PCT", "discount_name": "Gen 50%", "application_scope": "General", "discount_type": "Percentage", "discount_percentage": 50},
			{"name": "R-FIX", "discount_name": "Gen 100", "application_scope": "General", "discount_type": "Fixed Amount", "fixed_amount": 100},
		]
		out = compute_discount_totals(lines, rules)
		self.assertEqual(out["general_eligible_base"], 0.0)
		self.assertEqual(out["general_pct_discount_amount"], 0.0)
		self.assertEqual(out["general_fixed_discount_amount"], 80.0)
		self.assertEqual(out["grand_total"], 0.0)

	def test_meter_bounds_for_all_reading_types(self):
		from qota.billing.doctype.meter_reading.meter_reading import MeterReading

		for kind in ("Periodic", "Initial", "Suspension Cut", "Reconnection Start", "Meter Replacement Final",
		             "Meter Replacement Initial", "Termination Final"):
			for previous, current in ((10, 100000), (10, 100001), (100000, 35), (10, -1)):
				with self.subTest(kind=kind, previous=previous, current=current):
					row = frappe._dict(reading_type=kind, previous_reading=previous, current_reading=current,
					                   meter_max_reading=100000, is_rollover=int(previous > current),
					                   exception_reason="Observed")
					with self.assertRaises(frappe.ValidationError):
						MeterReading._calculate_consumption(row)
		row = frappe._dict(reading_type="Periodic", previous_reading=99980, current_reading=35,
		                   meter_max_reading=100000, is_rollover=1, exception_reason="Observed")
		MeterReading._calculate_consumption(row)
		self.assertEqual(row.consumption, 55)

	def test_scoped_discounts_and_bidirectional_rounding(self):
		lines = [dict(contract_service=service, service_type="T", gross_amount=gross, allow_discounts=1)
		         for service, gross in (("A", 40), ("A", 60), ("B", 50))]
		def rule(name, scope, pct=0, fixed=0):
			return dict(name=name, application_scope=scope, discount_type="Percentage" if pct else "Fixed Amount",
			            discount_percentage=pct, fixed_amount=fixed)
		rules = [rule("P", "Service", pct=10), rule("Q", "Service", pct=20), rule("F", "Service", fixed=10),
		         rule("G", "General", pct=5), rule("H", "General", pct=15), rule("I", "General", fixed=5)]
		out = compute_discount_totals(lines, rules)
		self.assertEqual([r["amount"] for r in out["items"]], [24, 36, 25])
		self.assertEqual((out["service_discounts_total"], out["general_pct_discount_amount"],
		                  out["general_fixed_discount_amount"], out["grand_total"]), (65, 17, 5, 63))
		for value, expected in (("1.004", ["1.01", "1.00", "1.00"]),
		                        ("1.006", ["1.01", "1.01", "1.00"])):
			raw = [Decimal(value)] * 3
			self.assertEqual(reconcile_largest_remainder(raw, sum(raw)), list(map(Decimal, expected)))

	def test_metered_prices_across_rate_and_suspension_boundaries(self):
		from qota.billing import engine
		from datetime import timedelta
		start, end = date(2026, 9, 1), date(2026, 9, 30)
		cs = frappe._dict(name="CS", service_type="T")
		policy = dict(name="P", allow_discounts=1, incomplete_period_policy="Full Charge")
		def rate(**kwargs):
			name = "old" if kwargs["target_date"].day <= 20 else "new"
			return dict(name=name, rate_name=name, rate_scope="Standard", fixed_charge=0)
		for new_limits, excluded_days, expected in [((10,20), (), "320"), ((5,15), (), "340"),
		                                            ((10,20), range(11,21), "330")]:
			def ranges(dt, filters, **kwargs):
				old = filters["parent"] == "old"
				a,b = (10,20) if old else new_limits
				return [frappe._dict(from_unit=x, to_unit=y, price_per_unit=price)
				        for x,y,price in zip((0,a,b),(a,b,0),(5,10,15) if old else (6,12,18))]
			active = [dict(date=start+timedelta(days=i), billing_basis="Metered", service_category="C")
			          for i in range(30) if i+1 not in excluded_days]
			with patch.object(engine, "_get_service_consumption_and_reading", return_value=(Decimal(30),["R"])), \
			     patch.object(engine, "get_effective_policy_revision", return_value=policy), \
			     patch.object(engine, "resolve_rate_for_day", side_effect=rate), \
			     patch.object(frappe, "get_all", side_effect=ranges), patch.object(frappe, "db", Mock()):
				lines = engine._compute_service_subsegments(cs, active, "Cycle", start, end, False, None, Decimal(".01"))
			self.assertEqual(sum(l["gross_amount"] for l in lines), Decimal(expected))
			self.assertTrue(all(l["consumption_m3"] == 30 and l["policy_revision"] == "P" for l in lines))

	def test_benefit_priority_uses_effective_amount_then_assignment_and_name(self):
		from qota.billing.engine import _select_contract_benefits

		lines = [dict(contract_service="CS", gross_amount=80, allow_discounts=1)]
		def candidate(name, assigned, fixed=0, pct=0):
			return dict(name=name, assigned_date=assigned, assigned_creation=assigned,
			            discount_type="Percentage" if pct else "Fixed Amount", application_scope="General",
			            fixed_amount=fixed, discount_percentage=pct)
		rules = [candidate("Z", "2026-01-01", fixed=8), candidate("A", "2026-02-01", fixed=8),
		         candidate("Y", "2026-01-01", pct=10), candidate("H", "2026-03-01", pct=15)]
		for order in (rules, rules[::-1]):
			for priority, name, net in (("Highest","H",68),("Lowest","Y",72)):
				settings = frappe._dict(max_discounts_per_connection=1, benefit_selection_priority=priority)
				selected, result = _select_contract_benefits(lines, order, settings, Decimal("0.01"))
				self.assertEqual(([r["name"] for r in selected], result["grand_total"]), ([name], net))

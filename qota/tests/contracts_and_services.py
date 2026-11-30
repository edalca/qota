"""Pure unit tests for policy revisions, service history intervals, and normalization."""

from datetime import date
from decimal import Decimal
import unittest
from unittest.mock import patch

import frappe

from qota.common.money import to_decimal
from qota.service_management.doctype.contract_service.contract_service import (
	close_previous_history_row,
	validate_history_sequence,
)
from qota.service_management.doctype.premises.premises import normalize_location_component
from qota.service_management.doctype.service_type.service_type import (
	resolve_revision_plan,
	validate_policy_values,
)
from qota.service_management.doctype.subscriber.subscriber import normalize_id_number


def _fake_throw(msg="", exc=frappe.ValidationError, *args, **kwargs):
	raise exc(msg)


class ContractsAndServicesUnitTests(unittest.TestCase):
	def setUp(self):
		self.patcher_throw = patch.object(frappe, "throw", side_effect=_fake_throw)
		self.patcher_lang = patch.object(frappe, "local", frappe._dict(lang="en"))
		self.patcher_throw.start()
		self.patcher_lang.start()
		self.addCleanup(self.patcher_throw.stop)
		self.addCleanup(self.patcher_lang.stop)
	def test_policy_value_validation_and_threshold_bounds(self):
		self.assertEqual(validate_policy_values(1, "Full Charge", 10), (1, "Full Charge", 0))
		self.assertEqual(validate_policy_values(0, "Proportional", 5), (0, "Proportional", 0))
		self.assertEqual(
			validate_policy_values(1, "Minimum Days Threshold", 15),
			(1, "Minimum Days Threshold", 15),
		)
		for bad_days in (0, -1, 32):
			with self.assertRaises(frappe.ValidationError):
				validate_policy_values(1, "Proportional With Full Threshold", bad_days)
		with self.assertRaises(frappe.ValidationError):
			validate_policy_values(1, "Invalid Policy", 0)

	def test_resolve_revision_plan_forward_retroactive_and_same_start(self):
		active = [
			{"name": "REV-1", "revision_number": 1, "effective_from": date(2026, 1, 1), "effective_to": None}
		]
		# Ordinary revisions must be strictly ascending
		split = resolve_revision_plan(active, date(2026, 3, 1))
		self.assertEqual(split["action"], "split_interval")
		self.assertEqual(split["target_new_to"], date(2026, 2, 28))
		self.assertIsNone(split["new_to"])

		with self.assertRaises(frappe.ValidationError):
			resolve_revision_plan(active, date(2026, 1, 1))
		with self.assertRaises(frappe.ValidationError):
			resolve_revision_plan(active, date(2025, 11, 1))

		# Controlled historical corrections preserve retroactive and same-start capability internally
		same = resolve_revision_plan(active, date(2026, 1, 1), allow_historical=True)
		self.assertEqual(same["action"], "supersede_same_start")
		self.assertEqual(same["target"]["name"], "REV-1")

		earlier = resolve_revision_plan(active, date(2025, 11, 1), allow_historical=True)
		self.assertEqual(earlier["action"], "insert_before_or_gap")
		self.assertEqual(earlier["new_to"], date(2025, 12, 31))

	def test_history_interval_closing_and_overlap_guard(self):
		r1 = frappe._dict(sequence_no=1, is_accredited=1, effective_from=date(2026, 1, 1), effective_to=None)
		rows = [r1]
		close_previous_history_row(rows, date(2026, 2, 10))
		self.assertEqual(r1.effective_to, date(2026, 2, 9))

		# Same-day transition keeps effective_to == effective_from
		r2 = frappe._dict(sequence_no=2, is_accredited=1, effective_from=date(2026, 2, 10), effective_to=None)
		rows.append(r2)
		close_previous_history_row(rows, date(2026, 2, 10))
		self.assertEqual(r2.effective_to, date(2026, 2, 10))
		validate_history_sequence(rows)

		# Overlapping accredited rows must fail
		r2.effective_to = date(2026, 2, 15)
		r3 = frappe._dict(sequence_no=3, is_accredited=1, effective_from=date(2026, 2, 12), effective_to=None)
		with self.assertRaises(frappe.ValidationError):
			validate_history_sequence([r1, r2, r3])

	def test_location_and_id_normalization(self):
		self.assertEqual(normalize_location_component(" 05 ", "Sector"), "5")
		self.assertEqual(normalize_location_component("0", "Sector"), "0")
		self.assertEqual(normalize_location_component(" 573-2 ", "House Number"), "573-2")
		self.assertEqual(normalize_location_component(" a-12 ", "Block"), "A-12")
		with self.assertRaises(frappe.ValidationError):
			normalize_location_component("   ", "Sector")
		with self.assertRaises(frappe.ValidationError):
			normalize_location_component("12; DROP", "Block")

		self.assertEqual(normalize_id_number(" 0801-1990-00123 "), "0801199000123")
		self.assertEqual(normalize_id_number("ab-123"), "AB123")

	def test_currency_quantum_comparison(self):
		quantum = Decimal("0.01")
		self.assertEqual(to_decimal(0.01, quantum), Decimal("0.01"))
		self.assertGreaterEqual(to_decimal(0.01, quantum), quantum)
		self.assertEqual(to_decimal(0.004, quantum), Decimal("0.00"))


if __name__ == "__main__":
	unittest.main()

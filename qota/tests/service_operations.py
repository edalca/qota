# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Pure unit tests for suspension and reconnection policies and Service Status Cycle helpers."""

import unittest

import frappe

from qota.service_management.doctype.service_type.service_type import validate_service_operation_policy_values
from qota.service_management.service_policy_weekdays import is_weekday_allowed, weekday_names, weekday_rows


class ServiceOperationsUnitTests(unittest.TestCase):
	def test_weekday_normalization_and_day_matching(self):
		selection = [{"weekday": "Friday"}, {"weekday": "Monday"}, {"weekday": "Wednesday"}]
		self.assertEqual(weekday_names(selection), ("Monday", "Wednesday", "Friday"))
		self.assertTrue(is_weekday_allowed(selection, "2026-10-12"))
		self.assertFalse(is_weekday_allowed(selection, "2026-10-13"))
		self.assertTrue(is_weekday_allowed([], "2026-10-18"))

		for invalid in (
			[{"weekday": "Funday"}],
			[{"weekday": "Monday"}, {"weekday": "Monday"}],
			"Monday, Tuesday",
		):
			with self.subTest(invalid=invalid), self.assertRaises(frappe.ValidationError):
				weekday_rows(invalid)

	def test_operation_policy_validation_bounds(self):
		res = validate_service_operation_policy_values(
			{
				"is_suspendable": 0,
				"allow_suspension_for_arrears": 1,
				"min_overdue_monthly_count": 3,
				"allowed_suspension_weekdays": [{"weekday": "Monday"}],
			}
		)
		self.assertEqual(res["is_suspendable"], 0)
		self.assertEqual(res["allow_suspension_for_arrears"], 0)
		self.assertEqual(res["min_overdue_monthly_count"], 0)
		self.assertEqual(res["allowed_suspension_weekdays"], [{"weekday": "Monday"}])

		with self.assertRaises(frappe.ValidationError):
			validate_service_operation_policy_values({"is_suspendable": 1})

		with self.assertRaises(frappe.ValidationError):
			validate_service_operation_policy_values(
				{
					"is_suspendable": 1,
					"allow_suspension_for_arrears": 1,
					"min_overdue_monthly_count": 0,
					"min_overdue_monthly_amount": 0,
				}
			)

		with self.assertRaises(frappe.ValidationError):
			validate_service_operation_policy_values(
				{
					"is_suspendable": 1,
					"allow_suspension_for_refinancing_arrears": 1,
					"min_overdue_refinancing_count": 0,
					"min_overdue_refinancing_amount": 0,
				}
			)

		ok = validate_service_operation_policy_values(
			{
				"is_suspendable": 1,
				"allow_suspension_for_arrears": 1,
				"allow_suspension_for_refinancing_arrears": 1,
				"min_overdue_monthly_count": 2,
				"min_overdue_monthly_amount": 150.555,
				"min_overdue_refinancing_count": 1,
				"min_overdue_refinancing_amount": 0,
				"grace_period_days": 5,
				"min_suspension_notice_days": 3,
				"allowed_suspension_weekdays": [{"weekday": "Monday"}, {"weekday": "Wednesday"}],
				"allowed_reconnection_weekdays": [
					{"weekday": day} for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
				],
			}
		)
		self.assertEqual(ok["min_overdue_monthly_amount"], 150.56)
		self.assertEqual(ok["grace_period_days"], 5)
		self.assertEqual(ok["min_suspension_notice_days"], 3)

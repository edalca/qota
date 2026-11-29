from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

import frappe

from qota.billing import regularization_surcharges as surcharges

CENT = Decimal("0.01")


class HistoricalSurchargeTests(TestCase):
	def quote(self, service_target, *, previously_credited=0, paid=40, method="Daily Percentage"):
		fixed = method == "Daily Fixed Amount"
		slices = [{
			"economic_total": "400", "bill_balance": 400, "days": 2,
			"rate_value": 20 if fixed else 5, "calculation_mode": method, "raw_surcharge": "40",
		}]
		charge = frappe._dict(
			name="charge", contract_service="water", obligation="debt", amount=40, ledger_amount=40,
			calculation_breakdown_json=frappe.as_json(slices), paid_amount=paid, advance_applied_amount=0,
		)
		history = [frappe._dict(details=frappe.as_json({"late_fee_credit": previously_credited}))]
		with (
			patch.object(surcharges.frappe.db, "sql", return_value=[charge]),
			patch.object(surcharges.frappe.db, "get_value", return_value=400),
			patch.object(surcharges, "get_effective_bill_adjustments", return_value=history),
		):
			return surcharges.get_paid_surcharge_credit("bill", {"water": service_target}, CENT)

	def test_paid_percentage_uses_recorded_days_and_rate(self):
		self.assertEqual(self.quote(300), Decimal("10.00"))
		self.assertEqual(self.quote(300, previously_credited=10), 0)
		self.assertEqual(self.quote(500), 0)

	def test_partial_settlement_never_refunds_unpaid_surcharge(self):
		self.assertEqual(self.quote(300, paid=31), Decimal("1.00"))
		self.assertEqual(self.quote(300, paid=20), 0)

	def test_daily_fixed_charge_depends_on_days_with_remaining_balance(self):
		self.assertEqual(self.quote(300, method="Daily Fixed Amount"), 0)
		self.assertEqual(self.quote(0, method="Daily Fixed Amount"), Decimal("40.00"))

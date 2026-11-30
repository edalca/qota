# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""MariaDB integration tests for receipts, advances, adjustments and refinancing."""

from __future__ import annotations

from contextlib import ExitStack
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP, localcontext
from pathlib import Path
import unittest
from unittest.mock import patch
import uuid

import frappe
from frappe.utils import add_days, flt, getdate

from qota.billing.doctype.service_charge.service_charge import (
	materialize_monthly_bill_late_surcharges,
	project_monthly_bill_late_surcharges,
)
from qota.service_management.doctype.service_charge_type.service_charge_type import (
	ensure_native_charge_types,
	get_native_charge_type,
)
from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import (
	get_contract_balance_breakdown,
	get_contract_advance_balance,
	get_contract_available_credit_balance,
	record_advance_credit,
)
from qota.collections.doctype.debt_refinancing.debt_refinancing import (
	StaleRefinancingProposalError,
	compute_amortization_schedule,
	compute_proportional_accrued_interest,
	expire_overdue_proposals,
	generate_due_installments,
	get_eligible_obligations_for_refinancing,
	revalidate_proposal,
)
from qota.collections.doctype.payment_receipt.payment_receipt import (
	cancel_payment_receipt_with_reason,
	get_monthly_advance_periods,
	get_pending_balances,
	get_receipt_context,
	preview_payment_receipt,
)
from qota.collections.report.daily_collection.daily_collection import get_data as daily_collection
from qota.common.dates import add_months_anchored
from qota.common.events import (
	queue_domain_event,
	register_domain_event_subscriber,
	unregister_domain_event_subscriber,
)
from qota.service_management.contract_closure import evaluate_contract_closure
from qota.service_management.doctype.contract_service.contract_service import activate_service
from qota.service_management.doctype.service_status_cycle.service_status_cycle import (
	evaluate_service_suspension_eligibility,
	execute_reconnection,
	execute_suspension,
	issue_reconnection_order,
	schedule_reconnection,
)
from qota.service_management.doctype.service_type.service_type import record_policy_revision
from qota.service_management.service_policy_weekdays import WEEKDAY_NAMES
from qota.patches import v16_x_x_migrate_collections_payments_advances_and_refinancings as collections_migration


def _independent_french_payment(principal: Decimal, annual_rate_pct: Decimal, n: int) -> Decimal:
	"""Independent financial reference formula: PMT = P * r*(1+r)^n / ((1+r)^n - 1)."""
	with localcontext() as ctx:
		ctx.prec = 34
		r = (annual_rate_pct / Decimal("100")) / Decimal("12")
		factor = (Decimal("1") + r) ** n
		pmt = principal * (r * factor) / (factor - Decimal("1"))
		return pmt.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class PaymentsAdvancesRefinancingDatabaseTests(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		self.stack = ExitStack()
		self.stack.enter_context(patch.object(frappe.db, "commit", lambda: None))
		self.addCleanup(self.stack.close)
		self.addCleanup(frappe.db.rollback)
		self.tag = uuid.uuid4().hex[:8]
		ensure_native_charge_types()

		# Deterministic default Billing & Collections settings
		frappe.db.set_single_value("Billing Settings", "cycle_start_day", 1)
		frappe.db.set_single_value("Billing Settings", "days_until_due", 15)
		frappe.db.set_single_value("Billing Settings", "grace_period", 0)
		frappe.db.set_single_value("Billing Settings", "reading_window_days", 5)

		self._set_collections_settings(
			allow_partial_payments=0,
			enable_change_calculation=0,
			available_credit_application="Automatic",
			allow_balance_transfer=0,
			installment_due_days=15,
			require_down_payment=0,
			minimum_down_payment_percentage=0,
			down_payment_validity_days=0,
			allow_interest_refinancing=1,
			allow_flat_interest=1,
			allow_reducing_balance_interest=1,
			default_annual_interest_rate=0,
			allow_interest_capitalization_on_restructuring=0,
		)

	def _set_collections_settings(self, **kwargs):
		cs = frappe.get_single("Collections Settings")
		for k, v in kwargs.items():
			setattr(cs, k, v)
		cs.save(ignore_permissions=True)
		return cs

	def test_flat_interest_early_payment_and_later_installment_protect_reversal(self):
		service_type = self._make_service_type("FlatReview")
		category = self._make_category("FlatReview", service_type.name)
		self._make_recurring_rate(service_type.name, category.name, 1200)
		contract = self._make_contract()
		self._make_contract_service(contract.name, service_type.name, category.name)
		_bill, debt = self._make_bill(contract.name, 2026, "January", "2026-01-01", "2026-01-31")
		refinancing = frappe.get_doc({
			"doctype": "Debt Refinancing",
			"service_contract": contract.name,
			"posting_date": "2026-02-01",
			"start_payment_date": "2026-03-01",
			"installments": 12,
			"down_payment": 0,
			"interest_modality": "Flat Interest",
			"annual_interest_rate": 12,
			"settled_debts": [{"debt_ledger_entry": debt}],
		}).insert().submit()
		base = {
			"doctype": "Payment Receipt", "service_contract": contract.name,
			"mode_of_payment": "Cash", "payment_date": "2026-02-15",
			"refinancing_operation_type": "Early Installment Payment",
		}
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc({**base, "early_installments": [
				{"installment_number": 1}, {"installment_number": 1},
			]}).insert()
		context = get_receipt_context(contract.name, "2026-02-15")
		self.assertEqual(context["future_installments"][0]["amount"], 106)
		receipt = frappe.get_doc({**base, "early_installments": [{"installment_number": 1}]}).insert().submit()
		refinancing.reload()
		debt_name = refinancing.amortization_schedule[0].debt_ledger_entry
		self.assertEqual(
			frappe.db.get_value("Debt Ledger Entry", debt_name, ["paid_amount", "interest_component"]),
			(106, 6),
		)
		issued = generate_due_installments("2026-04-01", refinancing_name=refinancing.name)["generated"][0]
		self.assertEqual(issued["amount"], 111)
		frappe.db.savepoint("reject_cancel_with_later_installment")
		with self.assertRaises(frappe.ValidationError):
			cancel_payment_receipt_with_reason(receipt.name, "Review cancellation dependency")
		frappe.db.rollback(save_point="reject_cancel_with_later_installment")
		self.assertEqual(frappe.db.get_value("Payment Receipt", receipt.name, "docstatus"), 1)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt_name, "paid_amount"), 106)
		self.assertEqual(
			frappe.db.get_value("Debt Ledger Entry", issued["debt_ledger_entry"], "outstanding_amount"),
			111,
		)

	def test_automatic_application_is_monthly_only_with_legacy_values(self):
		from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import make_debt_ledger_entry

		settings = frappe.get_meta("Collections Settings")
		self.assertEqual([field.fieldname for field in settings.get("fields", {"fieldtype": "Tab Break"})],
			["payments_tab", "refinancing_tab"])
		obsolete = {"auto_apply_advances_to_monthly_fee": 0, "auto_apply_advances_to_other_concepts": 1}
		for field, value in obsolete.items():
			self.assertFalse(settings.has_field(field))
			# Simulate retained physical settings values from an earlier installation.
			frappe.db.sql("INSERT INTO tabSingles (doctype, field, value) VALUES (%s, %s, %s)",
				("Collections Settings", field, value))

		st = self._make_service_type("AutomaticAdvance")
		cat = self._make_category("AutomaticAdvance", st.name)
		self._make_recurring_rate(st.name, cat.name, 100)
		contract = self._make_contract()
		cs = self._make_contract_service(contract.name, st.name, cat.name)
		self._deposit_advance(contract.name, "2026-01-05")
		_, fine = self._make_fine(contract.name, cs.name, 30)
		sources = (
			("Surcharge", "Service Charge", {"charge_category": "Surcharge", "amount": 31}),
			("Connection Fee", "Connection Bill", {"amount": 32}),
			("Reconnection Fee", "Service Status Cycle", {"reconnection_final_amount": 33,
				"reconnection_order_date": "2026-02-01"}),
			("Payment Difference", "Payment Receipt Adjustment", {"difference_amount": 34,
				"adjustment_type": "Underpayment"}),
			("Refinancing Down Payment", "Debt Refinancing", {"down_payment": 35}),
		)
		for concept, doctype, fields in sources:
			source = frappe.get_doc({
				"doctype": doctype, "name": f"SOURCE-{uuid.uuid4().hex[:12]}",
				"service_contract": contract.name, "docstatus": 1, **fields,
			})
			source.db_insert()
			debt = make_debt_ledger_entry(contract.name, concept, next(v for v in fields.values() if isinstance(v, int)),
				doctype, source.name, reference_date="2026-02-01")
			self.assertEqual((debt.outstanding_amount, debt.advance_applied_amount), (debt.amount, 0))
			if concept == "Refinancing Down Payment":
				with self.assertRaises(frappe.ValidationError):
					frappe.get_doc({
						"doctype": "Advance Operation", "operation_type": "Application",
						"service_contract": contract.name,
						"authorization_reference": "Subscriber requested in person", "reason": "Test",
						"allocations": [{"debt_ledger_entry": debt.name, "applied_amount": 10}],
					}).insert()
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", fine,
			["outstanding_amount", "advance_applied_amount"]), (30, 0))
		agreement = frappe.get_doc({
			"doctype": "Debt Refinancing", "service_contract": contract.name,
			"posting_date": "2026-02-01", "start_payment_date": "2026-03-01",
			"installments": 2, "down_payment": 0, "settled_debts": [{"debt_ledger_entry": fine}],
		}).insert().submit()
		installment = generate_due_installments("2026-03-01", refinancing_name=agreement.name)["generated"][0]
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", installment["debt_ledger_entry"],
			["outstanding_amount", "advance_applied_amount"]), (15, 0))
		self.assertEqual(get_contract_advance_balance(contract.name), 100)
		_, monthly = self._make_bill(contract.name, 2026, "January", "2026-01-01", "2026-01-31")
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", monthly,
			["outstanding_amount", "paid_amount", "advance_applied_amount"]), (0, 0, 100))
		self.assertEqual(get_contract_advance_balance(contract.name), 0)


	def test_historical_pool_only_receipt_cannot_report_a_cash_shortage(self):
		service_type = self._make_service_type("AdjustmentReview")
		category = self._make_category("AdjustmentReview", service_type.name)
		self._make_recurring_rate(service_type.name, category.name, 120)
		contract = self._make_contract()
		self._make_contract_service(contract.name, service_type.name, category.name)
		_bill, debt = self._make_bill(contract.name, 2026, "January", "2026-01-01", "2026-01-31")
		receipt = frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": contract.name,
			"mode_of_payment": "Cash", "payment_date": "2026-02-15",
			"payment_items": [{"debt_ledger_entry": debt, "amount": 120}],
		}).insert().submit()
		# Historical payment made wholly using advances.
		receipt.db_set({"net_cash_retained": 0, "advance_applied_total": 120})
		receipt.payment_items[0].db_set({"advance_portion": 120, "cash_portion": 0})
		frappe.db.set_value("Debt Ledger Entry", debt, {"paid_amount": 0, "advance_applied_amount": 120})
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc({
				"doctype": "Payment Receipt Adjustment", "payment_receipt": receipt.name,
				"discrepancy_cause": "Subscriber Cash Delivery Difference",
				"actual_delivered_amount": 0, "reason": "Validate the amount received",
			}).insert()
		self.assertFalse(frappe.db.exists(
			"Debt Ledger Entry", {"service_contract": contract.name, "entry_type": "Payment Difference"}
		))

	def test_pending_receipt_context_does_not_expire_proposals(self):
		self._set_collections_settings(require_down_payment=1, down_payment_validity_days=5)
		service_type = self._make_service_type("PreviewReview")
		category = self._make_category("PreviewReview", service_type.name)
		self._make_recurring_rate(service_type.name, category.name, 120)
		contract = self._make_contract()
		self._make_contract_service(contract.name, service_type.name, category.name)
		_bill, debt = self._make_bill(contract.name, 2026, "January", "2026-01-01", "2026-01-31")
		refinancing = frappe.get_doc({
			"doctype": "Debt Refinancing",
			"service_contract": contract.name,
			"posting_date": "2026-02-01",
			"start_payment_date": "2026-03-01",
			"installments": 2,
			"down_payment": 10,
			"settled_debts": [{"debt_ledger_entry": debt}],
		}).insert().submit()
		expired_at = datetime(2026, 1, 1)
		frappe.db.set_value("Debt Refinancing", refinancing.name, "down_payment_expires_at", expired_at)
		frappe.db.set_value("Debt Ledger Entry", debt, "reserved_until", expired_at)
		context = get_receipt_context(contract.name)
		self.assertIsNone(context["pending_down_payment_refinancing"])
		self.assertEqual([item.debt_id for item in context["debts"]], [debt])
		draft = frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": contract.name,
			"mode_of_payment": "Cash", "payment_items": [{"debt_ledger_entry": debt, "amount": 120}],
		}).insert()
		self.assertEqual(frappe.db.get_value("Debt Refinancing", refinancing.name, "status"), "Pending Down Payment")
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "is_reserved"), 1)
		draft.submit()
		self.assertEqual(frappe.db.get_value("Debt Refinancing", refinancing.name, "status"), "Expired")
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "outstanding_amount"), 0)

	def test_receipt_estimates_require_billable_services_and_sequential_periods(self):
		payment_date = "2091-01-15"
		contract = self._make_contract(start_date="2091-01-01")
		self.assertEqual(get_monthly_advance_periods(contract.name, payment_date)["status"], "no_periods")
		frappe.get_doc({
			"doctype": "Billing Year", "year_name": 2091,
			"start_date": "2091-01-01", "end_date": "2091-12-31",
		}).insert()
		self.assertEqual(get_monthly_advance_periods(contract.name, payment_date)["status"], "no_services")
		service_type = self._make_service_type("ReceiptEstimates")
		category = self._make_category("ReceiptEstimates", service_type.name)
		self._make_contract_service(contract.name, service_type.name, category.name, start_date="2091-01-01")
		self.assertEqual(get_monthly_advance_periods(contract.name, payment_date)["status"], "incomplete")
		self._make_recurring_rate(service_type.name, category.name, 150)

		quotes = get_monthly_advance_periods(contract.name, payment_date)["periods"]
		self.assertEqual([(row["billing_period"], row["amount"]) for row in quotes[:2]], [
			("02-2091", 150), ("03-2091", 150),
		])
		base = {"service_contract": contract.name, "payment_date": payment_date, "mode_of_payment": "Cash"}
		march_only = [{"period": "03-2091", "estimated_amount": 150}]
		with self.assertRaises(frappe.ValidationError):
			preview_payment_receipt({**base, "advance_estimated_periods": march_only, "advance_deposit_amount": 150})
		with self.assertRaises(frappe.ValidationError):
			preview_payment_receipt({**base, "payment_items": [{"payment_concept": "Service Fine", "amount": 25}]})

		for deposit, periods in (
			(151, [{"period": "02-2091", "estimated_amount": 150}]),
			(150, [{"period": "02-2091", "estimated_amount": 149}]),
			(150, [{"period": "02-2091"}]),
			(150, []),
		):
			with self.assertRaises(frappe.ValidationError):
				frappe.get_doc({
					"doctype": "Payment Receipt", **base,
					"advance_estimated_periods": periods, "advance_deposit_amount": deposit,
				}).insert()
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc({
				"doctype": "Payment Receipt", **base,
				"payment_items": [{"payment_concept": "Monthly Fee", "billing_period": "02-2091", "amount": 150}],
			}).insert()

		estimate = {"period": "02-2091", "estimated_amount": 150}
		draft = frappe.get_doc({
			"doctype": "Payment Receipt", **base, "advance_estimated_periods": [estimate],
			"advance_deposit_amount": 150,
			"payment_items": [{"payment_concept": "Monthly Advance", "billing_period": "02-2091", "amount": 900}],
		}).insert()
		self.assertEqual((draft.total_to_pay, draft.new_advance_total, draft.total_pending), (150, 150, 0))
		self.assertEqual(draft.payment_items, [])
		self.assertEqual(float(get_contract_advance_balance(contract.name)), 0)
		draft.submit()
		self.assertEqual(float(get_contract_advance_balance(contract.name)), 150)
		self.assertEqual(frappe.db.count("Debt Ledger Entry", {"service_contract": contract.name}), 0)
		self.assertEqual(frappe.db.count("Monthly Bill", {"service_contract": contract.name}), 0)

		cycle = frappe.get_doc({
			"doctype": "Billing Cycle", "name": f"TEST-TRANSITION-{self.tag}", "fiscal_year": "2091",
			"fiscal_month": "February", "start_date": "2091-02-01", "end_date": "2091-02-14",
			"is_transition_cycle": 1, "previous_cycle_start_day": 1, "applied_cycle_start_day": 15,
			"billing_basis": "All", "earliest_billing_date": "2091-02-15",
		})
		cycle.db_insert()
		revised = get_monthly_advance_periods(contract.name, payment_date)["periods"][0]
		self.assertEqual((revised["billing_period"], revised["amount"]), ("02-2091", 75))
		self.assertEqual(float(get_contract_advance_balance(contract.name)), 150)
		cycle.db_set("docstatus", 1)
		bill, debt = self._make_bill(contract.name, 2091, "February", "2091-02-01", "2091-02-14")
		self.assertEqual(bill.grand_total, 75)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "advance_applied_amount"), 75)
		self.assertEqual(float(get_contract_advance_balance(contract.name)), 75)

	def _make_user(self, roles: list[str]) -> str:
		email = f"collections-test-{uuid.uuid4().hex[:6]}@qota.test"
		u = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "Collections",
				"last_name": "Tester",
				"user_type": "System User",
				"send_welcome_email": 0,
				"roles": [{"role": r} for r in roles],
			}
		).insert(ignore_permissions=True)
		return u.name

	def _make_subscriber(self, name_prefix="Sub"):
		return frappe.get_doc(
			{
				"doctype": "Subscriber",
				"full_name": f"{name_prefix} {self.tag} {uuid.uuid4().hex[:4]}",
				"id_type": "National ID",
				"id_number": uuid.uuid4().hex[:10].upper(),
			}
		).insert(ignore_permissions=True)

	def _make_premises(self):
		return frappe.get_doc(
			{
				"doctype": "Premises",
				"sector": f"S-{self.tag}",
				"block": uuid.uuid4().hex[:4],
				"house_number": uuid.uuid4().hex[:4],
			}
		).insert(ignore_permissions=True)

	def _make_contract(self, subscriber=None, premises=None, start_date="2026-01-01"):
		sub = subscriber or self._make_subscriber()
		prem = premises or self._make_premises()
		c = frappe.get_doc(
			{
				"doctype": "Service Contract",
				"subscriber": sub.name,
				"premises": prem.name,
				"start_date": start_date,
			}
		).insert(ignore_permissions=True)
		c.submit()
		return c

	def _make_service_type(self, suffix, **overrides):
		payload = {
			"doctype": "Service Type",
			"service_name": f"ST-{suffix}-{self.tag}-{uuid.uuid4().hex[:3]}",
			"policy_effective_from": "2026-01-01",
			"allowed_billing_modalities": "Both",
			"incomplete_period_policy": "Full Charge",
			"is_suspendable": 1,
			"allow_suspension_for_arrears": 1,
			"allow_suspension_for_refinancing_arrears": 1,
			"allow_suspension_on_request": 1,
			"allow_suspension_for_infraction": 1,
			"min_overdue_monthly_count": 2,
			"min_overdue_monthly_amount": 0,
			"min_overdue_refinancing_count": 1,
			"min_overdue_refinancing_amount": 0,
			"grace_period_days": 0,
			"min_suspension_notice_days": 0,
			"allowed_suspension_weekdays": [{"weekday": day} for day in WEEKDAY_NAMES[:5]],
			"allowed_reconnection_weekdays": [{"weekday": day} for day in WEEKDAY_NAMES[:5]],
			"requires_technical_cut": 1,
			"requires_technical_reconnection": 1,
			"allows_fines": 1,
			"requires_connection_charge": 0,
			"reconnection_charge_on_arrears": 1,
			"reconnection_charge_on_infraction": 1,
			"reconnection_charge_on_request": 0,
			"enable_late_payment_charges": 0,
		}
		payload.update(overrides)
		return frappe.get_doc(payload).insert(ignore_permissions=True)

	def _make_category(self, suffix, st_name):
		return frappe.get_doc(
			{
				"doctype": "Service Category",
				"service_name": f"CAT-{suffix}-{self.tag}-{uuid.uuid4().hex[:3]}",
				"service_type": st_name,
				"is_active": 1,
			}
		).insert(ignore_permissions=True)

	def _make_recurring_rate(self, st_name, cat_name, price=100, effective_from="2026-01-01"):
		r = frappe.get_doc(
			{
				"doctype": "Service Rate",
				"rate_name": f"Rate-{cat_name}-{price}-{uuid.uuid4().hex[:3]}",
				"rate_scope": "Standard",
				"service_type": st_name,
				"service_category": cat_name,
				"billing_basis": "Flat Rate",
				"effective_from": effective_from,
				"flat_rate_price": price,
				"is_active": 1,
			}
		).insert(ignore_permissions=True)
		r.submit()
		return r

	def _make_charge_rate(
		self,
		charge_type,
		amount,
		*,
		calculation_mode="Fixed Amount",
		scope="General",
		service_type=None,
		service_category=None,
		suspension_reason=None,
		effective_from="2026-01-01",
	):
		rate = frappe.get_doc(
			{
				"doctype": "Service Charge Rate",
				"charge_type": charge_type,
				"calculation_mode": calculation_mode,
				"scope": scope,
				"service_type": service_type,
				"service_category": service_category,
				"suspension_reason": suspension_reason,
				"effective_from": effective_from,
				"amount": amount,
				"is_active": 1,
			}
		).insert(ignore_permissions=True)
		rate.submit()
		return rate

	def _make_contract_service(self, contract_name, st_name, cat_name, start_date="2026-01-01"):
		cs = frappe.get_doc(
			{
				"doctype": "Contract Service",
				"service_contract": contract_name,
				"service_type": st_name,
				"service_category": cat_name,
				"billing_basis": "Flat Rate",
				"start_date": start_date,
			}
		).insert(ignore_permissions=True)
		activate_service(cs.name, start_date)
		cs.reload()
		return cs

	def _advance_selection(self, contract, payment_date):
		year = getdate(payment_date).year
		if not frappe.db.exists("Billing Year", str(year)):
			frappe.get_doc({
				"doctype": "Billing Year", "year_name": year,
				"start_date": f"{year}-01-01", "end_date": f"{year}-12-31",
			}).insert()
		quote = get_monthly_advance_periods(contract, payment_date)["periods"][0]
		return {
			"advance_deposit_amount": quote["amount"],
			"advance_estimated_periods": [{"period": quote["billing_period"], "estimated_amount": quote["amount"]}],
		}

	def _deposit_advance(self, contract, payment_date):
		return frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": contract,
			"payment_date": payment_date, "mode_of_payment": "Cash",
			**self._advance_selection(contract, payment_date),
		}).insert().submit()

	def _balance_operation(self, contract, operation, amount, **values):
		return frappe.get_doc({
			"doctype": "Advance Operation", "service_contract": contract, "operation_type": operation,
			"amount": amount, "authorization_reference": "Subscriber verified in person",
			"reason": "Authorized balance operation", **values,
		}).insert()

	def _make_bill(self, contract_name, year_int, month_name, start_dt, end_dt, due_date=None):
		year_str = str(year_int)
		if not frappe.db.exists("Billing Year", year_str):
			frappe.get_doc(
				{
					"doctype": "Billing Year",
					"year_name": year_str,
					"start_date": f"{year_str}-01-01",
					"end_date": f"{year_str}-12-31",
				}
			).insert(ignore_permissions=True)
		cyc_name = frappe.db.get_value(
			"Billing Cycle",
			{"fiscal_year": year_str, "fiscal_month": month_name, "docstatus": ["!=", 2]},
			"name",
		)
		if cyc_name:
			cyc = frappe.get_doc("Billing Cycle", cyc_name)
		else:
			cyc = frappe.get_doc(
				{
					"doctype": "Billing Cycle",
					"fiscal_year": year_str,
					"fiscal_month": month_name,
					"start_date": start_dt,
					"end_date": end_dt,
					"billing_basis": "All",
					"reading_window_days_applied": 5,
					"reading_window_start": end_dt,
					"reading_window_end": end_dt,
					"earliest_billing_date": end_dt,
					"posting_date": end_dt,
				}
			).insert(ignore_permissions=True)
			cyc.flags.ignore_validate = True
			cyc.docstatus = 1
			cyc.db_update()

		bill_today = str(add_days(getdate(end_dt), 10))
		with (
			patch("qota.billing.doctype.monthly_bill.monthly_bill.today", return_value=bill_today),
			patch("qota.billing.engine.frappe.utils.today", return_value=bill_today),
		):
			mb = frappe.get_doc(
				{
					"doctype": "Monthly Bill",
					"service_contract": contract_name,
					"billing_cycle": cyc.name,
					"fiscal_year": year_str,
					"fiscal_month": month_name,
					"start_date": start_dt,
					"end_date": end_dt,
					"posting_date": bill_today,
				}
			).insert(ignore_permissions=True)
			mb.submit()
		dle_name = frappe.db.get_value("Debt Ledger Entry", {"reference_name": mb.name}, "name")
		if due_date and dle_name:
			frappe.db.set_value("Debt Ledger Entry", dle_name, "due_date", due_date)
		return mb, dle_name

	def _make_fine(self, contract_name, cs_name, amount, posting_date="2026-02-01", charge_type=None):
		if not charge_type:
			code = f"FINE_{uuid.uuid4().hex[:5].upper()}"
			ct = frappe.get_doc(
				{
					"doctype": "Service Charge Type",
					"charge_name": f"Fine-{code}",
					"charge_code": code,
					"charge_category": "Fine",
					"allows_infraction_suspension": 1,
					"is_active": 1,
				}
			).insert(ignore_permissions=True)
			charge_type = ct.name
			self._make_charge_rate(charge_type, amount, scope="General", effective_from="2026-01-01")
		sc = frappe.get_doc(
			{
				"doctype": "Service Charge",
				"service_contract": contract_name,
				"contract_service": cs_name,
				"charge_type": charge_type,
				"posting_date": posting_date,
				"amount": amount,
				"description": f"Fine {amount}",
			}
		).insert(ignore_permissions=True)
		sc.submit()
		dle_name = frappe.db.get_value(
			"Debt Ledger Entry", {"reference_doctype": "Service Charge", "reference_name": sc.name}, "name"
		)
		return sc, dle_name

	# ------------------------------------------------------------------
	# §2: Payments (full, multi-concept, partial toggle, chronology, change, reversals)
	# ------------------------------------------------------------------
	def test_02_payments_chronology_partials_change_and_reversals(self):
		st = self._make_service_type("Pay")
		cat = self._make_category("Pay", st.name)
		self._make_recurring_rate(st.name, cat.name, 100)
		c = self._make_contract()
		cs = self._make_contract_service(c.name, st.name, cat.name)

		_mb1, dle1 = self._make_bill(c.name, 2026, "January", "2026-01-01", "2026-01-31", due_date="2026-02-15")
		_mb2, dle2 = self._make_bill(c.name, 2026, "February", "2026-02-01", "2026-02-28", due_date="2026-03-15")
		_sc, dle_fine = self._make_fine(c.name, cs.name, 75)

		# 1. Partial payment rejected when allow_partial_payments == 0
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Payment Receipt",
					"service_contract": c.name,
					"payment_date": "2026-03-20",
					"mode_of_payment": "Cash",
					"payment_items": [{"debt_ledger_entry": dle1, "amount": 40}],
				}
			).insert()

		# 2. Out-of-order monthly payment rejected (paying Feb while Jan unpaid)
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Payment Receipt",
					"service_contract": c.name,
					"payment_date": "2026-03-20",
					"mode_of_payment": "Cash",
					"payment_items": [{"debt_ledger_entry": dle2, "amount": 100}],
				}
			).insert()

		# 3. Over-settlement of single obligation rejected
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Payment Receipt",
					"service_contract": c.name,
					"payment_date": "2026-03-20",
					"mode_of_payment": "Cash",
					"payment_items": [{"debt_ledger_entry": dle1, "amount": 120}],
				}
			).insert()

		# Settle two concepts with optional cash change.
		self._set_collections_settings(enable_change_calculation=1)
		pr1 = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": c.name,
				"payment_date": "2026-03-20",
				"mode_of_payment": "Cash",
				"payment_items": [
					{"debt_ledger_entry": dle1, "amount": 100},
					{"debt_ledger_entry": dle_fine, "amount": 75},
				],
			}
		).insert()
		quote = preview_payment_receipt(pr1.as_dict(), for_submission=True)
		self.assertEqual(Decimal(quote["required"]), 175)
		pr1.set("__cash_confirmation", {"required": quote["required"], "received": "200"})
		pr1.submit()
		self.assertEqual(flt(pr1.total_to_pay), 175.0)
		self.assertEqual(flt(pr1.change_returned_amount), 25.0)
		self.assertEqual(flt(pr1.net_cash_retained), 175.0)
		self.assertEqual(get_contract_advance_balance(c.name), Decimal("0.00"))

		# Partial settlement and a deliberately selected deposit are separate operations.
		self._set_collections_settings(allow_partial_payments=1, enable_change_calculation=0)
		pr2 = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": c.name,
				"payment_date": "2026-03-21",
				"mode_of_payment": "Cash",
				"payment_items": [{"debt_ledger_entry": dle2, "amount": 60}],
				**self._advance_selection(c.name, "2026-03-21"),
			}
		).insert()
		pr2.submit()
		self.assertEqual(flt(pr2.net_cash_retained), 160.0)
		self.assertEqual(flt(pr2.new_advance_total), 100.0)
		self.assertEqual(get_contract_advance_balance(c.name), Decimal("100.00"))
		self.assertEqual(flt(frappe.db.get_value("Debt Ledger Entry", dle2, "outstanding_amount")), 40.0)

		# Paying part of February still blocks March in the same monthly series.
		_mb3, dle3 = self._make_bill(c.name, 2026, "March", "2026-03-01", "2026-03-31")
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc({
				"doctype": "Payment Receipt",
				"service_contract": c.name,
				"payment_date": "2026-04-20",
				"mode_of_payment": "Cash",
				"payment_items": [{"debt_ledger_entry": dle3, "amount": 100}],
			}).insert()
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle2, "outstanding_amount"), 40)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle3, "outstanding_amount"), 100)

		# 6. Reversible cancellation with reason restores DLE and reverses the explicit deposit
		cancel_payment_receipt_with_reason(pr2.name, "Cashier correction before close")
		self.assertEqual(flt(frappe.db.get_value("Debt Ledger Entry", dle2, "outstanding_amount")), 100.0)
		self.assertEqual(get_contract_advance_balance(c.name), Decimal("0.00"))

	# ------------------------------------------------------------------
	# §3: Advances (FIFO, auto & manual, tariff change, transfer, refund, renunciation)
	# ------------------------------------------------------------------
	def test_03_monthly_advance_fifo_conversion_transfer_refund_and_renunciation(self):
		st = self._make_service_type("Adv")
		cat = self._make_category("Adv", st.name)
		self._make_recurring_rate(st.name, cat.name, 100, effective_from="2026-01-01")
		c1 = self._make_contract(start_date="2026-02-01")
		cs1 = self._make_contract_service(c1.name, st.name, cat.name, start_date="2026-02-01")
		# Second contract belonging to DIFFERENT subscriber with pending debt
		c2 = self._make_contract(start_date="2026-01-01")
		cs2 = self._make_contract_service(c2.name, st.name, cat.name)
		_c2_mb, c2_dle = self._make_bill(c2.name, 2026, "January", "2026-01-01", "2026-01-31")

		pr_a1 = self._deposit_advance(c1.name, "2026-01-05")
		pr_a2 = self._deposit_advance(c1.name, "2026-01-06")
		self.assertEqual(get_contract_advance_balance(c1.name), Decimal("200.00"))
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", c2_dle, "outstanding_amount"), 100)
		self._make_recurring_rate(st.name, cat.name, 140, effective_from="2026-02-01")

		_mb_feb, dle_feb = self._make_bill(c1.name, 2026, "February", "2026-02-01", "2026-02-28")
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle_feb,
			["advance_applied_amount", "outstanding_amount"]), (140, 0))
		lots = frappe.get_all(
			"Advance Ledger Entry",
			filters={"service_contract": c1.name, "entry_kind": "Credit"},
			fields=["origin_payment_receipt", "remaining_amount"],
			order_by="posting_datetime asc, name asc",
		)
		self.assertEqual([(r.origin_payment_receipt, r.remaining_amount) for r in lots],
			[(pr_a1.name, 0), (pr_a2.name, 60)])

		_mb_mar, dle_mar = self._make_bill(c1.name, 2026, "March", "2026-03-01", "2026-03-31")
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle_mar,
			["advance_applied_amount", "outstanding_amount"]), (60, 80))
		self.assertEqual(get_contract_advance_balance(c1.name), 0)

		self._deposit_advance(c1.name, "2026-03-01")
		_fine, dle_fine = self._make_fine(c1.name, cs1.name, 50, posting_date="2026-03-02")
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle_fine, "outstanding_amount"), 50)
		operation = {
			"doctype": "Advance Operation", "operation_type": "Application",
			"service_contract": c1.name, "posting_date": "2026-03-03",
			"allocations": [{"debt_ledger_entry": dle_fine, "applied_amount": 50}],
			"reason": "Subscriber requested payment of the fine",
		}
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(operation).insert()
		for request in (
			{"use_available_advance": 1, "payment_items": [{"debt_ledger_entry": dle_fine, "amount": 50}]},
			{"payment_items": [{"debt_ledger_entry": dle_fine, "amount": 50, "requested_advance_amount": 50}]},
		):
			with self.assertRaises(frappe.ValidationError):
				frappe.get_doc({
					"doctype": "Payment Receipt", "service_contract": c1.name, "mode_of_payment": "Cash", **request,
				}).insert()
		authorized = {**operation, "authorization_reference": "Subscriber requested in person"}
		with self.assertRaisesRegex(frappe.ValidationError, "Convert monthly advances"):
			frappe.get_doc(authorized).insert()
		conversion = frappe.get_doc({
			"doctype": "Advance Operation", "operation_type": "Conversion", "service_contract": c1.name,
			"authorization_reference": "Subscriber requested in person", "reason": "Prepare payment of the fine",
			"amount": 50,
		}).insert().submit()
		self.assertEqual(get_contract_advance_balance(c1.name), 90)
		self.assertEqual(get_contract_available_credit_balance(c1.name), 50)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle_fine, "outstanding_amount"), 50)
		payment = {
			"doctype": "Payment Receipt", "service_contract": c1.name, "payment_date": "2026-03-03",
			"mode_of_payment": "Cash", "payment_items": [{"debt_ledger_entry": dle_fine, "amount": 50}],
		}
		frappe.db.set_value("Debt Ledger Entry", dle_fine, "is_reserved", 1)
		with self.assertRaisesRegex(frappe.ValidationError, "reserved"):
			frappe.get_doc(payment).insert()
		frappe.db.set_value("Debt Ledger Entry", dle_fine, "is_reserved", 0)
		apply_receipt = frappe.get_doc(payment).insert().submit().reload()
		self.assertEqual((apply_receipt.total_settled, apply_receipt.available_credit_applied,
			apply_receipt.net_cash_retained, apply_receipt.cash_received_amount), (50, 50, 0, 0))
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle_fine,
			["paid_amount", "advance_applied_amount", "outstanding_amount"]), (50, 0, 0))
		frappe.db.savepoint("cancel_consumed_conversion")
		with self.assertRaisesRegex(frappe.ValidationError, "consumed"):
			conversion.cancel()
		frappe.db.rollback(save_point="cancel_consumed_conversion")
		cancel_payment_receipt_with_reason(apply_receipt.name, "Restore the lot")
		self.assertEqual(get_contract_available_credit_balance(c1.name), 50)
		frappe.get_doc("Advance Operation", conversion.name).cancel()
		self.assertEqual(get_contract_advance_balance(c1.name), 140)
		conversion = frappe.get_doc({
			"doctype": "Advance Operation", "operation_type": "Conversion", "service_contract": c1.name,
			"authorization_reference": "Subscriber requested in person", "reason": "Prepare payment of the fine",
			"amount": 50,
		}).insert().submit()
		frappe.get_doc(payment).insert().submit()
		self._set_collections_settings(
			allow_balance_transfer=1, allow_third_party_transfer=1, allow_partial_balance_transfer=1,
		)

		# Transfer 40 to c2 (different subscriber!) -> atomic, NEVER auto-settles c2's existing debt!
		op_tr = frappe.get_doc(
			{
				"doctype": "Advance Operation",
				"operation_type": "Transfer",
				"service_contract": c1.name,
				"destination_contract": c2.name,
				"posting_date": "2026-03-03",
				"amount": 40,
				"authorization_reference": "AUTH-TR-1",
				"reason": "Cross-subscriber transfer",
			}
		).insert()
		op_tr.submit()
		self.assertEqual(get_contract_advance_balance(c1.name), Decimal("50.00"))
		self.assertEqual(get_contract_advance_balance(c2.name), 0)
		self.assertEqual(get_contract_available_credit_balance(c2.name), Decimal("40.00"))
		self.assertEqual(flt(frappe.db.get_value("Debt Ledger Entry", c2_dle, "outstanding_amount")), 100.0)

		# Refund 30 with treasury_reference and Renunciation 20 with no_cash_outflow_acknowledged
		op_ref = frappe.get_doc(
			{
				"doctype": "Advance Operation",
				"operation_type": "Refund",
				"service_contract": c1.name,
				"posting_date": "2026-03-04",
				"amount": 30,
				"authorization_reference": "AUTH-RF-1",
				"treasury_reference": "TR-VOUCHER-001",
				"reason": "Subscriber refund",
			}
		).insert()
		op_ref.submit()
		self.assertEqual(get_contract_advance_balance(c1.name), Decimal("20.00"))

		op_ren = frappe.get_doc(
			{
				"doctype": "Advance Operation",
				"operation_type": "Renunciation",
				"service_contract": c1.name,
				"posting_date": "2026-03-04",
				"amount": 20,
				"no_cash_outflow_acknowledged": 1,
				"authorization_reference": "AUTH-RN-1",
				"reason": "Subscriber written waiver",
			}
		).insert()
		op_ren.submit()
		self.assertEqual(get_contract_advance_balance(c1.name), Decimal("0.00"))

		# Cannot create negative balance
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Advance Operation",
					"operation_type": "Transfer",
					"service_contract": c1.name,
					"destination_contract": c2.name,
					"posting_date": "2026-03-04",
					"amount": 1,
					"authorization_reference": "AUTH-OVER",
					"reason": "Overdraw",
				}
			).insert()

	def test_credit_payment_preview_manual_split_and_new_monthly_advance(self):
		service_type = self._make_service_type("ManualCredit")
		category = self._make_category("ManualCredit", service_type.name)
		self._make_recurring_rate(service_type.name, category.name, 100)
		contract = self._make_contract()
		self._make_contract_service(contract.name, service_type.name, category.name)
		_, first = self._make_bill(contract.name, 2026, "January", "2026-01-01", "2026-01-31")
		deposit = self._deposit_advance(contract.name, "2026-02-01")
		self._balance_operation(contract.name, "Conversion", 100).submit()
		_, second = self._make_bill(contract.name, 2026, "February", "2026-02-01", "2026-02-28")
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", second,
			["outstanding_amount", "advance_applied_amount"]), (100, 0))
		self.assertEqual(get_contract_available_credit_balance(contract.name), 100)
		values = {
			"doctype": "Payment Receipt", "service_contract": contract.name,
			"payment_date": "2026-03-15", "mode_of_payment": "Cash",
		}
		with self.assertRaisesRegex(frappe.ValidationError, "Add at least one"):
			frappe.get_doc(values).insert()
		payment = {
			**values, "payment_items": [{"debt_ledger_entry": first, "amount": 100}],
			**self._advance_selection(contract.name, "2026-03-15"),
		}
		quote = preview_payment_receipt({**payment, "requested_available_credit": 1})
		self.assertEqual((quote["available_credit_applied"], quote["net_cash_retained"]), (100, 100))
		self._set_collections_settings(available_credit_application="Manual")
		with self.assertRaisesRegex(frappe.ValidationError, "between zero and"):
			preview_payment_receipt({**payment, "requested_available_credit": 101})
		quote = preview_payment_receipt({**payment, "requested_available_credit": 35})
		self.assertEqual((quote["available_credit_applied"], quote["net_cash_retained"],
			quote["remaining_available_credit"], quote["new_advance_total"]), (35, 165, 65, 100))
		self.assertEqual(get_contract_available_credit_balance(contract.name), 100)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", first, "outstanding_amount"), 100)
		receipt = frappe.get_doc({**payment, "requested_available_credit": 35}).insert().submit().reload()
		self.assertEqual((receipt.total_settled, receipt.total_to_pay, receipt.cash_received_amount), (100, 200, 165))
		self.assertEqual(get_contract_advance_balance(contract.name), 100)
		debit = frappe.db.get_value("Advance Ledger Entry",
			{"reference_name": receipt.name, "movement_type": "Credit Application"},
			["origin_payment_receipt", "amount", "debt_ledger_entry"])
		self.assertEqual(debit, (deposit.name, 35, first))
		report_row = next(row for row in daily_collection({"from_date": "2026-03-15", "to_date": "2026-03-15"})
			if row["name"] == receipt.name)
		self.assertEqual((report_row["net_cash_received"], report_row["available_credit_applied"],
			report_row["total_settled"], report_row["new_advances_received"]), (165, 35, 100, 100))
		cancel_payment_receipt_with_reason(receipt.name, "Restore the submitted split")
		self.assertEqual((get_contract_advance_balance(contract.name),
			get_contract_available_credit_balance(contract.name)), (0, 100))

	def test_transfer_policy_staleness_mixed_lots_and_refund_reversal(self):
		service_type = self._make_service_type("BalanceTransfers")
		category = self._make_category("BalanceTransfers", service_type.name)
		self._make_recurring_rate(service_type.name, category.name, 100)
		subscriber = self._make_subscriber()
		source = self._make_contract(subscriber=subscriber)
		same_owner = self._make_contract(subscriber=subscriber)
		other_owner = self._make_contract()
		self._make_contract_service(source.name, service_type.name, category.name)
		deposit = self._deposit_advance(source.name, "2026-01-04")
		self._balance_operation(source.name, "Conversion", 40).submit()
		with self.assertRaisesRegex(frappe.ValidationError, "transfers are disabled"):
			self._balance_operation(source.name, "Transfer", 100, destination_contract=same_owner.name)
		with self.assertRaisesRegex(frappe.ValidationError, "at least one allowed destination"):
			self._set_collections_settings(allow_balance_transfer=1)
		self._set_collections_settings(allow_balance_transfer=1, allow_own_contract_transfer=1)
		with self.assertRaisesRegex(frappe.ValidationError, "not authorized"):
			self._balance_operation(source.name, "Transfer", 100, destination_contract=other_owner.name)
		with self.assertRaisesRegex(frappe.ValidationError, "Partial transfers are disabled"):
			self._balance_operation(source.name, "Transfer", 80, destination_contract=same_owner.name)

		draft = self._balance_operation(source.name, "Transfer", 100, destination_contract=same_owner.name)
		self._balance_operation(source.name, "Conversion", 10).submit()
		with self.assertRaisesRegex(frappe.ValidationError, "Available balances changed"):
			draft.submit()
		draft.reload().save().submit()
		self.assertEqual((get_contract_advance_balance(same_owner.name),
			get_contract_available_credit_balance(same_owner.name)), (0, 100))
		received = frappe.get_all("Advance Ledger Entry", filters={
			"reference_name": draft.name, "movement_type": "Transfer In",
		}, fields=["amount", "origin_payment_receipt", "source_credit_entry"])
		self.assertEqual(sorted(lot.amount for lot in received), [10, 40, 50])
		self.assertTrue(all(lot.origin_payment_receipt == deposit.name and lot.source_credit_entry for lot in received))

		refund = self._balance_operation(same_owner.name, "Refund", 15, source_balance_type="Available Credit").submit()
		self.assertEqual(refund.cash_outflow, 15)
		frappe.db.savepoint("cancel_consumed_transfer")
		with self.assertRaisesRegex(frappe.ValidationError, "consumed"):
			draft.cancel()
		frappe.db.rollback(save_point="cancel_consumed_transfer")
		refund.cancel()
		draft.reload().cancel()
		self.assertEqual((get_contract_advance_balance(source.name),
			get_contract_available_credit_balance(source.name), get_contract_available_credit_balance(same_owner.name)),
			(50, 50, 0))
		settings = self._set_collections_settings(allow_balance_transfer=0, allow_partial_balance_transfer=1)
		self.assertFalse(any((settings.allow_own_contract_transfer,
			settings.allow_third_party_transfer, settings.allow_partial_balance_transfer)))

	def test_historical_manual_application_can_reverse_without_reclassifying_older_lots(self):
		from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import apply_dle_settlement

		service_type = self._make_service_type("HistoricalApplication")
		category = self._make_category("HistoricalApplication", service_type.name)
		self._make_recurring_rate(service_type.name, category.name, 100)
		contract = self._make_contract()
		service = self._make_contract_service(contract.name, service_type.name, category.name)
		deposit = self._deposit_advance(contract.name, "2026-01-05")
		_, debt = self._make_fine(contract.name, service.name, 30)
		lot = frappe.db.get_value("Advance Ledger Entry", {"reference_name": deposit.name}, "name")
		frappe.db.set_value("Advance Ledger Entry", lot, {"balance_type": "", "remaining_amount": 70})
		legacy = frappe.get_doc({
			"doctype": "Advance Operation", "name": f"OLD-APPLICATION-{self.tag}",
			"docstatus": 1, "operation_type": "Application", "service_contract": contract.name,
			"status": "Executed", "amount": 30, "reason": "Previously authorized application",
			"authorization_reference": "Archived authorization",
			"allocations": [{"debt_ledger_entry": debt, "applied_amount": 30}],
		})
		legacy.db_insert()
		legacy.allocations[0].db_insert()
		frappe.get_doc({
			"doctype": "Advance Ledger Entry", "name": f"OLD-DEBIT-{self.tag}",
			"service_contract": contract.name, "subscriber": contract.subscriber,
			"entry_kind": "Debit", "movement_type": "Manual Application",
			"reference_doctype": "Advance Operation", "reference_name": legacy.name, "source_credit_entry": lot,
			"origin_payment_receipt": deposit.name, "debt_ledger_entry": debt, "amount": 30,
			"pool_balance_after": 70, "posting_datetime": "2026-02-05", "posting_date": "2026-02-05",
			"period": "02-2026", "actor_user": "Administrator", "authorized_destination": "Monthly Fee Only",
		}).db_insert()
		apply_dle_settlement(debt, advance_delta=Decimal(30))
		record_advance_credit(contract.name, 10, "Surplus Retained", "Payment Receipt", deposit.name)
		self.assertEqual(get_contract_balance_breakdown(contract.name), {
			"Monthly Advance": Decimal(70), "Available Credit": Decimal(0), None: Decimal(10),
		})
		legacy.reload().cancel()
		self.assertEqual(frappe.db.get_value("Advance Ledger Entry", lot, ["balance_type", "remaining_amount"]),
			("", 100))
		self.assertEqual(get_contract_advance_balance(contract.name), 100)
		self.assertEqual(get_contract_available_credit_balance(contract.name), 0)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "outstanding_amount"), 30)

	# ------------------------------------------------------------------
	# §4: Down payment, reservations, no debt duplication, expiry, atomic rollback
	# ------------------------------------------------------------------
	def test_04_down_payment_reservations_no_duplication_expiry_and_rollback(self):
		st = self._make_service_type("Res")
		cat = self._make_category("Res", st.name)
		self._make_recurring_rate(st.name, cat.name, 6000)
		c = self._make_contract()
		self._make_contract_service(c.name, st.name, cat.name)

		_mb1, dle1 = self._make_bill(c.name, 2026, "January", "2026-01-01", "2026-01-31")
		_mb2, dle2 = self._make_bill(c.name, 2026, "February", "2026-02-01", "2026-02-28")
		_mb3, dle3 = self._make_bill(c.name, 2026, "March", "2026-03-01", "2026-03-31")
		# dle1 + dle2 = 12,000; dle3 = 6,000 stays unreserved

		# 1. Required down payment with 0% minimum still requires >= 0.01 (rejects 0)
		self._set_collections_settings(require_down_payment=1, minimum_down_payment_percentage=0, down_payment_validity_days=5)
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Debt Refinancing",
					"service_contract": c.name,
					"posting_date": "2026-04-01",
					"start_payment_date": "2026-05-01",
					"installments": 4,
					"down_payment": 0,
					"settled_debts": [{"debt_ledger_entry": dle1}, {"debt_ledger_entry": dle2}],
				}
			).insert()

		# 2. Required 10% minimum on 12,000 -> 1,200.00 (rejects 1,199.99; ROUND_CEILING precision test)
		self._set_collections_settings(require_down_payment=1, minimum_down_payment_percentage=10, down_payment_validity_days=5)
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Debt Refinancing",
					"service_contract": c.name,
					"posting_date": "2026-04-01",
					"start_payment_date": "2026-05-01",
					"installments": 4,
					"down_payment": 1199.99,
					"settled_debts": [{"debt_ledger_entry": dle1}, {"debt_ledger_entry": dle2}],
				}
			).insert()

		# Submit proposal with 1,200 down payment -> Pending Down Payment, reserves dle1 & dle2, ZERO debt duplication!
		total_emitted_before = sum(
			flt(x.outstanding_amount)
			for x in frappe.get_all("Debt Ledger Entry", filters={"service_contract": c.name}, fields=["outstanding_amount"])
		)
		self.assertEqual(total_emitted_before, 18000.0)

		ref = frappe.get_doc(
			{
				"doctype": "Debt Refinancing",
				"service_contract": c.name,
				"posting_date": "2026-04-01",
				"start_payment_date": "2026-05-01",
				"installments": 4,
				"down_payment": 1200,
				"settled_debts": [{"debt_ledger_entry": dle1}, {"debt_ledger_entry": dle2}],
			}
		).insert()
		ref.submit()
		ref.reload()
		self.assertEqual(ref.status, "Pending Down Payment")

		# Total emitted debt is STILL 18,000 (12,000 reserved + 6,000 unreserved) — NO duplication!
		total_emitted_after = sum(
			flt(x.outstanding_amount)
			for x in frappe.get_all("Debt Ledger Entry", filters={"service_contract": c.name}, fields=["outstanding_amount"])
		)
		self.assertEqual(total_emitted_after, 18000.0)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle1, "is_reserved"), 1)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle3, "is_reserved"), 0)

		# Ordinary payment on reserved dle1 MUST be rejected
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Payment Receipt",
					"service_contract": c.name,
					"payment_date": "2026-04-02",
					"mode_of_payment": "Cash",
					"payment_items": [{"debt_ledger_entry": dle1, "amount": 6000}],
				}
			).insert()

		# Monthly advances require an explicit conversion before financing settlement.
		self._deposit_advance(c.name, "2026-04-02")
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Payment Receipt",
					"service_contract": c.name,
					"payment_date": "2026-04-02",
					"mode_of_payment": "Cash",
					"refinancing_operation_type": "Down Payment Formalization",
					"debt_refinancing": ref.name,
					"use_available_advance": 1,
					"cash_received_amount": 0,
				}
			).insert()

		# Synchronous expiration without scheduler: force expires_at in the past -> expires & releases reservation!
		frappe.db.set_value("Debt Refinancing", ref.name, "down_payment_expires_at", datetime(2020, 1, 1, 0, 0, 0))
		expired = expire_overdue_proposals(c.name)
		self.assertIn(ref.name, expired)
		ref.reload()
		self.assertEqual(ref.status, "Expired")
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle1, "is_reserved"), 0)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle2, "is_reserved"), 0)

		# Formalizing an expired proposal is rejected
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Payment Receipt",
					"service_contract": c.name,
					"payment_date": "2026-04-02",
					"mode_of_payment": "Cash",
					"refinancing_operation_type": "Down Payment Formalization",
					"debt_refinancing": ref.name,
					"cash_received_amount": 1200,
				}
			).insert()

	# ------------------------------------------------------------------
	# §5: Refinancing 3 modalities + independent French formula + progressive gen + 28/29/30/31 dates
	# ------------------------------------------------------------------
	def test_05_refinancing_three_modalities_independent_french_formula_progressive_and_dates(self):
		# 1. Independent French amortization verification
		principal = Decimal("10000.00")
		annual_rate = Decimal("18.0")  # 1.5% monthly
		n = 12
		expected_pmt = _independent_french_payment(principal, annual_rate, n)
		sched_red = compute_amortization_schedule(principal, n, "Reducing Balance", annual_rate, date(2026, 1, 31), 15)
		self.assertEqual(len(sched_red), n)
		self.assertEqual(sum(r["principal_amount"] for r in sched_red), principal)
		self.assertEqual(sched_red[-1]["closing_principal"], Decimal("0.00"))
		# Every ordinary installment (1..n-1) equals independent PMT formula
		for row in sched_red[:-1]:
			self.assertEqual(row["installment_amount"], expected_pmt)
		# Anchor day 31 across Jan->Feb(28)->Mar(31)->Apr(30) without drift!
		self.assertEqual(sched_red[0]["scheduled_generation_date"], date(2026, 1, 31))
		self.assertEqual(sched_red[1]["scheduled_generation_date"], date(2026, 2, 28))
		self.assertEqual(sched_red[2]["scheduled_generation_date"], date(2026, 3, 31))
		self.assertEqual(sched_red[3]["scheduled_generation_date"], date(2026, 4, 30))
		# Leap year Feb 29 preservation
		self.assertEqual(add_months_anchored(date(2024, 1, 31), 1, 31), date(2024, 2, 29))

		# 2. Flat Interest and No Interest exact sums
		sched_flat = compute_amortization_schedule(Decimal("1200.00"), 6, "Flat Interest", Decimal("24.0"), date(2026, 5, 1), 10)
		self.assertEqual(sum(r["principal_amount"] for r in sched_flat), Decimal("1200.00"))
		self.assertEqual(sum(r["interest_amount"] for r in sched_flat), Decimal("144.00"))  # 2%/mo * 6 * 1200 = 144

		sched_no = compute_amortization_schedule(Decimal("100.00"), 3, "No Interest", Decimal("0"), date(2026, 5, 1), 10)
		self.assertEqual([r["principal_amount"] for r in sched_no], [Decimal("33.33"), Decimal("33.33"), Decimal("33.34")])
		self.assertEqual(sum(r["interest_amount"] for r in sched_no), Decimal("0.00"))

		# 3. Progressive generation, max 1 Active per contract, late catch-up due_date protection, idempotency
		st = self._make_service_type("Ref")
		cat = self._make_category("Ref", st.name)
		self._make_recurring_rate(st.name, cat.name, 500)
		c = self._make_contract()
		self._make_contract_service(c.name, st.name, cat.name)
		_mb1, dle1 = self._make_bill(c.name, 2026, "January", "2026-01-01", "2026-01-31")
		_mb2, dle2 = self._make_bill(c.name, 2026, "February", "2026-02-01", "2026-02-28")

		self._set_collections_settings(installment_due_days=15, require_down_payment=0)
		ref = frappe.get_doc(
			{
				"doctype": "Debt Refinancing",
				"service_contract": c.name,
				"posting_date": "2026-03-01",
				"start_payment_date": "2026-04-01",
				"installments": 4,
				"down_payment": 0,
				"interest_modality": "Reducing Balance",
				"annual_interest_rate": 12.0,
				"settled_debts": [{"debt_ledger_entry": dle1}],
			}
		).insert()
		ref.submit()
		ref.reload()
		self.assertEqual(ref.status, "Active")

		# Zero upfront Refinancing Installment DLEs!
		self.assertEqual(
			frappe.db.count("Debt Ledger Entry", {"reference_doctype": "Debt Refinancing", "reference_name": ref.name}),
			0,
		)

		# Max 1 active agreement per contract (2nd non-restructuring agreement rejected!)
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Debt Refinancing",
					"service_contract": c.name,
					"posting_date": "2026-03-02",
					"start_payment_date": "2026-04-02",
					"installments": 2,
					"settled_debts": [{"debt_ledger_entry": dle2}],
				}
			).insert()

		# Late catch-up on 2026-04-20 for 2026-04-01 installment -> due_date = 2026-04-20 + 15 = 2026-05-05 (never penalizes!)
		gen1 = generate_due_installments(as_of_date=date(2026, 4, 20), refinancing_name=ref.name)
		self.assertEqual(gen1["generated_count"], 1)
		self.assertEqual(gen1["generated"][0]["due_date"], "2026-05-05")
		dle_inst1 = frappe.get_doc("Debt Ledger Entry", gen1["generated"][0]["debt_ledger_entry"])
		self.assertEqual(dle_inst1.billing_period, "04-2026")
		self.assertEqual(dle_inst1.scheduled_period, "04-2026")

		# Idempotency: re-running generates 0 duplicates
		gen2 = generate_due_installments(as_of_date=date(2026, 4, 20), refinancing_name=ref.name)
		self.assertEqual(gen2["generated_count"], 0)

	# ------------------------------------------------------------------
	# §6: Early installments, capital payments (Reduce Term & Reduce Installment), early settlement & proportional accrual
	# ------------------------------------------------------------------
	def test_06_early_installments_capital_payments_early_settlement_and_revisions(self):
		st = self._make_service_type("Early")
		cat = self._make_category("Early", st.name)
		self._make_recurring_rate(st.name, cat.name, 1200)
		c = self._make_contract()
		self._make_contract_service(c.name, st.name, cat.name)
		_mb, dle1 = self._make_bill(c.name, 2026, "January", "2026-01-01", "2026-01-31")
		self._deposit_advance(c.name, "2026-02-01")
		self._deposit_advance(c.name, "2026-02-02")
		self._balance_operation(c.name, "Conversion", 1500).submit()

		ref = frappe.get_doc(
			{
				"doctype": "Debt Refinancing",
				"service_contract": c.name,
				"posting_date": "2026-02-01",
				"start_payment_date": "2026-03-01",
				"installments": 6,
				"down_payment": 0,
				"interest_modality": "Reducing Balance",
				"annual_interest_rate": 24.0,  # 2%/month
				"settled_debts": [{"debt_ledger_entry": dle1}],
			}
		).insert()
		ref.submit()
		ref.reload()

		# 1. Early installment payment of installment #1 (eliminates unaccrued future interest, never regenerated!)
		pr_early = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": c.name,
				"payment_date": "2026-02-10",
				"mode_of_payment": "Cash",
				"refinancing_operation_type": "Early Installment Payment",
				"debt_refinancing": ref.name,
				"early_installments": [{"installment_number": 1}],
			}
		).insert()
		pr_early.submit()
		self.assertEqual((pr_early.refinancing_credit_applied, pr_early.net_cash_retained),
			(pr_early.refinancing_operation_amount, 0))
		ref.reload()
		self.assertEqual(ref.amortization_schedule[0].status, "Paid")
		self.assertEqual(ref.amortization_schedule[0].is_early_generated, 1)
		# Running generator on 2026-03-01 must NOT regenerate installment #1
		self.assertEqual(generate_due_installments(as_of_date=date(2026, 3, 1), refinancing_name=ref.name)["generated_count"], 0)

		# 2. Extraordinary Capital Payment (Reduce Term) on 2026-03-10 -> does NOT mark installment #2 (2026-04-01) paid!
		unissued_before_cap = Decimal(str(ref.unissued_principal))
		previous_installment = ref.amortization_schedule[1].installment_amount
		pr_cap = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": c.name,
				"payment_date": "2026-03-10",
				"mode_of_payment": "Cash",
				"refinancing_operation_type": "Capital Payment",
				"debt_refinancing": ref.name,
				"refinancing_operation_amount": 300.0,
				"capital_recalculation_mode": "Reduce Term",
				"cash_received_amount": 300.0,
			}
		).insert()
		pr_cap.submit()
		self.assertEqual((pr_cap.refinancing_credit_applied, pr_cap.net_cash_retained), (300, 0))
		ref.reload()
		self.assertEqual(Decimal(str(ref.unissued_principal)), (unissued_before_cap - Decimal("300.00")).quantize(Decimal("0.01")))
		pending_rows = [r for r in ref.amortization_schedule if r.status == "Pending Generation"]
		self.assertLess(len(pending_rows), 5)  # Term reduced!
		self.assertEqual(getdate(pending_rows[0].scheduled_generation_date), date(2026, 4, 1))
		self.assertTrue(all(row.installment_amount == previous_installment for row in pending_rows[:-1]))
		self.assertLessEqual(pending_rows[-1].installment_amount, previous_installment)

		# Emit installment #2 on 2026-04-01 -> priority guard blocks early settlement while emitted installment #2 is unpaid!
		gen2 = generate_due_installments(as_of_date=date(2026, 4, 1), refinancing_name=ref.name)
		self.assertEqual(gen2["generated_count"], 1)
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Payment Receipt",
					"service_contract": c.name,
					"payment_date": "2026-04-05",
					"mode_of_payment": "Cash",
					"refinancing_operation_type": "Early Full Settlement",
					"debt_refinancing": ref.name,
				}
			).insert()

		# Pay emitted installment #2 first, then execute Early Full Settlement on 2026-04-16 (15/30 days proportional accrual!)
		inst2_dle = gen2["generated"][0]["debt_ledger_entry"]
		inst2_amt = gen2["generated"][0]["amount"]
		pr_i2 = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": c.name,
				"payment_date": "2026-04-05",
				"mode_of_payment": "Cash",
				"payment_items": [{"debt_ledger_entry": inst2_dle, "amount": inst2_amt}],
			}
		).insert()
		pr_i2.submit()
		self.assertEqual((pr_i2.available_credit_applied, pr_i2.net_cash_retained), (inst2_amt, 0))
		ref.reload()

		unissued_p_pre = Decimal(str(ref.unissued_principal))
		expected_accrued = compute_proportional_accrued_interest(ref, date(2026, 4, 16))
		# 15 elapsed days / 30 real days of April * (unissued_p * 2%)
		manual_accrued = ((unissued_p_pre * Decimal("0.02")) * Decimal("15") / Decimal("30")).quantize(
			Decimal("0.01"), rounding=ROUND_HALF_UP
		)
		self.assertEqual(expected_accrued, manual_accrued)

		pr_settle = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": c.name,
				"payment_date": "2026-04-16",
				"mode_of_payment": "Cash",
				"refinancing_operation_type": "Early Full Settlement",
				"debt_refinancing": ref.name,
			}
		).insert()
		pr_settle.submit()
		self.assertEqual((pr_settle.refinancing_credit_applied, pr_settle.net_cash_retained),
			(pr_settle.refinancing_operation_amount, 0))
		before_reversal = get_contract_available_credit_balance(c.name)
		ref.reload()
		self.assertEqual(ref.status, "Completed")
		self.assertEqual(flt(ref.unissued_principal), 0.0)
		self.assertGreaterEqual(len(ref.revisions), 4)

		# Reversing early settlement restores Active status & unissued principal!
		cancel_payment_receipt_with_reason(pr_settle.name, "Subscriber reversed settlement")
		self.assertEqual(get_contract_available_credit_balance(c.name),
			before_reversal + Decimal(str(pr_settle.refinancing_credit_applied)))
		ref.reload()
		self.assertEqual(ref.status, "Active")
		self.assertEqual(Decimal(str(ref.unissued_principal)), unissued_p_pre)

	# ------------------------------------------------------------------
	# §7: Restructuring, capitalization toggle, StaleRefinancingProposalError, revalidation
	# ------------------------------------------------------------------
	def test_07_restructuring_capitalization_stale_proposal_and_revalidation(self):
		st = self._make_service_type("Restr")
		cat = self._make_category("Restr", st.name)
		self._make_recurring_rate(st.name, cat.name, 1000)
		c = self._make_contract()
		self._make_contract_service(c.name, st.name, cat.name)
		_mb1, dle1 = self._make_bill(c.name, 2026, "January", "2026-01-01", "2026-01-31")
		_mb2, dle2 = self._make_bill(c.name, 2026, "February", "2026-02-01", "2026-02-28")

		# First active refinancing on dle1
		ref1 = frappe.get_doc(
			{
				"doctype": "Debt Refinancing",
				"service_contract": c.name,
				"posting_date": "2026-03-01",
				"start_payment_date": "2026-04-01",
				"installments": 4,
				"down_payment": 0,
				"interest_modality": "Reducing Balance",
				"annual_interest_rate": 24.0,
				"settled_debts": [{"debt_ledger_entry": dle1}],
			}
		).insert()
		ref1.submit()
		ref1.reload()

		# Capitalization disabled -> requesting capitalize_accrued_interest=1 must fail
		self._set_collections_settings(
			require_down_payment=1,
			minimum_down_payment_percentage=10,
			down_payment_validity_days=10,
			allow_interest_capitalization_on_restructuring=0,
		)
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Debt Refinancing",
					"service_contract": c.name,
					"is_restructuring": 1,
					"previous_refinancing": ref1.name,
					"capitalize_interest": 1,
					"posting_date": "2026-03-16",
					"start_payment_date": "2026-04-16",
					"installments": 5,
					"down_payment": 300,
					"interest_modality": "Reducing Balance",
					"annual_interest_rate": 12.0,
					"settled_debts": [{"debt_ledger_entry": dle2}],
				}
			).insert()

		# Capitalization enabled-not-selected -> separate non-capitalized interest (no interest on interest!)
		self._set_collections_settings(allow_interest_capitalization_on_restructuring=1)
		ref2 = frappe.get_doc(
			{
				"doctype": "Debt Refinancing",
				"service_contract": c.name,
				"is_restructuring": 1,
				"previous_refinancing": ref1.name,
				"capitalize_interest": 0,
				"posting_date": "2026-03-16",
				"start_payment_date": "2026-04-16",
				"installments": 5,
				"down_payment": 300,
				"interest_modality": "Reducing Balance",
				"annual_interest_rate": 12.0,
				"settled_debts": [{"debt_ledger_entry": dle2}],
			}
		).insert()
		ref2.submit()
		ref2.reload()
		self.assertEqual(ref2.status, "Pending Down Payment")
		self.assertGreater(flt(ref2.non_capitalized_interest_total), 0.0)
		self.assertEqual(flt(ref2.unissued_non_capitalized_interest), 0.0)  # Not active until formalized!
		ref1.reload()
		self.assertEqual(ref1.status, "Active")  # Prior stays Active while ref2 is Pending Down Payment!

		# Material change on ref1 during Pending Down Payment (generating ordinary installment #1 on 2026-04-01)
		gen_during = generate_due_installments(as_of_date=date(2026, 4, 1), refinancing_name=ref1.name)
		self.assertEqual(gen_during["generated_count"], 1)

		# Formalizing stale ref2 MUST raise StaleRefinancingProposalError!
		with self.assertRaises(StaleRefinancingProposalError):
			pr_stale = frappe.get_doc(
				{
					"doctype": "Payment Receipt",
					"service_contract": c.name,
					"payment_date": "2026-04-02",
					"mode_of_payment": "Cash",
					"refinancing_operation_type": "Down Payment Formalization",
					"debt_refinancing": ref2.name,
					"cash_received_amount": flt(ref2.down_payment),
				}
			).insert()
			pr_stale.submit()

		# Revalidate proposal -> updates hash & balances, then formalize atomically -> ref1 becomes Restructured (docstatus=1)!
		revalidate_proposal(ref2.name, evaluation_date="2026-04-02")
		ref2.reload()
		pr_ok = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": c.name,
				"payment_date": "2026-04-02",
				"mode_of_payment": "Cash",
				"refinancing_operation_type": "Down Payment Formalization",
				"debt_refinancing": ref2.name,
				"cash_received_amount": flt(ref2.down_payment),
			}
		).insert()
		pr_ok.submit()
		ref1.reload()
		ref2.reload()
		self.assertEqual(ref1.docstatus, 1)
		self.assertEqual(ref1.status, "Restructured")
		self.assertEqual(ref2.status, "Active")
		self.assertGreater(flt(ref2.unissued_non_capitalized_interest), 0.0)

	# ------------------------------------------------------------------
	# §8: Suspensions, Reconnections, Contract Closure, Post-Commit Events, RBAC, XSS
	# ------------------------------------------------------------------
	def test_08_suspensions_reconnections_closure_events_rbac_and_xss(self):
		reconn_type = get_native_charge_type("Reconnection")
		self._make_charge_rate(reconn_type, 250, scope="General", suspension_reason="Arrears", effective_from="2026-01-01")
		st = self._make_service_type(
			"GovInt",
			min_overdue_monthly_count=1,
			grace_period_days=0,
			reconnection_charge_on_arrears=1,
		)
		cat = self._make_category("GovInt", st.name)
		self._make_recurring_rate(st.name, cat.name, 100)
		c = self._make_contract()
		cs = self._make_contract_service(c.name, st.name, cat.name)
		_mb1, dle1 = self._make_bill(c.name, 2026, "January", "2026-01-01", "2026-01-31", due_date="2026-02-10")

		# Schedule suspension on Monday 2026-02-16
		cycle = frappe.get_doc(
			{
				"doctype": "Service Status Cycle",
				"service_contract": c.name,
				"contract_service": cs.name,
				"suspension_reason": "Arrears",
				"suspension_order_date": "2026-02-16",
				"scheduled_suspension_date": "2026-02-16",
			}
		).insert()
		cycle.submit()
		self.assertEqual(cycle.status, "Suspension Scheduled")

		# Reserve dle1 via Pending Down Payment -> blocks execute_suspension WITHOUT cancelling cycle!
		self._set_collections_settings(require_down_payment=1, minimum_down_payment_percentage=20, down_payment_validity_days=5)
		ref = frappe.get_doc(
			{
				"doctype": "Debt Refinancing",
				"service_contract": c.name,
				"posting_date": "2026-02-16",
				"start_payment_date": "2026-03-16",
				"installments": 2,
				"down_payment": 20,
				"settled_debts": [{"debt_ledger_entry": dle1}],
			}
		).insert()
		ref.submit()

		# New suspension evaluation excludes reserved obligation
		ev_res = evaluate_service_suspension_eligibility(cs.name, "Arrears", eval_date="2026-02-16", check_schedule_rules=False)
		self.assertFalse(ev_res["eligible"])

		# Execution of already-scheduled cycle is blocked without cancelling it
		with self.assertRaises(frappe.ValidationError):
			execute_suspension(cycle.name, "2026-02-16", evidence="Should block while reserved")
		cycle.reload()
		self.assertEqual(cycle.status, "Suspension Scheduled")

		# Formalizing refinancing settles dle1 -> automatically cancels Suspension Scheduled cycle!
		self._deposit_advance(c.name, "2026-02-16")
		self._balance_operation(c.name, "Conversion", 20).submit()
		pr_dp = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": c.name,
				"payment_date": "2026-02-16",
				"mode_of_payment": "Cash",
				"refinancing_operation_type": "Down Payment Formalization",
				"debt_refinancing": ref.name,
				"cash_received_amount": 20,
			}
		).insert()
		pr_dp.submit()
		self.assertEqual((pr_dp.refinancing_credit_applied, pr_dp.net_cash_retained), (20, 0))
		cycle.reload()
		self.assertEqual(cycle.status, "Cancelled")

		# Contract closure MUST block while Active refinancing has unissued principal
		cl = evaluate_contract_closure(c.name, "2026-02-16", lock=False)
		self.assertFalse(cl["can_close"])
		self.assertEqual(cl["conditions"]["refinancings"]["status"], "impediment")

		# Domain event verify_state savepoint immunity check
		received = []
		def _sub(ev_name, payload):
			received.append((ev_name, payload))
		register_domain_event_subscriber(_sub)
		try:
			frappe.db.savepoint("ev_rollback_test")
			queue_domain_event(
				"payment_confirmed",
				{"payment_receipt": "NON-EXISTENT-PR"},
				source_doctype="Payment Receipt",
				source_name="NON-EXISTENT-PR",
				verify_state={"docstatus": 1, "status": "Paid"},
			)
			frappe.db.rollback(save_point="ev_rollback_test")
			# Manually trigger after_commit callbacks to prove verify_state blocks dispatch!
			for cb in list(frappe.db.after_commit._functions):
				cb()
			self.assertFalse(any(p.get("payment_receipt") == "NON-EXISTENT-PR" for _, p in received))
		finally:
			unregister_domain_event_subscriber(_sub)

		# RBAC server-side check: Auditor cannot cancel a Payment Receipt or generate installments
		auditor = self._make_user(["Auditor"])
		frappe.set_user(auditor)
		with self.assertRaises(frappe.PermissionError):
			cancel_payment_receipt_with_reason(pr_dp.name, "Unauthorized")
		with self.assertRaises(frappe.PermissionError):
			generate_due_installments(as_of_date="2026-03-16", refinancing_name=ref.name)
		frappe.set_user("Administrator")

	# ------------------------------------------------------------------
	# §9: Automatic Late Payment Surcharges (grace, cap M, fixed & %, partial tranches, multi-service, prohibitions)
	# ------------------------------------------------------------------
	def test_09_late_payment_surcharges_grace_tranches_consolidation_and_prohibitions(self):
		late_ct = frappe.db.get_value("Service Charge Type", {"surcharge_mode": "Automatic Late Payment"}, "name")
		self.assertIsNotNone(late_ct)

		# Service A: Daily Fixed Amount = 3.00/day, grace=5, max_days=10
		st_a = self._make_service_type(
			"LateA",
			enable_late_payment_charges=1,
			late_payment_grace_days=5,
			late_payment_max_days=10,
			late_payment_calculation_method="Daily Fixed Amount",
			late_payment_charge_type=late_ct,
		)
		cat_a = self._make_category("LateA", st_a.name)
		self._make_recurring_rate(st_a.name, cat_a.name, 200)
		self._make_charge_rate(
			late_ct, 3.0, calculation_mode="Daily Fixed Amount", scope="Service Type", service_type=st_a.name, effective_from="2026-01-01"
		)

		# Service B: Exempt (enable_late_payment_charges=0) on SAME consolidated bill!
		st_b = self._make_service_type("LateExempt", enable_late_payment_charges=0)
		cat_b = self._make_category("LateExempt", st_b.name)
		self._make_recurring_rate(st_b.name, cat_b.name, 100)

		c = self._make_contract()
		cs_a = self._make_contract_service(c.name, st_a.name, cat_a.name)
		_cs_b = self._make_contract_service(c.name, st_b.name, cat_b.name)

		mb, dle_mb = self._make_bill(c.name, 2026, "January", "2026-01-01", "2026-01-31", due_date="2026-02-10")
		self.assertEqual(flt(mb.grand_total), 300.0)

		# Before due date, on due date, and day 4 (< grace 5): 0 surcharge
		self.assertEqual(project_monthly_bill_late_surcharges(dle_mb, date(2026, 2, 9)), [])
		self.assertEqual(project_monthly_bill_late_surcharges(dle_mb, date(2026, 2, 10)), [])
		self.assertEqual(project_monthly_bill_late_surcharges(dle_mb, date(2026, 2, 14)), [])

		# Exactly on day 5 (== grace 5): cumulative from day 1 -> 5 * 3.00 = 15.00 ONLY for cs_a (cs_b exempt!)
		p5 = project_monthly_bill_late_surcharges(dle_mb, date(2026, 2, 15))
		self.assertEqual(len(p5), 1)
		self.assertEqual(p5[0]["contract_service"], cs_a.name)
		self.assertEqual(Decimal(str(p5[0]["amount"])), Decimal("15.00"))
		self.assertEqual(p5[0]["surcharge_days"], 5)

		# Beyond cap M=10 (day 25 -> capped at 10 days -> 30.00)
		p25 = project_monthly_bill_late_surcharges(dle_mb, date(2026, 3, 7))
		self.assertEqual(Decimal(str(p25[0]["amount"])), Decimal("30.00"))
		self.assertEqual(p25[0]["surcharge_days"], 10)

		# Partial payment on day 6 (materializes days 1..6 = 18.00), then paying remaining on day 12 only charges days 7..10 = 12.00 (no duplicate days!)
		self._set_collections_settings(allow_partial_payments=1)
		self._deposit_advance(c.name, "2026-02-14")
		self._balance_operation(c.name, "Conversion", 168).submit()
		pr_p1 = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": c.name,
				"payment_date": "2026-02-16",
				"mode_of_payment": "Cash",
				"payment_items": [{"debt_ledger_entry": dle_mb, "amount": 150}],
			}
		).insert()
		self.assertEqual(flt(pr_p1.projected_late_surcharges_total), 18.0)
		pr_p1.submit()
		self.assertEqual((pr_p1.available_credit_applied, pr_p1.surcharge_credit_applied, pr_p1.net_cash_retained),
			(168, 18, 0))
		credit_rows = daily_collection({"from_date": "2026-02-16", "to_date": "2026-02-16",
			"mode_of_payment": "Available Credit"})
		report = next(row for row in credit_rows if row["name"] == pr_p1.name)
		self.assertEqual((report["net_cash_received"], report["available_credit_applied"]), (0, 168))
		template = Path(frappe.get_app_path("qota", "collections", "print_format", "payment_receipt",
			"payment_receipt.html")).read_text()
		rendered = frappe.render_template(template, {"doc": pr_p1})
		self.assertIn("Late Payment Surcharge", rendered)
		self.assertIn("Available Credit Applied", rendered)

		p_rem = project_monthly_bill_late_surcharges(dle_mb, date(2026, 2, 22))
		self.assertEqual(len(p_rem), 1)
		self.assertEqual(p_rem[0]["billed_from_day"], 7)
		self.assertEqual(p_rem[0]["billed_to_day"], 10)
		self.assertEqual(Decimal(str(p_rem[0]["amount"])), Decimal("12.00"))

		# Prohibition: Fine DLE NEVER generates late surcharges
		_fine, dle_fine = self._make_fine(c.name, cs_a.name, 50, posting_date="2026-01-05")
		frappe.db.set_value("Debt Ledger Entry", dle_fine, "due_date", "2026-01-10")
		self.assertEqual(project_monthly_bill_late_surcharges(dle_fine, date(2026, 3, 10)), [])

	def test_late_monthly_application_creates_unpaid_surcharge(self):
		st = self._make_service_type(
			"LateAdvance", enable_late_payment_charges=1, late_payment_grace_days=0,
			late_payment_max_days=10, late_payment_calculation_method="Daily Fixed Amount",
			late_payment_charge_type=frappe.db.get_value("Service Charge Type", {"surcharge_mode": "Automatic Late Payment"}, "name"),
		)
		category = self._make_category("LateAdvance", st.name)
		self._make_recurring_rate(st.name, category.name, 100)
		self._make_charge_rate(st.late_payment_charge_type, 3, calculation_mode="Daily Fixed Amount",
			scope="Service Type", service_type=st.name)
		contract = self._make_contract()
		self._make_contract_service(contract.name, st.name, category.name)
		self._deposit_advance(contract.name, "2026-01-05")
		self._deposit_advance(contract.name, "2026-01-06")
		with patch("qota.billing.doctype.service_charge.service_charge.local_today", return_value=date(2026, 2, 20)):
			_, debt = self._make_bill(contract.name, 2026, "January", "2026-01-01", "2026-01-31")
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt,
			["outstanding_amount", "advance_applied_amount"]), (0, 100))
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", {"service_contract": contract.name, "entry_type": "Surcharge"},
			["outstanding_amount", "advance_applied_amount", "paid_amount"]), (15, 0, 0))
		self.assertEqual(get_contract_advance_balance(contract.name), 100)


	# ------------------------------------------------------------------
	# §10: Receipt Adjustments, Cancel Guards, and Historical Collections Migration
	# ------------------------------------------------------------------
	def test_10_receipt_corrections_adjustments_cancel_blocks_and_migration_candidate(self):
		st = self._make_service_type("Adj")
		cat = self._make_category("Adj", st.name)
		self._make_recurring_rate(st.name, cat.name, 100)
		c = self._make_contract()
		self._make_contract_service(c.name, st.name, cat.name)
		_mb, dle = self._make_bill(c.name, 2026, "January", "2026-01-01", "2026-01-31")

		pr = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": c.name,
				"payment_date": "2026-02-10",
				"mode_of_payment": "Cash",
				"payment_items": [{"debt_ledger_entry": dle, "amount": 100}],
				"cash_received_amount": 100,
			}
		).insert()
		pr.submit()

		# 1. Employee Cash Shortage MUST be rejected
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Payment Receipt Adjustment",
					"payment_receipt": pr.name,
					"posting_date": "2026-02-11",
					"discrepancy_cause": "Employee Cash Shortage",
					"actual_delivered_amount": 90,
					"reason": "Cashier miscount",
				}
			).insert()

		# 2. Legitimate Underpayment creates Payment Difference DLE and blocks PR cancellation
		adj = frappe.get_doc(
			{
				"doctype": "Payment Receipt Adjustment",
				"payment_receipt": pr.name,
				"posting_date": "2026-02-11",
				"discrepancy_cause": "Subscriber Cash Delivery Difference",
				"actual_delivered_amount": 85,
				"reason": "Verified subscriber short delivery of 15",
			}
		).insert()
		adj.submit()
		adj.reload()
		self.assertEqual(adj.adjustment_direction, "Underpayment")
		self.assertEqual(flt(adj.difference_amount), 15.0)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", adj.generated_dle, "entry_type"), "Payment Difference")

		# Blocking cancellation while active Adjustment exists
		with self.assertRaises(frappe.ValidationError):
			cancel_payment_receipt_with_reason(pr.name, "Should block while adjustment active")

		# Cancelling adjustment deletes Payment Difference DLE cleanly
		adj.cancel()
		self.assertFalse(frappe.db.exists("Debt Ledger Entry", adj.generated_dle))

		# 3. Legitimate Overpayment credits Advance Ledger Entry
		adj_over = frappe.get_doc(
			{
				"doctype": "Payment Receipt Adjustment",
				"payment_receipt": pr.name,
				"posting_date": "2026-02-12",
				"discrepancy_cause": "Subscriber Cash Delivery Difference",
				"actual_delivered_amount": 120,
				"authorized_destination": "Any Authorized Concept",
				"reason": "Verified subscriber extra bill",
			}
		).insert()
		adj_over.submit()
		self.assertEqual(get_contract_advance_balance(c.name), 0)
		self.assertEqual(get_contract_available_credit_balance(c.name), Decimal("20.00"))

		# 4. Historical Collections migration synthetic verification + idempotency
		# Simulate historical cancelled receipt stuck in status='Paid' and historical item balance=45
		pr_hist = frappe.get_doc({
			"doctype": "Payment Receipt", "name": f"HIST-CANCEL-{self.tag}", "service_contract": c.name,
			"payment_date": "2026-02-13", "mode_of_payment": "Cash", "docstatus": 2, "status": "Paid",
		})
		pr_hist.db_insert()
		record_advance_credit(c.name, 10, "Receipt Deposit", "Payment Receipt", pr_hist.name)

		pr_leg_adv = frappe.get_doc({
			"doctype": "Payment Receipt", "name": f"HIST-ADV-{self.tag}", "service_contract": c.name,
			"payment_date": "2026-02-14", "mode_of_payment": "Cash", "docstatus": 1, "status": "Paid",
			"payment_items": [{"payment_concept": "Monthly Fee", "billing_period": "03-2026", "amount": 45, "balance": 45}],
		})
		pr_leg_adv.db_insert()
		child = pr_leg_adv.payment_items[0]
		child.parent = pr_leg_adv.name
		child.docstatus = 1
		child.db_insert()

		s1 = collections_migration.execute()
		self.assertGreaterEqual(s1["cancelled_receipts_fixed"], 1)
		self.assertEqual(s1["advances_migrated_count"], 1)
		self.assertEqual(Decimal(s1["advances_migrated_total"]), Decimal("45.00"))
		self.assertEqual(frappe.db.get_value("Payment Receipt", pr_hist.name, "status"), "Cancelled")
		self.assertEqual(get_contract_advance_balance(c.name), Decimal("55.00"))
		self.assertEqual(get_contract_available_credit_balance(c.name), Decimal("20.00"))

		# Idempotent second run changes 0 rows
		s2 = collections_migration.execute()
		self.assertEqual(s2["cancelled_receipts_fixed"], 0)
		self.assertEqual(s2["advances_migrated_count"], 0)
		self.assertEqual(Decimal(s2["advances_migrated_total"]), Decimal("0.00"))

	# ------------------------------------------------------------------
	def test_11_available_credit_partial_application_independent_of_partial_cash_policy(self):
		st = self._make_service_type("CredPart")
		cat = self._make_category("CredPart", st.name)
		self._make_recurring_rate(st.name, cat.name, 200)
		c = self._make_contract()
		cs = self._make_contract_service(c.name, st.name, cat.name)

		_mb1, dle_bill = self._make_bill(c.name, 2026, "January", "2026-01-01", "2026-01-31", due_date="2026-02-15")
		_sc, dle_fine = self._make_fine(c.name, cs.name, 100)

		# Seed 60 Available Credit via Advance Operation conversion
		adv_pr = frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": c.name, "payment_date": "2026-02-01",
			"mode_of_payment": "Cash", **self._advance_selection(c.name, "2026-02-01"),
		}).insert()
		adv_pr.submit()
		conv = frappe.get_doc({
			"doctype": "Advance Operation", "operation_type": "Conversion",
			"service_contract": c.name, "source_balance_type": "Monthly Advance",
			"amount": 60, "posting_date": "2026-02-02", "reason": "Convert partial advance for credit test",
			"authorization_reference": "Subscriber request",
		}).insert()
		conv.submit()
		self.assertEqual(get_contract_available_credit_balance(c.name), Decimal("60.00"))

		# allow_partial_payments = 0: partial cash rejected, partial credit-only allowed on Fine & Monthly Fee
		self._set_collections_settings(allow_partial_payments=0, available_credit_application="Automatic")
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc({
				"doctype": "Payment Receipt", "service_contract": c.name, "payment_date": "2026-02-05",
				"mode_of_payment": "Cash", "payment_items": [{"debt_ledger_entry": dle_fine, "amount": 80}],
			}).insert()

		# 60 credit + 0 cash on 100 fine -> ALLOWED, even alongside a separate Monthly Advance deposit in cash
		pr_fine = frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": c.name, "payment_date": "2026-02-05",
			"mode_of_payment": "Cash",
			"payment_items": [{"debt_ledger_entry": dle_fine, "amount": 60}],
			**self._advance_selection(c.name, "2026-02-05"),
		}).insert()
		pr_fine.submit()
		pr_fine.reload()
		self.assertEqual(flt(pr_fine.available_credit_applied), 60.0)
		self.assertEqual(flt(pr_fine.net_cash_retained), 200.0)  # cash is strictly for the advance deposit
		self.assertEqual(flt(frappe.db.get_value("Debt Ledger Entry", dle_fine, "outstanding_amount")), 40.0)

		# Reversing restores 60 credit and 100 fine
		cancel_payment_receipt_with_reason(pr_fine.name, "Restore credit for monthly bill check")
		self.assertEqual(get_contract_available_credit_balance(c.name), Decimal("60.00"))
		self.assertEqual(flt(frappe.db.get_value("Debt Ledger Entry", dle_fine, "outstanding_amount")), 100.0)

		# Manual mode: 40 credit + 0 cash on 200 Monthly Fee -> ALLOWED when allow_partial_payments == 0
		self._set_collections_settings(allow_partial_payments=0, available_credit_application="Manual")
		pr_bill = frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": c.name, "payment_date": "2026-02-06",
			"mode_of_payment": "Cash", "requested_available_credit": 40,
			"payment_items": [{"debt_ledger_entry": dle_bill, "amount": 40}],
		}).insert()
		pr_bill.submit()
		self.assertEqual(flt(pr_bill.available_credit_applied), 40.0)
		self.assertEqual(flt(pr_bill.net_cash_retained), 0.0)
		self.assertEqual(flt(frappe.db.get_value("Debt Ledger Entry", dle_bill, "outstanding_amount")), 160.0)
		self.assertEqual(get_contract_available_credit_balance(c.name), Decimal("20.00"))

		# Remaining 20 credit + 30 cash = 50 < 160 -> REJECTED
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc({
				"doctype": "Payment Receipt", "service_contract": c.name, "payment_date": "2026-02-07",
				"mode_of_payment": "Cash", "requested_available_credit": 20,
				"payment_items": [{"debt_ledger_entry": dle_bill, "amount": 50}],
			}).insert()

		# Full remaining 160 (20 credit + 140 cash) -> ALLOWED
		pr_bill_rest = frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": c.name, "payment_date": "2026-02-07",
			"mode_of_payment": "Cash", "requested_available_credit": 20,
			"payment_items": [{"debt_ledger_entry": dle_bill, "amount": 160}],
		}).insert()
		pr_bill_rest.submit()
		self.assertEqual(flt(pr_bill_rest.available_credit_applied), 20.0)
		self.assertEqual(flt(pr_bill_rest.net_cash_retained), 140.0)
		self.assertEqual(flt(frappe.db.get_value("Debt Ledger Entry", dle_bill, "outstanding_amount")), 0.0)

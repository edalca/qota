# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Rollback-isolated database tests for transition billing, tariff regularization retries, and cash session timestamp precision."""

from __future__ import annotations

from contextlib import ExitStack
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
import unittest
from unittest.mock import patch
import uuid

import frappe
from frappe.utils import cint, get_datetime, getdate

from qota.billing.doctype.billing_regularization import billing_regularization as breg_mod
from qota.billing.doctype.billing_settings.billing_settings import (
	compute_cycle_start_day_transition,
)
from qota.billing.engine import evaluate_subscriber_batch
from qota.billing.periods import iter_dates
from qota.common.transactions import isolated_savepoint
from qota.treasury.doctype.cash_session.cash_session import open_cash_session


def _qround(val: Decimal, q: Decimal = Decimal("0.01")) -> Decimal:
	return val.quantize(q, rounding=ROUND_HALF_UP)


class BillingTransitionRegularizationAndCashSessionDatabaseTests(unittest.TestCase):
	"""Verify transition billing, regularization technical-error retries, and session opening timestamp bounds."""

	def setUp(self):
		self.tag = uuid.uuid4().hex[:6].upper()
		self.seq = 0
		frappe.set_user("Administrator")
		frappe.db.rollback()
		self.stack = ExitStack()
		self.stack.enter_context(patch.object(frappe.db, "commit", lambda: None))

	def tearDown(self):
		self.stack.close()
		frappe.db.rollback()
		frappe.set_user("Administrator")

	def _next_idx(self) -> int:
		self.seq += 1
		return self.seq

	def _make_subscriber_and_contract(self, category: str, start_date: str) -> tuple[str, object]:
		idx = self._next_idx()
		sub = frappe.get_doc(
			{
				"doctype": "Subscriber",
				"full_name": f"Test Sub {self.tag} {idx}",
				"subscriber_type": "Natural Person",
				"id_type": "Passport",
				"id_number": f"TTST{self.tag}{idx:02d}",
				"birth_date": "1986-03-10",
				"gender": "Female",
				"primary_phone_region": "HN",
				"primary_phone": f"987654{idx:02d}",
			}
		).insert().name
		prem = frappe.get_doc(
			{
				"doctype": "Premises",
				"sector": f"TTST-{self.tag}",
				"block": "B1",
				"house_number": f"H-{idx}",
				"address_reference": "Isolated test premises",
			}
		).insert().name
		contract = frappe.get_doc(
			{
				"doctype": "Service Contract",
				"subscriber": sub,
				"premises": prem,
				"service_category": category,
				"start_date": start_date,
			}
		).insert()
		contract.submit()
		return sub, contract

	def test_transition_cycle_proration_discounts_and_continuity(self):
		trans_14 = compute_cycle_start_day_transition(
			new_cycle_start_day=15,
			previous_cycle_start_day=1,
			last_end_date="2026-12-31",
			effective_date="2027-01-15",
		)
		self.assertTrue(trans_14["transition_needed"])
		self.assertEqual(trans_14["transition_days"], 14)

		before_days = list(iter_dates(date(2026, 12, 1), date(2026, 12, 31)))
		trans_days = list(iter_dates(getdate(trans_14["transition_start"]), getdate(trans_14["transition_end"])))
		after_days = list(iter_dates(getdate(trans_14["first_ordinary_start"]), getdate(trans_14["first_ordinary_end"])))
		combined = before_days + trans_days + after_days
		self.assertEqual(combined, list(iter_dates(date(2026, 12, 1), date(2027, 2, 14))))
		self.assertEqual(len(set(combined)), len(combined))

		reason = frappe.get_doc(
			{"doctype": "Suspension Reason", "reason_name": f"Reason {self.tag}", "enabled": 1}
		).insert().name
		st_disc = frappe.get_doc(
			{
				"doctype": "Service Type",
				"service_name": f"Water {self.tag}",
				"is_active": 1,
				"allowed_billing_modalities": "Both",
				"allowed_reasons": [{"administrative_reason": reason}],
				"allow_discounts": 1,
				"incomplete_period_policy": "Proportional",
				"policy_effective_from": "2026-01-01",
			}
		).insert().name
		st_nodisc = frappe.get_doc(
			{
				"doctype": "Service Type",
				"service_name": f"Aux {self.tag}",
				"is_active": 1,
				"allowed_billing_modalities": "Flat Rate Only",
				"allowed_reasons": [{"administrative_reason": reason}],
				"allow_discounts": 0,
				"incomplete_period_policy": "Full Charge",
				"policy_effective_from": "2026-01-01",
			}
		).insert().name
		cat = frappe.get_doc(
			{
				"doctype": "Service Category",
				"service_name": f"Combo {self.tag}",
				"is_active": 1,
				"members": [
					{"service_type": st_disc, "billing_basis": "Flat Rate"},
					{"service_type": st_nodisc, "billing_basis": "Flat Rate"},
				],
			}
		).insert().name

		for st_name, price in ((st_disc, 310.0), (st_nodisc, 93.0)):
			rate = frappe.get_doc(
				{
					"doctype": "Service Rate",
					"rate_name": f"Rate {st_name} {self.tag}",
					"rate_scope": "Standard",
					"service_type": st_name,
					"service_category": cat,
					"billing_basis": "Flat Rate",
					"effective_from": "2026-01-01",
					"flat_rate_price": price,
					"status": "Active",
				}
			)
			rate.flags.allow_historical_rate = True
			rate.insert()
			rate.submit()

		sub, contract = self._make_subscriber_and_contract(cat, "2027-01-01")
		rule = frappe.get_doc(
			{
				"doctype": "Discount Rule",
				"discount_name": f"Disc20 {self.tag}",
				"is_active": 1,
				"condition_type": "Manual Tag",
				"application_scope": "Service",
				"service_type": st_disc,
				"discount_type": "Percentage",
				"discount_percentage": 20.0,
			}
		).insert().name
		bd = frappe.get_doc(
			{
				"doctype": "Benefit Discount",
				"subscriber": sub,
				"service_contract": contract.name,
				"discount_rule": rule,
				"effective_date": "2027-01-01",
				"status": "Active",
			}
		).insert()
		bd.submit()

		payloads, issues = evaluate_subscriber_batch(
			subscriber=sub,
			contract_names=[contract.name],
			cycle_name=None,
			cycle_start=date(2027, 1, 1),
			cycle_end=date(2027, 1, 14),
			is_transition_cycle=True,
			previous_cycle_start_day=1,
		)
		self.assertEqual(issues, [])
		res = payloads[contract.name]
		self.assertEqual(_qround(Decimal(str(res["gross_services_total"]))), Decimal("182.00"))
		self.assertEqual(_qround(Decimal(str(res["service_discounts_total"]))), Decimal("28.00"))
		self.assertEqual(_qround(Decimal(str(res["grand_total"]))), Decimal("154.00"))

		# Cross-month two-slice transition (2027-01-01..2027-02-09: 31/31 Jan + 9/28 Feb)
		payloads_40, issues_40 = evaluate_subscriber_batch(
			subscriber=sub,
			contract_names=[contract.name],
			cycle_name=None,
			cycle_start=date(2027, 1, 1),
			cycle_end=date(2027, 2, 9),
			is_transition_cycle=True,
			previous_cycle_start_day=1,
		)
		self.assertEqual(issues_40, [])
		res_40 = payloads_40[contract.name]
		exp_flat = _qround(Decimal("310") * (Decimal(31) / Decimal(31) + Decimal(9) / Decimal(28)))
		exp_aux = _qround(Decimal("93") * (Decimal(31) / Decimal(31) + Decimal(9) / Decimal(28)))
		exp_disc = _qround(exp_flat * Decimal("0.20"))
		self.assertEqual(_qround(Decimal(str(res_40["gross_services_total"]))), exp_flat + exp_aux)
		self.assertEqual(_qround(Decimal(str(res_40["service_discounts_total"]))), exp_disc)
		self.assertEqual(_qround(Decimal(str(res_40["grand_total"]))), exp_flat + exp_aux - exp_disc)

	def _billed_contract(self):
		from qota.tests.payments_advances_refinancing_database import PaymentsAdvancesRefinancingDatabaseTests

		fixture = PaymentsAdvancesRefinancingDatabaseTests()
		self.addCleanup(fixture.doCleanups)
		fixture.setUp()
		service = fixture._make_service_type("Transition")
		category = fixture._make_category("Transition", service.name)
		fixture._make_recurring_rate(service.name, category.name, 100)
		contract = fixture._make_contract(category.name, start_date="2026-10-01")
		bill, debt = fixture._make_bill(contract.name, 2026, "October", "2026-10-01", "2026-10-31")
		return contract, service.name, bill.name, frappe.get_doc("Debt Ledger Entry", debt)

	def test_controlled_regularization_technical_error_and_idempotent_retry(self):
		contract, service_type, _, _ = self._billed_contract()
		cs_name = frappe.db.get_value("Contract Service", {"service_contract": contract.name}, "name")

		rate = frappe.get_doc(
			{
				"doctype": "Service Rate",
				"rate_name": f"Retro {self.tag}",
				"rate_scope": "Individual",
				"service_contract": contract.name,
				"contract_service": cs_name,
				"service_type": service_type,
				"billing_basis": "Flat Rate",
				"effective_from": "2026-10-01",
				"effective_to": "2026-10-31",
				"flat_rate_price": 245.0,
				"retroactive_confirmed": 1,
				"status": "Active",
			}
		).insert()
		rate.submit()

		breg_name = frappe.db.get_value("Billing Regularization", {"service_rate": rate.name}, "name")
		op = frappe.get_doc("Billing Regularization", breg_name)
		self.assertEqual(op.prepare_preview(), {"items": 1, "ready": 1})
		op.reload()
		for row in op.items:
			if row.adjustment_kind == "Independent Charge" and not row.due_date:
				row.due_date = "2026-12-30"
		op.flags.preparing_regularization = True
		op.save()

		real_exec = breg_mod._execute_contract
		calls = {"n": 0, "inner_dles": 0}

		def fail_once_after_inner_write(doc_op, items):
			calls["n"] += 1
			out = real_exec(doc_op, items)
			if calls["n"] == 1:
				calls["inner_dles"] = frappe.db.count(
					"Debt Ledger Entry",
					{"reference_doctype": "Billing Regularization", "reference_name": doc_op.name},
				)
				raise RuntimeError("Simulated localized fault after DLE write")
			return out

		with patch.object(breg_mod, "_queue", lambda _n: None):
			op.reload().submit()

		with patch.object(breg_mod, "_execute_contract", side_effect=fail_once_after_inner_write):
			breg_mod.execute_regularization(breg_name)

		self.assertEqual(calls["inner_dles"], 1)
		self.assertEqual(
			frappe.db.count(
				"Debt Ledger Entry",
				{"reference_doctype": "Billing Regularization", "reference_name": breg_name},
			),
			0,
		)
		op.reload()
		self.assertEqual(op.status, "Requires Review")
		self.assertEqual(op.items[0].result, "Technical Error")

		with patch.object(breg_mod, "_queue", lambda _n: None):
			op.retry_execution()
		self.assertEqual(frappe.db.get_value("Billing Regularization", breg_name, "status"), "Queued")

		breg_mod.execute_regularization(breg_name)
		breg_mod.execute_regularization(breg_name)
		op.reload()
		self.assertEqual(op.status, "Executed")
		self.assertEqual(op.items[0].result, "Processed")
		self.assertEqual(
			frappe.db.count(
				"Debt Ledger Entry",
				{"reference_doctype": "Billing Regularization", "reference_name": breg_name},
			),
			1,
		)

	def test_payment_receipt_session_opening_second_precision(self):
		from qota.tests.treasury_collections_integration_database import TreasuryCollectionsIntegrationDatabaseTests

		meta = frappe.get_meta("Payment Receipt")
		self.assertEqual(cint(meta.get_field("edit_posting_date").hidden), 1)
		self.assertEqual(
			meta.get_field("payment_date").read_only_depends_on,
			"eval:!doc.edit_posting_date",
		)

		fixture = TreasuryCollectionsIntegrationDatabaseTests()
		self.addCleanup(fixture.doCleanups)
		fixture.setUp()
		contract, _, mb_name, dle_row = self._billed_contract()
		amt_str = f"{Decimal(str(dle_row.outstanding_amount)):.2f}"
		amt_flt = float(amt_str)
		cashier = fixture._create_user("session", ["Collections User"])
		frappe.get_doc(dict(doctype="Collection User", user=cashier, enabled=1)).insert()
		point = frappe.get_doc(
			dict(doctype="Collection Point", point_name=self.tag, enabled=1, access_mode="Open Access")
		).insert()
		fixture._enable_treasury()
		fixture._open_balance("Collection Point", point.name, 0)
		frappe.set_user(cashier)
		sess_info = open_cash_session(point.name, counted_opening_cash=0.0, opening_denominations=[])
		# Use a whole second strictly after the newly confirmed opening balance.
		opened_dt = get_datetime(
			frappe.db.get_value("Cash Session", sess_info["name"], "opened_at")
		).replace(microsecond=0) + timedelta(seconds=1)
		frappe.db.set_value("Cash Session", sess_info["name"], "opened_at", opened_dt, update_modified=False)

		tle_before = frappe.db.count("Treasury Ledger Entry")
		with self.assertRaises(frappe.ValidationError):
			with isolated_savepoint("before_open"):
				pr_bad = frappe.get_doc(
					{
						"doctype": "Payment Receipt",
						"service_contract": contract.name,
						"edit_posting_date": 1,
						"payment_date": (opened_dt - timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S"),
						"mode_of_payment": "Cash",
						"payment_items": [{"monthly_bill_group": mb_name, "amount": amt_flt}],
					}
				).insert()
				pr_bad.__dict__["__cash_confirmation"] = {"required": amt_str, "received": amt_str}
				pr_bad.submit()
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), tle_before)

		for offset_sec in (0, 1):
			with isolated_savepoint(f"ok_{offset_sec}"):
				pr_ok = frappe.get_doc(
					{
						"doctype": "Payment Receipt",
						"service_contract": contract.name,
						"edit_posting_date": 1,
						"payment_date": (opened_dt + timedelta(seconds=offset_sec)).strftime("%Y-%m-%d %H:%M:%S"),
						"mode_of_payment": "Cash",
						"payment_items": [{"monthly_bill_group": mb_name, "amount": amt_flt}],
					}
				).insert()
				pr_ok.__dict__["__cash_confirmation"] = {"required": amt_str, "received": amt_str}
				pr_ok.submit()
				self.assertEqual(pr_ok.status, "Paid")
				frappe.db.rollback(save_point=f"ok_{offset_sec}")

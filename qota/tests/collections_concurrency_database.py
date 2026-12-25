# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Real multi-connection MariaDB concurrency test suite for collections operations."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from decimal import Decimal
import threading
import unittest
from unittest.mock import patch
import uuid

import frappe
from frappe.utils import add_days, flt, getdate

from qota.billing.doctype.service_charge.service_charge import materialize_monthly_bill_late_surcharges
from qota.service_management.doctype.service_charge_type.service_charge_type import ensure_native_charge_types
from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import (
	get_contract_advance_balance,
	get_contract_available_credit_balance,
	get_contract_balance,
)
from qota.collections.doctype.advance_operation import advance_operation
from qota.collections.doctype.debt_refinancing.debt_refinancing import (
	expire_overdue_proposals,
	generate_due_installments,
)
from qota.service_management.doctype.contract_service.contract_service import terminate_service
from qota.service_management.doctype.service_contract.service_contract import close_contract
from qota.service_management.doctype.service_status_cycle.service_status_cycle import execute_suspension
from qota.service_management.service_policy_weekdays import WEEKDAY_NAMES
from qota.collections.doctype.payment_receipt.payment_receipt import (
	cancel_payment_receipt_with_reason,
	get_monthly_advance_periods,
)
from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.common.money import to_decimal
from qota.tests.payments_advances_refinancing_database import PaymentsAdvancesRefinancingDatabaseTests


def _run_two_threads_isolated(site: str, fn_a, fn_b):
	"""Execute fn_a and fn_b simultaneously on two independent MariaDB connections synchronized via Barrier."""
	barrier = threading.Barrier(2, timeout=15)

	def _worker(fn):
		frappe.init(site=site, sites_path="/home/frappe/frappe-bench/sites")
		frappe.connect()
		frappe.set_user("Administrator")
		frappe.local.lang = "en"
		frappe.local.user_date_format = "yyyy-mm-dd"
		try:
			barrier.wait()
			res = fn()
			frappe.db.commit()
			return ("ok", res)
		except Exception as exc:
			frappe.db.rollback()
			return ("err", f"{type(exc).__name__}: {exc}")
		finally:
			frappe.destroy()

	with ThreadPoolExecutor(max_workers=2) as pool:
		fa = pool.submit(_worker, fn_a)
		fb = pool.submit(_worker, fn_b)
		return fa.result(), fb.result()


class CollectionsConcurrencyDatabaseTests(unittest.TestCase):
	"""Exercise collections transactions on independent MariaDB connections."""

	@classmethod
	def setUpClass(cls):
		cls.site = getattr(frappe.local, "site", None)
		if not cls.site or cls.site == "qota.localhost":
			raise RuntimeError("REFUSING to run real-commit concurrency tests on qota.localhost!")

	def setUp(self):
		frappe.set_user("Administrator")
		self.tag = uuid.uuid4().hex[:8]
		ensure_native_charge_types()
		cs = frappe.get_single("Collections Settings")
		cs.allow_partial_payments = 0
		cs.enable_change_calculation = 0
		cs.available_credit_application = "Automatic"
		cs.allow_balance_transfer = 0
		cs.installment_due_days = 15
		cs.require_down_payment = 0
		cs.minimum_down_payment_percentage = 0
		cs.down_payment_validity_days = 0
		cs.allow_interest_refinancing = 1
		cs.allow_flat_interest = 1
		cs.allow_reducing_balance_interest = 1
		cs.save(ignore_permissions=True)
		frappe.db.commit()

	def _make_contract_with_service(self, price=100, *, late_surcharge=False, commit=True, label="ConcSub", allow_discounts=False, administrative_reason=None):
		sub = frappe.get_doc(
			{
				"doctype": "Subscriber",
				"full_name": f"{label}-{self.tag}-{uuid.uuid4().hex[:4]}",
				"id_type": "National ID",
				"id_number": uuid.uuid4().hex[:10].upper(),
			}
		).insert(ignore_permissions=True)
		prem = frappe.get_doc(
			{
				"doctype": "Premises",
				"sector": f"C-{self.tag}",
				"block": uuid.uuid4().hex[:4],
				"house_number": uuid.uuid4().hex[:4],
			}
		).insert(ignore_permissions=True)
		st_payload = {
			"doctype": "Service Type",
			"allow_discounts": int(allow_discounts),
			"service_name": f"CST-{self.tag}-{uuid.uuid4().hex[:4]}",
			"policy_effective_from": "2026-01-01",
			"allowed_billing_modalities": "Both",
			"incomplete_period_policy": "Full Charge",
			"is_suspendable": 1,
			"allow_suspension_for_arrears": 1,
			"min_overdue_monthly_count": 1,
			"min_overdue_monthly_amount": 0,
			"grace_period_days": 0,
			"min_suspension_notice_days": 0,
			"allowed_suspension_weekdays": [{"weekday": d} for d in WEEKDAY_NAMES],
			"allowed_reconnection_weekdays": [{"weekday": d} for d in WEEKDAY_NAMES],
			"requires_technical_cut": 0,
			"requires_technical_reconnection": 0,
			"allows_fines": 1,
		}
		if administrative_reason:
			st_payload["allowed_reasons"] = [{"administrative_reason": administrative_reason}]
		if late_surcharge:
			late_ct = frappe.db.get_value("Service Charge Type", {"surcharge_mode": "Automatic Late Payment"}, "name")
			st_payload.update(
				{
					"enable_late_payment_charges": 1,
					"late_payment_grace_days": 0,
					"late_payment_max_days": 10,
					"late_payment_calculation_method": "Daily Fixed Amount",
					"late_payment_charge_type": late_ct,
				}
			)
		st = frappe.get_doc(st_payload).insert(ignore_permissions=True)
		if late_surcharge:
			scr = frappe.get_doc(
				{
					"doctype": "Service Charge Rate",
					"charge_type": st.late_payment_charge_type,
					"calculation_mode": "Daily Fixed Amount",
					"scope": "Service Type",
					"service_type": st.name,
					"effective_from": "2026-01-01",
					"amount": 5.0,
					"is_active": 1,
				}
			).insert(ignore_permissions=True)
			scr.submit()
		cat = frappe.get_doc(
			{
				"doctype": "Service Category",
				"service_name": f"CCAT-{self.tag}-{uuid.uuid4().hex[:4]}",
				"members": [{"service_type": st.name, "billing_basis": "Flat Rate"}],
				"is_active": 1,
			}
		).insert(ignore_permissions=True)
		rate = frappe.get_doc(
			{
				"doctype": "Service Rate",
				"rate_name": f"CRate-{cat.name}",
				"rate_scope": "Standard",
				"service_type": st.name,
				"service_category": cat.name,
				"billing_basis": "Flat Rate",
				"effective_from": "2026-01-01",
				"flat_rate_price": price,
				"is_active": 1,
			}
		).insert(ignore_permissions=True)
		rate.submit()
		c = frappe.get_doc(
			{
				"doctype": "Service Contract",
				"subscriber": sub.name,
				"premises": prem.name,
				"service_category": cat.name,
				"start_date": "2026-01-01",
			}
		).insert().submit()
		cs = frappe.get_doc("Contract Service", {"service_contract": c.name, "service_type": st.name})
		if commit:
			frappe.db.commit()
		return c, cs, st

	def _make_monthly_dle(self, contract_name, month_name="January", start_dt="2026-01-01", end_dt="2026-01-31", due_date="2026-02-10", *, commit=True):
		if not frappe.db.exists("Billing Year", "2026"):
			frappe.get_doc(
				{"doctype": "Billing Year", "year_name": "2026", "start_date": "2026-01-01", "end_date": "2026-12-31"}
			).insert(ignore_permissions=True)
		cyc_name = frappe.db.get_value(
			"Billing Cycle", {"fiscal_year": "2026", "fiscal_month": month_name, "docstatus": ["!=", 2]}, "name"
		)
		if not cyc_name:
			cyc = frappe.get_doc(
				{
					"doctype": "Billing Cycle",
					"fiscal_year": "2026",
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
			cyc_name = cyc.name

		mb = frappe.get_doc(
			{
				"doctype": "Monthly Bill",
				"service_contract": contract_name,
				"billing_cycle": cyc_name,
				"fiscal_year": "2026",
				"fiscal_month": month_name,
				"start_date": start_dt,
				"end_date": end_dt,
				"posting_date": str(add_days(getdate(end_dt), 10)),
			}
		).insert(ignore_permissions=True)
		mb.submit()
		dle_name = frappe.db.get_value("Debt Ledger Entry", {"reference_name": mb.name}, "name")
		frappe.db.set_value("Debt Ledger Entry", dle_name, "due_date", due_date)
		if commit:
			frappe.db.commit()
		return mb.name, dle_name

	_make_charge_rate = PaymentsAdvancesRefinancingDatabaseTests._make_charge_rate
	_make_fine = PaymentsAdvancesRefinancingDatabaseTests._make_fine

	def _draft_advance(self, contract_name, amount):
		if not frappe.db.exists("Billing Year", "2026"):
			frappe.get_doc({
				"doctype": "Billing Year", "year_name": 2026,
				"start_date": "2026-01-01", "end_date": "2026-12-31",
			}).insert()
		payment_date = "2026-01-05"
		quotes = get_monthly_advance_periods(contract_name, payment_date)["periods"]
		selection = []
		total = 0
		for quote in quotes:
			selection.append({"period": quote["billing_period"], "estimated_amount": quote["amount"]})
			total += quote["amount"]
			if total >= amount:
				break
		self.assertEqual(total, amount)
		return frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": contract_name, "payment_date": payment_date,
			"mode_of_payment": "Cash", "advance_deposit_amount": amount, "advance_estimated_periods": selection,
		}).insert(ignore_permissions=True)

	def _deposit_advance(self, contract_name, amount):
		receipt = self._draft_advance(contract_name, amount).submit()
		frappe.db.commit()
		return receipt.name

	def _fine(self, contract, service, amount=100, posting_date="2026-02-01"):
		_charge, debt = self._make_fine(contract, service, amount, posting_date=posting_date)
		return debt

	# 1. Double simultaneous payment of the same obligation
	def test_concurrent_reconnection_request_creates_one_obligation(self):
		from qota.service_management.doctype.service_charge_type.service_charge_type import get_native_charge_type
		from qota.service_management.doctype.service_status_cycle.service_status_cycle import (
			execute_suspension, issue_reconnection_order,
		)

		reason = frappe.get_doc({"doctype": "Suspension Reason", "reason_name": f"Request {self.tag}"}).insert()
		contract, service, st = self._make_contract_with_service(administrative_reason=reason.name)
		frappe.get_doc({
			"doctype": "Service Charge Rate", "charge_type": get_native_charge_type("Reconnection"),
			"scope": "Service Type", "service_type": st.name, "effective_from": "2026-01-01",
			"suspension_reason": "Administrative", "administrative_reason": reason.name, "amount": 40,
		}).insert().submit()
		doc = frappe.get_doc({
			"doctype": "Service Status Cycle", "service_contract": contract.name, "contract_service": service.name,
			"suspension_reason": "Administrative", "administrative_reason": reason.name, "suspension_notes": "Requested",
			"suspension_order_date": "2026-04-06", "scheduled_suspension_date": "2026-04-06",
		}).insert().submit()
		execute_suspension(doc.name, "2026-04-06")
		frappe.db.commit()

		def request():
			return issue_reconnection_order(doc.name, "2026-04-07")["reconnection_dle"]

		results = _run_two_threads_isolated(self.site, request, request)
		frappe.db.rollback()  # End the observer snapshot before reading committed worker results.
		self.assertEqual(sorted(state for state, _result in results), ["err", "ok"])
		self.assertTrue(next(msg for state, msg in results if state == "err").startswith("ValidationError:"))
		obligations = frappe.get_all("Debt Ledger Entry", filters={"reference_name": doc.name}, pluck="name")
		self.assertEqual(obligations, [doc.reload().reconnection_dle])
		self.assertEqual(doc.reconnection_final_amount, 40)

	def test_locked_receipt_reads_take_contract_before_receipt(self):
		contract, _, _ = self._make_contract_with_service(40)
		_, debt = self._make_monthly_dle(contract.name)
		for iteration in range(3):
			receipt = frappe.get_doc({
				"doctype": "Payment Receipt", "service_contract": contract.name, "payment_date": "2026-02-08",
				"mode_of_payment": "Cash", "payment_items": [{"debt_ledger_entry": debt, "amount": 40}],
			}).insert().submit()
			frappe.db.commit()
			contract_ready = threading.Event()
			receipt_waiting_for_contract = threading.Event()

			def inspect_contract_and_receipt():
				frappe.db.get_value("Service Contract", contract.name, "name", for_update=True)
				contract_ready.set()
				self.assertTrue(receipt_waiting_for_contract.wait(10))
				return frappe.db.get_value("Payment Receipt", receipt.name, "name", for_update=True, wait=False)

			def read_and_cancel_receipt():
				self.assertTrue(contract_ready.wait(10))
				get_value = frappe.db.get_value

				def observe_lock(doctype, *args, **kwargs):
					if doctype == "Service Contract" and kwargs.get("for_update"):
						receipt_waiting_for_contract.set()
					return get_value(doctype, *args, **kwargs)

				with patch.object(frappe.db, "get_value", side_effect=observe_lock):
					locked = frappe.get_doc("Payment Receipt", receipt.name, for_update=True)
				cancel_payment_receipt_with_reason(
					locked.name, "Reopen the obligation", expected_modified=str(locked.modified),
					request_id=f"lock-order-{self.tag}-{iteration}",
				)
				return locked.name

			outcomes = _run_two_threads_isolated(self.site, inspect_contract_and_receipt, read_and_cancel_receipt)
			self.assertEqual(outcomes, (("ok", receipt.name), ("ok", receipt.name)))
			frappe.db.rollback()
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "outstanding_amount"), 40)
			self.assertEqual(frappe.db.get_value("Payment Receipt", receipt.name, "docstatus"), 2)

	def test_01_concurrent_double_payment_same_obligation(self):
		c, _cs, _st = self._make_contract_with_service(100)
		_mb, dle = self._make_monthly_dle(c.name)

		def pay():
			pr = frappe.get_doc(
				{
					"doctype": "Payment Receipt",
					"service_contract": c.name,
					"payment_date": "2026-02-12",
					"mode_of_payment": "Cash",
					"payment_items": [{"debt_ledger_entry": dle, "amount": 100}],
				}
			).insert(ignore_permissions=True)
			pr.submit()
			return pr.name

		ra, rb = _run_two_threads_isolated(self.site, pay, pay)
		ok_count = sum(1 for r in (ra, rb) if r[0] == "ok")
		self.assertEqual(ok_count, 1, f"Expected exactly 1 success, got {ra}, {rb}")
		frappe.db.commit()
		dle_row = frappe.db.get_value("Debt Ledger Entry", dle, ["paid_amount", "outstanding_amount", "status"], as_dict=True)
		self.assertEqual((flt(dle_row.paid_amount), flt(dle_row.outstanding_amount), dle_row.status), (100.0, 0.0, "Paid"))

	def _draft_balance_operation(self, contract, operation, amount=100, **values):
		return frappe.get_doc({
			"doctype": "Advance Operation", "operation_type": operation,
			"service_contract": contract, "amount": amount,
			"authorization_reference": "Subscriber requested in person",
			"reason": "Concurrent balance operation", **values,
		}).insert()

	def _draft_credit_receipt(self, contract, debt, amount=100):
		return frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": contract, "payment_date": "2026-03-12",
			"mode_of_payment": "Cash", "payment_items": [{"debt_ledger_entry": debt, "amount": amount}],
		}).insert()

	def _enable_transfers(self):
		settings = frappe.get_single("Collections Settings")
		settings.allow_balance_transfer = 1
		settings.allow_third_party_transfer = 1
		settings.save()
		frappe.db.commit()

	def test_concurrent_receipts_cannot_spend_the_same_available_credit_lot(self):
		contract, service, _ = self._make_contract_with_service(100)
		_, monthly = self._make_monthly_dle(contract.name)
		fine = self._fine(contract.name, service.name)
		deposit = self._deposit_advance(contract.name, 100)
		self._draft_balance_operation(contract.name, "Conversion").submit()
		drafts = [self._draft_credit_receipt(contract.name, debt) for debt in (monthly, fine)]
		frappe.db.commit()

		results = _run_two_threads_isolated(self.site, *[
			lambda name=draft.name: frappe.get_doc("Payment Receipt", name).submit().name
			for draft in drafts
		])
		frappe.db.commit()
		self.assertEqual(sorted(result[0] for result in results), ["err", "ok"], results)
		self.assertIn("receipt changed", next(result[1] for result in results if result[0] == "err"))
		self.assertEqual(get_contract_available_credit_balance(contract.name), 0)
		self.assertEqual(
			sorted(frappe.db.get_value("Debt Ledger Entry", debt, "outstanding_amount") for debt in (monthly, fine)),
			[0, 100],
		)
		cost = frappe.db.get_value("Advance Ledger Entry", {
			"service_contract": contract.name, "movement_type": "Credit Application",
		}, ["amount", "origin_payment_receipt", "source_credit_entry"], as_dict=True)
		self.assertEqual((cost.amount, cost.origin_payment_receipt), (100, deposit))
		self.assertTrue(cost.source_credit_entry)

	def test_available_credit_receipts_lock_only_their_own_contract(self):
		from qota.collections.doctype.payment_receipt import payment_receipt

		work = []
		for _ in range(2):
			contract, service, _ = self._make_contract_with_service(100)
			debt = self._fine(contract.name, service.name)
			self._deposit_advance(contract.name, 100)
			self._draft_balance_operation(contract.name, "Conversion").submit()
			draft = self._draft_credit_receipt(contract.name, debt)
			work.append((contract.name, debt, draft.name))
		frappe.db.commit()

		barrier = threading.Barrier(2, timeout=10)
		validate_chronology = payment_receipt.validate_chronological_settlement

		def validate_after_both_obligations_are_locked(*args, **kwargs):
			if kwargs.get("for_update"):
				barrier.wait()
			return validate_chronology(*args, **kwargs)

		with patch.object(payment_receipt, "validate_chronological_settlement", validate_after_both_obligations_are_locked):
			results = _run_two_threads_isolated(self.site, *[
				lambda name=name: frappe.get_doc("Payment Receipt", name).submit().name for _, _, name in work
			])
		frappe.db.commit()
		for (contract, debt, receipt), result in zip(work, results, strict=True):
			self.assertEqual(result, ("ok", receipt), results)
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "outstanding_amount"), 0)
			self.assertEqual(get_contract_available_credit_balance(contract), 0)

	def test_concurrent_transfer_and_receipt_cannot_spend_the_same_credit(self):
		self._enable_transfers()
		source, service, _ = self._make_contract_with_service(100)
		destination, _, _ = self._make_contract_with_service(100)
		debt = self._fine(source.name, service.name)
		self._deposit_advance(source.name, 100)
		self._draft_balance_operation(source.name, "Conversion").submit()
		transfer = self._draft_balance_operation(source.name, "Transfer", destination_contract=destination.name)
		receipt = self._draft_credit_receipt(source.name, debt)
		frappe.db.commit()

		transfer_result, receipt_result = _run_two_threads_isolated(
			self.site,
			lambda: frappe.get_doc("Advance Operation", transfer.name).submit().name,
			lambda: frappe.get_doc("Payment Receipt", receipt.name).submit().name,
		)
		frappe.db.commit()
		self.assertEqual(sorted([transfer_result[0], receipt_result[0]]), ["err", "ok"])
		self.assertEqual(get_contract_balance(source.name), 0)
		if transfer_result[0] == "ok":
			self.assertEqual(get_contract_available_credit_balance(destination.name), 100)
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "outstanding_amount"), 100)
		else:
			self.assertEqual(get_contract_balance(destination.name), 0)
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "outstanding_amount"), 0)

	# 4. Two simultaneous Debt Refinancing proposals on the same contract
	def test_04_concurrent_two_refinancing_proposals_same_contract(self):
		c, _cs, _st = self._make_contract_with_service(200)
		_mb, dle = self._make_monthly_dle(c.name)

		def propose():
			ref = frappe.get_doc(
				{
					"doctype": "Debt Refinancing",
					"service_contract": c.name,
					"posting_date": "2026-02-15",
					"start_payment_date": "2026-03-15",
					"installments": 2,
					"down_payment": 0,
					"settled_debts": [{"debt_ledger_entry": dle}],
				}
			).insert(ignore_permissions=True)
			ref.submit()
			return ref.name

		ra, rb = _run_two_threads_isolated(self.site, propose, propose)
		ok_count = sum(1 for r in (ra, rb) if r[0] == "ok")
		self.assertEqual(ok_count, 1, f"Expected exactly 1 active refinancing, got {ra}, {rb}")
		frappe.db.commit()
		active_cnt = frappe.db.count("Debt Refinancing", {"service_contract": c.name, "docstatus": 1, "status": "Active"})
		self.assertEqual(active_cnt, 1)

	# 5. Down payment formalization concurrent with proposal expiration
	def test_05_concurrent_down_payment_vs_expiration(self):
		c, _cs, _st = self._make_contract_with_service(200)
		_mb, dle = self._make_monthly_dle(c.name)
		cs_cfg = frappe.get_single("Collections Settings")
		cs_cfg.require_down_payment = 1
		cs_cfg.minimum_down_payment_percentage = 20
		cs_cfg.down_payment_validity_days = 5
		cs_cfg.save(ignore_permissions=True)
		ref = frappe.get_doc(
			{
				"doctype": "Debt Refinancing",
				"service_contract": c.name,
				"posting_date": "2026-02-15",
				"start_payment_date": "2026-03-15",
				"installments": 2,
				"down_payment": 40,
				"settled_debts": [{"debt_ledger_entry": dle}],
			}
		).insert(ignore_permissions=True)
		ref.submit()
		# Make it past expiration timestamp so expire_overdue_proposals competes with formalization
		frappe.db.set_value("Debt Refinancing", ref.name, "down_payment_expires_at", datetime(2020, 1, 1, 0, 0, 0))
		frappe.db.commit()

		def formalize():
			pr = frappe.get_doc(
				{
					"doctype": "Payment Receipt",
					"service_contract": c.name,
					"payment_date": "2026-02-16",
					"mode_of_payment": "Cash",
					"refinancing_operation_type": "Down Payment Formalization",
					"debt_refinancing": ref.name,
					"cash_received_amount": 40,
				}
			).insert(ignore_permissions=True)
			pr.submit()
			return pr.name

		def expire():
			return expire_overdue_proposals(c.name)

		ra, rb = _run_two_threads_isolated(self.site, formalize, expire)
		frappe.db.commit()
		# Because expires_at is already past, synchronous expiry MUST win and formalization MUST be rejected!
		self.assertEqual(ra[0], "err", f"Expired proposal should not formalize: {ra}")
		self.assertEqual(frappe.db.get_value("Debt Refinancing", ref.name, "status"), "Expired")
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle, "is_reserved"), 0)

	# 6. Down payment formalization concurrent with suspension execution
	def test_06_concurrent_down_payment_vs_suspension_execution(self):
		c, cs, _st = self._make_contract_with_service(200)
		_mb, dle = self._make_monthly_dle(c.name, due_date="2026-02-01")
		cycle = frappe.get_doc(
			{
				"doctype": "Service Status Cycle",
				"service_contract": c.name,
				"contract_service": cs.name,
				"suspension_reason": "Arrears",
				"suspension_order_date": "2026-02-10",
				"scheduled_suspension_date": "2026-02-10",
			}
		).insert(ignore_permissions=True)
		cycle.submit()

		cs_cfg = frappe.get_single("Collections Settings")
		cs_cfg.require_down_payment = 1
		cs_cfg.minimum_down_payment_percentage = 20
		cs_cfg.down_payment_validity_days = 10
		cs_cfg.save(ignore_permissions=True)
		ref = frappe.get_doc(
			{
				"doctype": "Debt Refinancing",
				"service_contract": c.name,
				"posting_date": "2026-02-10",
				"start_payment_date": "2026-03-10",
				"installments": 2,
				"down_payment": 40,
				"settled_debts": [{"debt_ledger_entry": dle}],
			}
		).insert(ignore_permissions=True)
		ref.submit()
		frappe.db.commit()

		def formalize():
			pr = frappe.get_doc(
				{
					"doctype": "Payment Receipt",
					"service_contract": c.name,
					"payment_date": "2026-02-10",
					"mode_of_payment": "Cash",
					"refinancing_operation_type": "Down Payment Formalization",
					"debt_refinancing": ref.name,
					"cash_received_amount": 40,
				}
			).insert(ignore_permissions=True)
			pr.submit()
			return pr.name

		def suspend():
			return execute_suspension(cycle.name, "2026-02-10", evidence="Concurrent cut")

		ra, rb = _run_two_threads_isolated(self.site, formalize, suspend)
		frappe.db.commit()
		# Formalization MUST succeed; suspension MUST fail (blocked while reserved or already cancelled)!
		self.assertEqual(ra[0], "ok", f"Formalization failed: {ra}")
		self.assertEqual(rb[0], "err", f"Suspension should be blocked: {rb}")
		self.assertEqual(frappe.db.get_value("Service Status Cycle", cycle.name, "status"), "Cancelled")
		self.assertEqual(frappe.db.get_value("Contract Service", cs.name, "status"), "Active")

	# 7. Progressive generation concurrent with early installment payment of the same installment
	def test_07_concurrent_progressive_generation_vs_early_installment(self):
		c, _cs, _st = self._make_contract_with_service(400)
		_mb, dle = self._make_monthly_dle(c.name)
		ref = frappe.get_doc(
			{
				"doctype": "Debt Refinancing",
				"service_contract": c.name,
				"posting_date": "2026-02-15",
				"start_payment_date": "2026-03-15",
				"installments": 4,
				"down_payment": 0,
				"settled_debts": [{"debt_ledger_entry": dle}],
			}
		).insert(ignore_permissions=True)
		ref.submit()
		frappe.db.commit()

		def do_gen():
			return generate_due_installments(as_of_date=date(2026, 3, 15), refinancing_name=ref.name)

		def do_early():
			pr = frappe.get_doc(
				{
					"doctype": "Payment Receipt",
					"service_contract": c.name,
					"payment_date": "2026-03-14",
					"mode_of_payment": "Cash",
					"refinancing_operation_type": "Early Installment Payment",
					"debt_refinancing": ref.name,
					"early_installments": [{"installment_number": 1}],
				}
			).insert(ignore_permissions=True)
			pr.submit()
			return pr.name

		ra, rb = _run_two_threads_isolated(self.site, do_gen, do_early)
		frappe.db.commit()
		# Exactly 1 DLE must exist for installment #1 (zero duplicates!)
		inst1_dles = frappe.get_all(
			"Debt Ledger Entry",
			filters={
				"reference_doctype": "Debt Refinancing",
				"reference_name": ref.name,
				"entry_type": "Refinancing Installment",
				"installment_number": 1,
				"docstatus": ["!=", 2],
			},
			pluck="name",
		)
		self.assertEqual(len(inst1_dles), 1, f"Expected 1 DLE for installment #1, got {inst1_dles} ({ra}, {rb})")

	# 8. Two simultaneous extraordinary capital payments on the same refinancing
	def test_08_concurrent_two_capital_payments(self):
		c, _cs, _st = self._make_contract_with_service(1000)
		_mb, dle = self._make_monthly_dle(c.name)
		ref = frappe.get_doc(
			{
				"doctype": "Debt Refinancing",
				"service_contract": c.name,
				"posting_date": "2026-02-15",
				"start_payment_date": "2026-03-15",
				"installments": 5,
				"down_payment": 0,
				"settled_debts": [{"debt_ledger_entry": dle}],
			}
		).insert(ignore_permissions=True)
		ref.submit()
		frappe.db.commit()

		def cap_pay(amt):
			pr = frappe.get_doc(
				{
					"doctype": "Payment Receipt",
					"service_contract": c.name,
					"payment_date": "2026-02-20",
					"mode_of_payment": "Cash",
					"refinancing_operation_type": "Capital Payment",
					"debt_refinancing": ref.name,
					"refinancing_operation_amount": amt,
					"capital_recalculation_mode": "Reduce Installment",
					"cash_received_amount": amt,
				}
			).insert(ignore_permissions=True)
			pr.submit()
			return pr.name

		# Both try to pay 600 on 1,000 -> at most 1 can succeed (2nd exceeds remaining 400)!
		ra, rb = _run_two_threads_isolated(self.site, lambda: cap_pay(600), lambda: cap_pay(600))
		ok_count = sum(1 for r in (ra, rb) if r[0] == "ok")
		self.assertEqual(ok_count, 1, f"Expected exactly 1 capital payment to succeed, got {ra}, {rb}")
		frappe.db.commit()
		self.assertEqual(flt(frappe.db.get_value("Debt Refinancing", ref.name, "unissued_principal")), 400.0)

	# 9. Restructuring concurrent with capital payment on prior refinancing
	def test_09_concurrent_restructuring_vs_payment_on_prior(self):
		c, _cs, _st = self._make_contract_with_service(1000)
		_mb, dle = self._make_monthly_dle(c.name)
		ref1 = frappe.get_doc(
			{
				"doctype": "Debt Refinancing",
				"service_contract": c.name,
				"posting_date": "2026-02-15",
				"start_payment_date": "2026-03-15",
				"installments": 5,
				"down_payment": 0,
				"settled_debts": [{"debt_ledger_entry": dle}],
			}
		).insert(ignore_permissions=True)
		ref1.submit()
		frappe.db.commit()

		def do_restructure():
			ref2 = frappe.get_doc(
				{
					"doctype": "Debt Refinancing",
					"service_contract": c.name,
					"is_restructuring": 1,
					"previous_refinancing": ref1.name,
					"posting_date": "2026-02-20",
					"start_payment_date": "2026-03-20",
					"installments": 6,
					"down_payment": 0,
				}
			).insert(ignore_permissions=True)
			ref2.submit()
			return ref2.name

		def do_cap():
			pr = frappe.get_doc(
				{
					"doctype": "Payment Receipt",
					"service_contract": c.name,
					"payment_date": "2026-02-20",
					"mode_of_payment": "Cash",
					"refinancing_operation_type": "Capital Payment",
					"debt_refinancing": ref1.name,
					"refinancing_operation_amount": 200,
					"capital_recalculation_mode": "Reduce Installment",
					"cash_received_amount": 200,
				}
			).insert(ignore_permissions=True)
			pr.submit()
			return pr.name

		ra, rb = _run_two_threads_isolated(self.site, do_restructure, do_cap)
		frappe.db.commit()
		# Serialized under Service Contract FOR UPDATE lock: total active refinancings must be exactly 1 and balances consistent!
		active_refs = frappe.get_all(
			"Debt Refinancing",
			filters={"service_contract": c.name, "docstatus": 1, "status": "Active"},
			fields=["name", "unissued_principal"],
		)
		self.assertEqual(len(active_refs), 1, f"Must have exactly 1 Active refinancing: {active_refs} ({ra}, {rb})")
		if ra[0] == "ok" and rb[0] == "ok":
			# Capital payment ran first (800 remaining), then restructuring absorbed 800
			self.assertEqual(flt(active_refs[0].unissued_principal), 800.0)
		elif ra[0] == "ok":
			# Restructuring ran first (1000) and blocked capital payment on Restructured ref1
			self.assertEqual(flt(active_refs[0].unissued_principal), 1000.0)
		else:
			self.assertEqual(flt(active_refs[0].unissued_principal), 800.0)

	# 10. Concurrent late payment surcharge materialization on the same Monthly Bill
	def test_10_concurrent_late_surcharge_materialization(self):
		c, _cs, _st = self._make_contract_with_service(200, late_surcharge=True)
		_mb, dle = self._make_monthly_dle(c.name, due_date="2026-02-10")

		def mat(tag):
			return materialize_monthly_bill_late_surcharges(dle, date(2026, 2, 16), "Payment Receipt", f"CONC-{tag}")

		ra, rb = _run_two_threads_isolated(self.site, lambda: mat("A"), lambda: mat("B"))
		frappe.db.commit()
		# Total materialized surcharge days across all Service Charges for dle MUST be exactly 6 (no duplicate days!)
		charges = frappe.get_all(
			"Service Charge",
			filters={"source_dle": dle, "is_automatic_late_surcharge": 1, "docstatus": 1},
			fields=["name", "surcharge_days", "amount"],
		)
		self.assertEqual(sum(int(ch.surcharge_days) for ch in charges), 6, f"Duplicate surcharge days! {charges} ({ra}, {rb})")
		self.assertEqual(sum(flt(ch.amount) for ch in charges), 30.0)

	# 11. Concurrent close_contract vs economic operation (advance deposit)
	def test_11_concurrent_contract_closure_vs_advance_deposit(self):
		c, cs, _st = self._make_contract_with_service(50)
		receipt = self._draft_advance(c.name, 50)
		terminate_service(cs.name, "2026-01-01", "Close before service accrues")
		frappe.db.commit()

		def do_close():
			return close_contract(c.name, "2026-01-01", "Concurrent closure")

		def do_deposit():
			return frappe.get_doc("Payment Receipt", receipt.name).submit().name

		ra, rb = _run_two_threads_isolated(self.site, do_close, do_deposit)
		frappe.db.commit()
		# Mutual exclusion: NEVER both Closed AND non-zero advance balance!
		sc_status = frappe.db.get_value("Service Contract", c.name, "status")
		adv_bal = get_contract_advance_balance(c.name)
		self.assertFalse(
			sc_status == "Closed" and adv_bal > Decimal("0.00"),
			f"Closure & advance both succeeded! status={sc_status}, adv_bal={adv_bal} ({ra}, {rb})",
		)
		self.assertEqual((ra[0], rb[0]), ("ok", "err"))
		self.assertTrue(rb[1].startswith("ValidationError:"), rb)
		self.assertEqual(adv_bal, 0)
		self.assertEqual(sc_status, "Closed")
		self.assertEqual(frappe.db.get_value("Payment Receipt", receipt.name, "docstatus"), 0)
		self._enable_transfers()
		source, _, _ = self._make_contract_with_service(50)
		destination, destination_service, _ = self._make_contract_with_service(50)
		terminate_service(destination_service.name, "2026-01-01", "Close before service accrues")
		self._deposit_advance(source.name, 50)

		def transfer_in():
			return frappe.get_doc({
				"doctype": "Advance Operation", "operation_type": "Transfer",
				"service_contract": source.name, "destination_contract": destination.name, "amount": 50,
				"authorization_reference": "Subscriber requested in person", "reason": "Transfer available balance",
			}).insert().submit().name

		closure, transfer = _run_two_threads_isolated(
			self.site, lambda: close_contract(destination.name, reason="Concurrent closure"), transfer_in,
		)
		frappe.db.commit()
		self.assertEqual(sum(result[0] == "ok" for result in (closure, transfer)), 1, (closure, transfer))
		failed = transfer if closure[0] == "ok" else closure
		self.assertTrue(failed[1].startswith("ValidationError:"), failed)
		self.assertEqual(
			(frappe.db.get_value("Service Contract", destination.name, "status"),
			 get_contract_available_credit_balance(destination.name)),
			("Closed", 0) if closure[0] == "ok" else ("Active", 50),
		)


	def test_monthly_bill_and_conversion_compete_for_the_same_advance(self):
		contract, _, _ = self._make_contract_with_service(100)
		receipt = self._deposit_advance(contract.name, 100)
		conversion = self._draft_balance_operation(contract.name, "Conversion")
		frappe.db.commit()
		billed, converted = _run_two_threads_isolated(
			self.site,
			lambda: self._make_monthly_dle(contract.name, commit=False)[1],
			lambda: frappe.get_doc("Advance Operation", conversion.name).submit().name,
		)
		frappe.db.commit()
		self.assertEqual(billed[0], "ok", (billed, converted))
		self.assertEqual(get_contract_advance_balance(contract.name), 0)
		movement = frappe.db.get_value("Advance Ledger Entry", {
			"service_contract": contract.name, "entry_kind": "Debit",
		}, ["movement_type", "amount", "origin_payment_receipt"], as_dict=True)
		self.assertEqual((movement.amount, movement.origin_payment_receipt), (100, receipt))
		if converted[0] == "ok":
			self.assertEqual(movement.movement_type, "Conversion Out")
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", billed[1], "outstanding_amount"), 100)
			self.assertEqual(get_contract_available_credit_balance(contract.name), 100)
		else:
			self.assertTrue(converted[1].startswith("ValidationError:"), converted)
			self.assertEqual(movement.movement_type, "Automatic Application")
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", billed[1], "advance_applied_amount"), 100)
			self.assertEqual(get_contract_balance(contract.name), 0)

	def test_concurrent_transfers_and_refunds_allow_only_one_withdrawal(self):
		self._enable_transfers()
		for second_operation, first_to_lock in (("Transfer", 0), ("Refund", 0), ("Refund", 1)):
			with self.subTest(second_operation=second_operation, first_to_lock=first_to_lock):
				source, _, _ = self._make_contract_with_service(100)
				destinations = [self._make_contract_with_service(100)[0] for _ in range(2)]
				self._deposit_advance(source.name, 100)
				first = self._draft_balance_operation(source.name, "Transfer", destination_contract=destinations[0].name)
				second = self._draft_balance_operation(
					source.name, second_operation,
					**({"destination_contract": destinations[1].name} if second_operation == "Transfer" else {}),
				)
				frappe.db.commit()
				winner_locked = threading.Event()
				competitor_ready = threading.Event()
				lock_contracts = advance_operation.lock_service_contracts

				def ordered_lock(names):
					if frappe.local.withdrawal_test_index == first_to_lock:
						lock_contracts(names)
						winner_locked.set()
						self.assertTrue(competitor_ready.wait(timeout=10))
					else:
						self.assertTrue(winner_locked.wait(timeout=10))
						competitor_ready.set()
						lock_contracts(names)

				def submit_operation(name, index):
					frappe.local.withdrawal_test_index = index
					return frappe.get_doc("Advance Operation", name).submit().name

				with patch.object(advance_operation, "lock_service_contracts", ordered_lock):
					results = _run_two_threads_isolated(
						self.site, lambda: submit_operation(first.name, 0), lambda: submit_operation(second.name, 1),
					)
				frappe.db.commit()
				winner = (first, second)[first_to_lock]
				self.assertEqual(results[first_to_lock], ("ok", winner.name))
				rejected, reason = results[1 - first_to_lock]
				self.assertEqual(rejected, "err", results)
				self.assertRegex(reason, r"^ValidationError: Requested amount .* exceeds the eligible balance")
				self.assertEqual(get_contract_balance(source.name), Decimal("0"))
				withdrawals = frappe.get_all("Advance Ledger Entry", filters={
					"service_contract": source.name, "reference_doctype": "Advance Operation",
					"movement_type": ["in", ["Transfer Out", "Refund"]],
				}, fields=["reference_name", "amount"])
				self.assertEqual(len(withdrawals), 1)
				self.assertEqual(withdrawals[0].reference_name, winner.name)
				quantum, _precision = get_currency_quantum()
				self.assertEqual(to_decimal(withdrawals[0].amount, quantum), Decimal("100"))
				destination_balances = [get_contract_available_credit_balance(dest.name) for dest in destinations]
				outflow = to_decimal(frappe.db.get_value("Advance Operation", winner.name, "cash_outflow"), quantum)
				expected_first_destination = Decimal("100") if first_to_lock == 0 else Decimal("0")
				self.assertEqual(destination_balances, [expected_first_destination, Decimal("0")])
				self.assertEqual(sum(destination_balances) + outflow, Decimal("100"))

	def test_reversal_and_receipt_cannot_both_spend_converted_credit(self):
		contract, service, _ = self._make_contract_with_service(100)
		debt = self._fine(contract.name, service.name)
		self._deposit_advance(contract.name, 100)
		conversion = self._draft_balance_operation(contract.name, "Conversion").submit()
		receipt = self._draft_credit_receipt(contract.name, debt)
		frappe.db.commit()
		reversal, settled = _run_two_threads_isolated(
			self.site,
			lambda: frappe.get_doc("Advance Operation", conversion.name).cancel().name,
			lambda: frappe.get_doc("Payment Receipt", receipt.name).submit().name,
		)
		frappe.db.commit()
		self.assertEqual(sorted([reversal[0], settled[0]]), ["err", "ok"], (reversal, settled))
		self.assertEqual(get_contract_available_credit_balance(contract.name), 0)
		self.assertEqual(get_contract_advance_balance(contract.name), 100 if reversal[0] == "ok" else 0)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "outstanding_amount"),
			100 if reversal[0] == "ok" else 0)

	def test_independent_receipt_deposits_can_open_adjacent_fifo_ranges(self):
		from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import AdvanceLedgerEntry

		contracts = [self._make_contract_with_service(100)[0].name for _ in range(2)]
		drafts = [self._draft_advance(name, 100).name for name in contracts]
		frappe.db.commit()
		ready = threading.Barrier(2, timeout=15)
		autoname = AdvanceLedgerEntry.autoname

		def synchronized_name(entry):
			# Both balances have been checked. Neither writer owns the series yet.
			ready.wait()
			autoname(entry)

		with patch.object(AdvanceLedgerEntry, "autoname", synchronized_name):
			results = _run_two_threads_isolated(
				self.site,
				lambda: frappe.get_doc("Payment Receipt", drafts[0]).submit().name,
				lambda: frappe.get_doc("Payment Receipt", drafts[1]).submit().name,
			)
		frappe.db.rollback()
		self.assertEqual(results, (("ok", drafts[0]), ("ok", drafts[1])))
		for name, receipt in zip(contracts, drafts, strict=True):
			self.assertEqual(get_contract_advance_balance(name), 100)
			self.assertEqual(frappe.db.count("Advance Ledger Entry", {"service_contract": name}), 1)
			self.assertEqual(frappe.db.get_value("Advance Ledger Entry", {"service_contract": name},
				["origin_payment_receipt", "amount", "remaining_amount", "pool_balance_after"]),
				(receipt, 100, 100, 100))

	def test_receipt_deposit_and_monthly_consumption_remain_consistent(self):
		for order in ("receipt_first", "bill_first", "stale_receipt"):
			with self.subTest(order=order):
				self._check_monthly_consumption_order(order)

	def _check_monthly_consumption_order(self, order):
		contract, _, _ = self._make_contract_with_service(100)
		draft = self._draft_advance(contract.name, 100)
		frappe.db.commit()
		snapshot_ready = threading.Event()
		bill_committed = threading.Event()
		receipt_posted = threading.Event()

		def bill():
			if order == "receipt_first":
				self.assertEqual(get_contract_advance_balance(contract.name), 0)
				snapshot_ready.set()
				self.assertTrue(receipt_posted.wait(timeout=15))
			elif order == "stale_receipt":
				self.assertTrue(snapshot_ready.wait(timeout=15))
			debt = self._make_monthly_dle(contract.name, commit=False)[1]
			frappe.db.after_commit.add(bill_committed.set)
			return debt

		def receive():
			if order == "receipt_first":
				self.assertTrue(snapshot_ready.wait(timeout=15))
			elif order == "bill_first":
				self.assertTrue(bill_committed.wait(timeout=15))
				# Discard any consistent read established during connection setup.
				frappe.db.rollback()
			receipt = frappe.get_doc("Payment Receipt", draft.name)
			if order == "stale_receipt":
				self.assertFalse(frappe.db.exists("Debt Ledger Entry", {"service_contract": contract.name}))
				snapshot_ready.set()
				self.assertTrue(bill_committed.wait(timeout=15))
			receipt.submit()
			receipt_posted.set()
			return receipt.name

		billed, received = _run_two_threads_isolated(self.site, bill, receive)
		frappe.db.commit()
		self.assertEqual(billed[0], "ok", (billed, received))
		ledger = {"service_contract": contract.name}
		if order == "stale_receipt":
			# A new obligation between the snapshot and the locked read must abort submission.
			self.assertEqual(received, ("err", "ValidationError: Execution capability source state has changed."))
			self.assertEqual(frappe.db.get_value("Payment Receipt", draft.name, "docstatus"), 0)
			self.assertEqual(frappe.db.count("Advance Ledger Entry", ledger), 0)
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", billed[1], "outstanding_amount"), 100)
			# The same persisted draft can be reviewed and submitted in a fresh transaction.
			frappe.db.rollback()
			frappe.get_doc("Payment Receipt", draft.name).submit()
			frappe.db.commit()
		else:
			self.assertEqual(received, ("ok", draft.name), (billed, received))

		self.assertEqual(frappe.db.get_value("Payment Receipt", draft.name, "docstatus"), 1)
		self.assertEqual(frappe.db.count("Debt Ledger Entry", ledger), 1)
		advance, outstanding = frappe.db.get_value("Debt Ledger Entry", billed[1],
			["advance_applied_amount", "outstanding_amount"])
		balance = get_contract_advance_balance(contract.name)
		expected = (100, 0, 0) if order == "receipt_first" else (0, 100, 100)
		self.assertEqual((advance, outstanding, balance), expected)
		self.assertEqual(frappe.db.count("Advance Ledger Entry", {**ledger, "entry_kind": "Credit"}), 1)
		self.assertEqual(frappe.db.count("Advance Ledger Entry", {**ledger, "entry_kind": "Debit"}), 1 if advance else 0)

	def test_automatic_application_and_contract_closure_share_contract_lock(self):
		for _ in range(3):
			contract, _, _ = self._make_contract_with_service(100)
			self._deposit_advance(contract.name, 100)
			billed, closed = _run_two_threads_isolated(
				self.site,
				lambda: self._make_monthly_dle(contract.name, commit=False)[1],
				lambda: close_contract(contract.name, "2026-01-31", "Concurrent closure"),
			)
			frappe.db.commit()
			self.assertEqual(billed[0], "ok", (billed, closed))
			self.assertTrue(closed[0] == "err" and closed[1].startswith("ValidationError:"), closed)
			self.assertEqual(frappe.db.get_value("Service Contract", contract.name, "status"), "Active")
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", billed[1], "advance_applied_amount"), 100)
			self.assertEqual(get_contract_advance_balance(contract.name), 0)

	def test_available_credit_payment_rollback_restores_exact_lot_and_obligation(self):
		from qota.collections.doctype.payment_receipt import payment_receipt

		contract, service, _ = self._make_contract_with_service(100)
		debt = self._fine(contract.name, service.name)
		self._deposit_advance(contract.name, 100)
		self._draft_balance_operation(contract.name, "Conversion").submit()
		draft = self._draft_credit_receipt(contract.name, debt)
		frappe.db.commit()
		settlement = payment_receipt.apply_dle_settlement

		def interrupt(name, **kwargs):
			if name == debt:
				self.assertEqual(frappe.db.count("Advance Ledger Entry", {
					"service_contract": contract.name, "movement_type": "Credit Application",
				}), 1)
				raise RuntimeError("Injected failure before DLE settlement")
			return settlement(name, **kwargs)

		with patch.object(payment_receipt, "apply_dle_settlement", interrupt):
			result, other = _run_two_threads_isolated(
				self.site, lambda: frappe.get_doc("Payment Receipt", draft.name).submit().name, lambda: None,
			)
		frappe.db.commit()
		self.assertEqual(result, ("err", "RuntimeError: Injected failure before DLE settlement"))
		self.assertEqual(other, ("ok", None))
		self.assertEqual(get_contract_available_credit_balance(contract.name), 100)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "outstanding_amount"), 100)
		self.assertEqual(frappe.db.get_value("Payment Receipt", draft.name, "docstatus"), 0)
		self.assertEqual(frappe.db.count("Advance Ledger Entry", {
			"service_contract": contract.name, "movement_type": "Credit Application",
		}), 0)

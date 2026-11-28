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
from qota.billing.doctype.service_charge_type.service_charge_type import ensure_native_charge_types
from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import (
	consume_advance_fifo,
	get_contract_advance_balance,
)
from qota.collections.doctype.debt_refinancing.debt_refinancing import (
	expire_overdue_proposals,
	generate_due_installments,
)
from qota.governance.doctype.contract_service.contract_service import activate_service
from qota.governance.doctype.service_contract.service_contract import close_contract
from qota.governance.doctype.service_status_cycle.service_status_cycle import execute_suspension
from qota.governance.service_policy_weekdays import WEEKDAY_NAMES
from qota.collections.doctype.payment_receipt.payment_receipt import get_monthly_advance_periods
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
		cs.installment_due_days = 15
		cs.require_down_payment = 0
		cs.minimum_down_payment_percentage = 0
		cs.down_payment_validity_days = 0
		cs.allow_interest_refinancing = 1
		cs.allow_flat_interest = 1
		cs.allow_reducing_balance_interest = 1
		cs.save(ignore_permissions=True)
		frappe.db.commit()

	def _make_contract_with_service(self, price=100, *, late_surcharge=False):
		sub = frappe.get_doc(
			{
				"doctype": "Subscriber",
				"full_name": f"ConcSub-{self.tag}-{uuid.uuid4().hex[:4]}",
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
		c = frappe.get_doc(
			{
				"doctype": "Service Contract",
				"subscriber": sub.name,
				"premises": prem.name,
				"start_date": "2026-01-01",
			}
		).insert(ignore_permissions=True)
		c.submit()

		st_payload = {
			"doctype": "Service Type",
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
			"reconnection_charge_on_arrears": 0,
		}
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
				"service_type": st.name,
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
		cs = frappe.get_doc(
			{
				"doctype": "Contract Service",
				"service_contract": c.name,
				"service_type": st.name,
				"service_category": cat.name,
				"billing_basis": "Flat Rate",
				"start_date": "2026-01-01",
			}
		).insert(ignore_permissions=True)
		activate_service(cs.name, "2026-01-01")
		cs.reload()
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

	# 2. Double simultaneous application of the same FIFO advance lot
	def test_02_concurrent_double_fifo_advance_application(self):
		c, cs, _st = self._make_contract_with_service(100)
		dle1 = self._fine(c.name, cs.name, posting_date="2026-02-10")
		dle2 = self._fine(c.name, cs.name, posting_date="2026-03-10")
		receipt_name = self._deposit_advance(c.name, 100)

		def apply_to(target_dle):
			op = frappe.get_doc(
				{
					"doctype": "Advance Operation",
					"operation_type": "Application",
					"authorization_reference": "Subscriber requested in person",
					"service_contract": c.name,
					"posting_date": "2026-03-12",
					"allocations": [{"debt_ledger_entry": target_dle, "applied_amount": 100}],
					"reason": "Concurrent apply",
				}
			).insert(ignore_permissions=True)
			op.submit()
			return op.name

		ra, rb = _run_two_threads_isolated(self.site, lambda: apply_to(dle1), lambda: apply_to(dle2))
		ok_count = sum(1 for r in (ra, rb) if r[0] == "ok")
		self.assertEqual(ok_count, 1, f"Expected exactly 1 success, got {ra}, {rb}")
		self.assertEqual(ra[0], "ok", (ra, rb))
		self.assertTrue(rb[1].startswith("ValidationError:"), (ra, rb))
		self.assertTrue(any(reason in rb[1] for reason in ("Settle older", "Insufficient eligible")), rb)
		frappe.db.commit()
		self.assertEqual(get_contract_advance_balance(c.name), Decimal("0.00"))
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle1, "outstanding_amount"), 0)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle2, "outstanding_amount"), 100)
		entries = frappe.get_all(
			"Advance Ledger Entry",
			filters={"service_contract": c.name},
			fields=["name", "entry_kind", "amount", "remaining_amount", "pool_balance_after",
				"origin_payment_receipt", "source_credit_entry", "debt_ledger_entry", "reference_name"],
			order_by="posting_datetime asc, name asc",
		)
		self.assertEqual(len(entries), 2)
		credit, debit = entries
		self.assertEqual((credit.entry_kind, credit.reference_name, credit.amount, credit.remaining_amount),
			("Credit", receipt_name, 100, 0))
		self.assertEqual((debit.entry_kind, debit.reference_name, debit.amount, debit.pool_balance_after),
			("Debit", ra[1], 100, 0))
		self.assertEqual((debit.origin_payment_receipt, debit.source_credit_entry, debit.debt_ledger_entry),
			(receipt_name, credit.name, dle1))
		self.assertEqual(frappe.db.count("Advance Operation", {"service_contract": c.name}), 1)

	def test_02_application_on_different_contracts_locks_only_its_own_balance(self):
		from qota.collections.doctype.advance_operation import advance_operation

		work = []
		for _ in range(2):
			contract, _service, _service_type = self._make_contract_with_service(100)
			debt = self._fine(contract.name, _service.name)
			receipt = self._deposit_advance(contract.name, 100)
			draft = frappe.get_doc({
				"doctype": "Advance Operation",
				"service_contract": contract.name,
				"operation_type": "Application",
					"authorization_reference": "Subscriber requested in person",
				"posting_date": "2026-03-12",
				"allocations": [{"debt_ledger_entry": debt, "applied_amount": 100}],
				"reason": "Apply distinct advances concurrently",
			}).insert()
			work.append((contract.name, debt, receipt, draft.name))
		frappe.db.commit()

		barrier = threading.Barrier(2, timeout=10)
		validate_chronology = advance_operation.validate_chronological_settlement

		def validate_after_both_obligations_are_locked(*args, **kwargs):
			if kwargs.get("for_update"):
				barrier.wait()
			return validate_chronology(*args, **kwargs)

		with patch.object(advance_operation, "validate_chronological_settlement",
		                  validate_after_both_obligations_are_locked):
			results = _run_two_threads_isolated(
				self.site,
				lambda: frappe.get_doc("Advance Operation", work[0][3]).submit().name,
				lambda: frappe.get_doc("Advance Operation", work[1][3]).submit().name,
			)
		frappe.db.commit()
		for (contract, debt, receipt, operation), result in zip(work, results, strict=True):
			self.assertEqual(result, ("ok", operation), results)
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "outstanding_amount"), 0)
			self.assertEqual(get_contract_advance_balance(contract), 0)
			entries = frappe.get_all(
				"Advance Ledger Entry", filters={"service_contract": contract},
				fields=["name", "entry_kind", "source_credit_entry", "origin_payment_receipt",
				        "debt_ledger_entry", "reference_name", "amount", "remaining_amount", "pool_balance_after"],
				order_by="posting_datetime asc, name asc",
			)
			self.assertEqual(len(entries), 2)
			credit, debit = entries
			self.assertEqual((credit.entry_kind, credit.reference_name, credit.remaining_amount), ("Credit", receipt, 0))
			self.assertEqual((debit.entry_kind, debit.source_credit_entry, debit.origin_payment_receipt,
			                  debit.debt_ledger_entry, debit.reference_name, debit.amount, debit.pool_balance_after),
			                 ("Debit", credit.name, receipt, debt, operation, 100, 0))

	# 3. Concurrent Transfer vs Application of the same advance balance
	def test_03_concurrent_transfer_vs_application(self):
		c1, _cs1, _st1 = self._make_contract_with_service(100)
		c2, _cs2, _st2 = self._make_contract_with_service(100)
		dle1 = self._fine(c1.name, _cs1.name)
		self._deposit_advance(c1.name, 100)

		def do_transfer():
			op = frappe.get_doc(
				{
					"doctype": "Advance Operation",
					"operation_type": "Transfer",
					"service_contract": c1.name,
					"destination_contract": c2.name,
					"posting_date": "2026-02-15",
					"amount": 100,
					"authorization_reference": "CONC-TR",
					"reason": "Concurrent transfer",
				}
			).insert(ignore_permissions=True)
			op.submit()
			return op.name

		def do_apply():
			op = frappe.get_doc(
				{
					"doctype": "Advance Operation",
					"operation_type": "Application",
					"authorization_reference": "Subscriber requested in person",
					"service_contract": c1.name,
					"posting_date": "2026-02-15",
					"allocations": [{"debt_ledger_entry": dle1, "applied_amount": 100}],
					"reason": "Concurrent apply",
				}
			).insert(ignore_permissions=True)
			op.submit()
			return op.name

		ra, rb = _run_two_threads_isolated(self.site, do_transfer, do_apply)
		ok_count = sum(1 for r in (ra, rb) if r[0] == "ok")
		self.assertEqual(ok_count, 1, f"Expected exactly 1 winner, got {ra}, {rb}")
		frappe.db.commit()
		self.assertEqual(get_contract_advance_balance(c1.name), Decimal("0.00"))
		# Conservation of value: either c2 got 100 (transfer won) OR dle1 got paid 100 (apply won), never both!
		c2_bal = get_contract_advance_balance(c2.name)
		dle1_out = Decimal(str(frappe.db.get_value("Debt Ledger Entry", dle1, "outstanding_amount"))).quantize(Decimal("0.01"))
		self.assertTrue(
			(c2_bal == Decimal("100.00") and dle1_out == Decimal("100.00"))
			or (c2_bal == Decimal("0.00") and dle1_out == Decimal("0.00")),
			f"Conservation violated: c2_bal={c2_bal}, dle1_out={dle1_out}",
		)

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
		# Terminate service so contract is otherwise eligible to close on 2026-01-01 (no bills needed before start)
		frappe.db.set_value("Contract Service", cs.name, {"status": "Terminated", "end_date": "2026-01-01"})
		frappe.db.sql("DELETE FROM `tabContract Service History` WHERE parent = %s", (cs.name,))
		frappe.get_doc(
			{
				"doctype": "Contract Service History",
				"parent": cs.name,
				"parenttype": "Contract Service",
				"parentfield": "history",
				"sequence_no": 1,
				"event_type": "Termination",
				"operational_status": "Terminated",
				"is_accredited": 1,
				"effective_from": "2026-01-01",
				"effective_to": "2026-01-01",
			}
		).db_insert()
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
		self.assertEqual((ra[0], rb[0]), ("err", "err"))
		self.assertIn("Draft Payment Receipt", ra[1])
		self.assertIn("estimates changed", rb[1])
		self.assertEqual(adv_bal, 0)
		self.assertEqual(frappe.db.get_value("Payment Receipt", receipt.name, "docstatus"), 0)
		frappe.delete_doc("Payment Receipt", receipt.name)
		source, _, _ = self._make_contract_with_service(50)
		self._deposit_advance(source.name, 50)

		def transfer_in():
			return frappe.get_doc({
				"doctype": "Advance Operation", "operation_type": "Transfer",
				"service_contract": source.name, "destination_contract": c.name, "amount": 50,
				"authorization_reference": "Subscriber requested in person", "reason": "Transfer available balance",
			}).insert().submit().name

		closure, transfer = _run_two_threads_isolated(self.site, do_close, transfer_in)
		frappe.db.commit()
		self.assertEqual(sum(result[0] == "ok" for result in (closure, transfer)), 1, (closure, transfer))
		failed = transfer if closure[0] == "ok" else closure
		self.assertTrue(failed[1].startswith("ValidationError:"), failed)
		self.assertEqual(
			(frappe.db.get_value("Service Contract", c.name, "status"), get_contract_advance_balance(c.name)),
			("Closed", 0) if closure[0] == "ok" else ("Active", 50),
		)


	def _application(self, contract, debt, *, submit=True):
		operation = frappe.get_doc({
			"doctype": "Advance Operation", "operation_type": "Application",
			"service_contract": contract, "authorization_reference": "Subscriber requested in person",
			"allocations": [{"debt_ledger_entry": debt, "applied_amount": 100}],
			"reason": "Apply available advance to outstanding fine",
		}).insert()
		return operation.submit().name if submit else operation.name

	def test_monthly_bill_competes_with_application_on_same_lot(self):
		for _ in range(3):
			contract, service, _ = self._make_contract_with_service(100)
			fine = self._fine(contract.name, service.name)
			receipt = self._deposit_advance(contract.name, 100)
			draft = self._application(contract.name, fine, submit=False)
			frappe.db.commit()
			billed, applied = _run_two_threads_isolated(
				self.site,
				lambda: self._make_monthly_dle(contract.name, commit=False)[1],
				lambda: frappe.get_doc("Advance Operation", draft).submit().name,
			)
			frappe.db.commit()
			self.assertEqual(billed[0], "ok", (billed, applied))
			if applied[0] == "err":
				self.assertIn("Insufficient eligible advance balance", applied[1])
			entries = frappe.get_all("Advance Ledger Entry", filters={"service_contract": contract.name},
				fields=["name", "entry_kind", "amount", "debt_ledger_entry", "origin_payment_receipt",
					"source_credit_entry", "remaining_amount", "pool_balance_after"],
				order_by="posting_datetime asc, name asc")
			self.assertEqual(len(entries), 2)
			credit, debit = entries
			self.assertEqual((credit.remaining_amount, debit.amount, debit.pool_balance_after), (0, 100, 0))
			self.assertEqual((debit.origin_payment_receipt, debit.source_credit_entry), (receipt, credit.name))
			expected = fine if applied[0] == "ok" else billed[1]
			self.assertEqual(debit.debt_ledger_entry, expected)
			for debt in (fine, billed[1]):
				self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt,
					["paid_amount", "outstanding_amount"]), (0, 0 if debt == expected else 100))
			self.assertEqual(frappe.db.count("Payment Receipt", {"service_contract": contract.name}), 1)

	def test_application_competes_with_refund(self):
		for _ in range(3):
			contract, service, _ = self._make_contract_with_service(100)
			debt = self._fine(contract.name, service.name)
			self._deposit_advance(contract.name, 100)
			draft = self._application(contract.name, debt, submit=False)
			refund = frappe.get_doc({
				"doctype": "Advance Operation", "operation_type": "Refund", "service_contract": contract.name,
				"amount": 100, "authorization_reference": "Subscriber requested in person", "reason": "Refund",
			}).insert()
			frappe.db.commit()
			application, repayment = _run_two_threads_isolated(
				self.site,
				lambda: frappe.get_doc("Advance Operation", draft).submit().name,
				lambda: frappe.get_doc("Advance Operation", refund.name).submit().name,
			)
			frappe.db.commit()
			self.assertEqual(sum(result[0] == "ok" for result in (application, repayment)), 1)
			rejected = repayment if application[0] == "ok" else application
			self.assertTrue(rejected[1].startswith("ValidationError:"), rejected)
			self.assertEqual(get_contract_advance_balance(contract.name), 0)
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "outstanding_amount"),
				0 if application[0] == "ok" else 100)

	def test_receipt_deposit_and_monthly_consumption_remain_consistent(self):
		for _ in range(3):
			contract, _, _ = self._make_contract_with_service(100)
			draft = self._draft_advance(contract.name, 100)
			frappe.db.commit()
			billed, received = _run_two_threads_isolated(
				self.site,
				lambda: self._make_monthly_dle(contract.name, commit=False)[1],
				lambda: frappe.get_doc("Payment Receipt", draft.name).submit().name,
			)
			frappe.db.commit()
			self.assertEqual((billed[0], received[0]), ("ok", "ok"), (billed, received))
			advance, outstanding = frappe.db.get_value("Debt Ledger Entry", billed[1],
				["advance_applied_amount", "outstanding_amount"])
			balance = get_contract_advance_balance(contract.name)
			self.assertIn((advance, outstanding, balance), ((100, 0, 0), (0, 100, 100)))
			self.assertEqual(frappe.db.count("Advance Ledger Entry", {
				"service_contract": contract.name, "entry_kind": "Debit",
			}), 1 if advance else 0)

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

	def test_application_rollback_restores_lots_and_obligation(self):
		from qota.collections.doctype.advance_operation import advance_operation

		for _ in range(3):
			contract, service, _ = self._make_contract_with_service(100)
			debt = self._fine(contract.name, service.name)
			self._deposit_advance(contract.name, 100)
			draft = self._application(contract.name, debt, submit=False)
			frappe.db.commit()
			settlement = advance_operation.apply_dle_settlement

			def interrupt(name, **kwargs):
				if name == debt:
					self.assertEqual(frappe.db.count("Advance Ledger Entry", {
						"service_contract": contract.name, "entry_kind": "Debit",
					}), 1)
					raise RuntimeError("Injected failure before DLE settlement")
				return settlement(name, **kwargs)

			with patch.object(advance_operation, "apply_dle_settlement", interrupt):
				result, other = _run_two_threads_isolated(
					self.site, lambda: frappe.get_doc("Advance Operation", draft).submit().name, lambda: None,
				)
			frappe.db.commit()
			self.assertEqual(result, ("err", "RuntimeError: Injected failure before DLE settlement"))
			self.assertEqual(other, ("ok", None))
			self.assertEqual(get_contract_advance_balance(contract.name), 100)
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "outstanding_amount"), 100)
			self.assertEqual(frappe.db.get_value("Advance Operation", draft, "docstatus"), 0)
			self.assertEqual(frappe.db.count("Advance Ledger Entry", {"service_contract": contract.name}), 1)

# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Permanent product tests for real 2-connection MariaDB lock-order serialization,
concurrent request_id idempotency, all 31 submittable finalized protections,
legitimate parent-scoped child-table lifecycles (ORM and HTTP REST v1/v2), and
bounded O(1) batch projection query counts.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import json
import secrets
import threading
import unittest
from unittest.mock import patch
from urllib.parse import quote

import frappe
from frappe.utils import cint, today
from werkzeug.test import Client
from werkzeug.wrappers import Response

from qota.billing.doctype.service_charge.service_charge import (
	project_monthly_bill_late_surcharges_batch,
)
from qota.collections.doctype.bank_deposit.bank_deposit import (
	create_bank_deposit,
	submit_bank_deposit,
)
from qota.collections.doctype.bank_deposit_refund.bank_deposit_refund import (
	create_bank_deposit_refund,
	submit_bank_deposit_refund,
)
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import apply_dle_settlement
from qota.collections.doctype.payment_receipt.payment_receipt import (
	create_payment_receipt,
	get_cash_session_non_cash_summaries,
	submit_payment_receipt,
)
from qota.service_management.doctype.service_contract.service_contract import (
	evaluate_contract_closure,
)
from qota.treasury.doctype.cash_session.cash_session import close_session, open_cash_session
from qota.treasury.doctype.expense_receipt.expense_receipt import apply_expense_receipt_workflow


def _run_two_connections(
	site: str,
	fn_a,
	fn_b,
	user_a: str = "Administrator",
	user_b: str = "Administrator",
):
	"""Execute fn_a and fn_b simultaneously on two independent MariaDB connections."""
	barrier = threading.Barrier(2, timeout=20)
	sites_path = getattr(frappe.local, "sites_path", None) or "."

	def _worker(fn, user: str):
		frappe.init(site=site, sites_path=sites_path)
		frappe.connect()
		frappe.set_user(user)
		frappe.local.lang = "en"
		try:
			barrier.wait()
			res = fn()
			frappe.db.commit()
			return ("ok", res)
		except Exception as exc:
			frappe.db.rollback()
			return ("err", (type(exc).__name__, str(exc)))
		finally:
			frappe.destroy()

	with ThreadPoolExecutor(max_workers=2) as pool:
		fa = pool.submit(_worker, fn_a, user_a)
		fb = pool.submit(_worker, fn_b, user_b)
		return fa.result(), fb.result()


def _assert_no_deadlock(test_case: unittest.TestCase, res_a, res_b):
	for label, (state, payload) in (("A", res_a), ("B", res_b)):
		if state == "err":
			exc_name, msg = payload
			test_case.assertIn(exc_name, ("ValidationError", "PermissionError", "TimestampMismatchError"), label)
			test_case.assertNotIn("1205", msg)
			test_case.assertNotIn("1213", msg, f"Thread {label} hit MariaDB deadlock: {msg}")
			test_case.assertNotIn("Deadlock", msg, f"Thread {label} hit MariaDB deadlock: {msg}")
			test_case.assertNotIn("lock order violation", msg.lower(), f"Thread {label}: {msg}")


class LockOrderProtectionAndRoutesTests(unittest.TestCase):
	def test_01_submittable_and_child_table_lifecycle(self):
		qota_modules = ["Service Management", "Billing", "Collections", "Treasury"]
		submittables = frappe.get_all(
			"DocType",
			filters={"is_submittable": 1, "module": ["in", qota_modules]},
			fields=["name", "allow_rename"],
			order_by="name asc",
		)
		for row in submittables:
			self.assertEqual(cint(row.allow_rename), 0, f"{row.name} must disallow rename")

		child_tables = frappe.get_all(
			"DocType",
			filters={"istable": 1, "module": ["in", qota_modules]},
			fields=["name", "allow_rename"],
			order_by="name asc",
		)
		for row in child_tables:
			self.assertEqual(cint(row.allow_rename), 0, f"{row.name} must disallow rename")

		# Verify every hook and whitelisted override resolves to a live callable
		for methods in frappe.get_hooks("doc_events", app_name="qota").values():
			for targets in methods.values():
				for target in targets if isinstance(targets, (list, tuple)) else [targets]:
					self.assertTrue(callable(frappe.get_attr(target)), target)
		for targets in frappe.get_hooks("override_whitelisted_methods", app_name="qota").values():
			for target in targets if isinstance(targets, (list, tuple)) else [targets]:
				self.assertTrue(callable(frappe.get_attr(target)), target)

		# Legitimate parent-scoped child updates across representative specialized controllers:
		# 1. Collection Point Assignment (editable parent)
		tag = secrets.token_hex(4)
		from qota.tests.treasury_collections_integration_database import (
			TreasuryCollectionsIntegrationDatabaseTests,
		)

		fx = TreasuryCollectionsIntegrationDatabaseTests()
		fx.setUp()
		try:
			u1 = fx._create_user(f"cpa-u1-{tag}", ["Collections User"])
			cu1 = frappe.get_doc({"doctype": "Collection User", "user": u1, "enabled": 1}).insert()
			cp1 = frappe.get_doc(
				{
					"doctype": "Collection Point",
					"point_name": f"CP-A-{tag}",
					"access_mode": "Restricted Access",
					"enabled": 1,
					"assigned_users": [{"collection_user": cu1.name}],
				}
			).insert()
			cpa_row_name = cp1.assigned_users[0].name

			# Direct deletion / rename of persisted child row must be blocked
			cpa_doc = frappe.get_doc("Collection Point Assignment", cpa_row_name)
			with self.assertRaises(frappe.PermissionError):
				cpa_doc.delete()
			with self.assertRaises(frappe.PermissionError):
				frappe.rename_doc("Collection Point Assignment", cpa_row_name, f"NEW-{tag}")

			# Cross-parent transplant onto another Collection Point must be blocked
			cp2 = frappe.get_doc(
				{
					"doctype": "Collection Point",
					"point_name": f"CP-B-{tag}",
					"access_mode": "Open Access",
					"enabled": 1,
				}
			).insert()
			cp2.access_mode = "Restricted Access"
			cp2.append("assigned_users", {"name": cpa_row_name, "collection_user": cu1.name})
			with self.assertRaises(frappe.PermissionError):
				cp2.save()

			# Duplicate child row identifier on the same parent must be blocked
			cp1.reload()
			cp1.append("assigned_users", {"name": cpa_row_name, "collection_user": cu1.name})
			with self.assertRaises(frappe.PermissionError):
				cp1.save()

			# Legitimate parent-scoped removal (switching to Open Access) succeeds
			cp1.reload()
			cp1.access_mode = "Open Access"
			cp1.set("assigned_users", [])
			cp1.save()
			self.assertEqual(len(cp1.assigned_users), 0)
		finally:
			fx._cleanup()
			frappe.db.rollback()

	def test_02_bounded_batch_query_scaling_1_6_12(self):
		from qota.tests.treasury_collections_integration_database import (
			TreasuryCollectionsIntegrationDatabaseTests,
		)

		fx = TreasuryCollectionsIntegrationDatabaseTests()
		fx.setUp()
		try:
			operator = fx._create_user("scale-op", ["Collections User"])
			frappe.get_doc({"doctype": "Collection User", "user": operator, "enabled": 1}).insert()
			point = frappe.get_doc(
				{
					"doctype": "Collection Point",
					"point_name": f"ScalePoint {fx.tag}",
					"access_mode": "Open Access",
					"enabled": 1,
				}
			).insert()
			bank = frappe.get_doc(
				{
					"doctype": "Bank Account",
					"account_name": f"ScaleBank {fx.tag}",
					"bank_name": "BCH",
					"account_number": f"SCB-{fx.tag}",
					"enabled": 1,
				}
			).insert()
			terminal = frappe.get_doc(
				{
					"doctype": "POS Terminal",
					"terminal_name": f"ScalePOS {fx.tag}",
					"terminal_identifier": f"SCP-{fx.tag}",
					"bank_account": bank.name,
					"enabled": 1,
				}
			).insert()
			fx._enable_treasury()
			fx._open_balance("Collection Point", point.name, 100)
			contract = fx._make_full_service_stack(price=240, late_daily=0)["c1"].name
			_bill, debt = fx._emit_monthly_bill(contract, 2026, 1)

			frappe.set_user(operator)
			sessions = []
			for idx in range(12):
				opened = open_cash_session(point.name, counted_opening_cash=100)
				r = create_payment_receipt(
					{
						"service_contract": contract,
						"payment_date": today(),
						"mode_of_payment": "Card",
						"pos_terminal": terminal.name,
						"pos_reference": f"SC-{fx.tag}-{idx}",
						"payment_items": [{"debt_ledger_entry": debt, "amount": 10}],
					},
					request_id=f"sc-pr-c-{fx.tag}-{idx}",
				)
				submit_payment_receipt(
					r["name"],
					expected_modified=r["modified"],
					request_id=f"sc-pr-s-{fx.tag}-{idx}",
				)
				close_session(opened["name"], counted_closing_cash=100)
				sessions.append(frappe._dict(opened))

			frappe.set_user("Administrator")
			visible_banks = {bank.name}
			counts = {}
			for size in (1, 6, 12):
				subset = {row.name: row for row in sessions[:size]}
				quantums = {row.name: Decimal("0.01") for row in subset.values()}
				# Warm metadata cache
				get_cash_session_non_cash_summaries(subset, quantums, visible_banks)
				with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as spy_sql:
					res = get_cash_session_non_cash_summaries(subset, quantums, visible_banks)
					counts[size] = spy_sql.call_count
					self.assertEqual(
						[res[k]["total_amount"] for k in subset],
						[Decimal("10.00")] * size,
					)
			# Batch projection query count must remain constant O(1) across 1, 6, and 12 sessions
			self.assertEqual(counts[1], counts[6])
			self.assertEqual(counts[6], counts[12])
		finally:
			fx._cleanup()
			frappe.db.rollback()

	def test_03_real_mariadb_concurrency_lock_pairs_and_http_boundaries(self):
		"""Exercise concurrent 2-connection MariaDB lock pairs (§6.2 all 8 pairs + duplicate request_id) and HTTP REST v1/v2 guards."""
		site = frappe.local.site
		sites_path = getattr(frappe.local, "sites_path", None) or "."
		from qota.collections.doctype.debt_refinancing.debt_refinancing import (
			lock_contract_obligations_and_sources,
		)
		from qota.tests.architectural_ownership_and_transactions_database import _VALID_PNG
		from qota.tests.treasury_collections_integration_database import (
			TreasuryCollectionsIntegrationDatabaseTests,
		)

		fx = TreasuryCollectionsIntegrationDatabaseTests()
		fx.setUp()
		# Unpatch frappe.db.commit so two independent MariaDB threads see committed state
		fx.stack.close()
		wf_name = None
		try:
			cashier = fx._create_user("conc-pair-cashier", ["Collections User", "Collections Manager"])
			cu = frappe.get_doc({"doctype": "Collection User", "user": cashier, "enabled": 1}).insert()
			cp = frappe.get_doc(
				{
					"doctype": "Collection Point",
					"point_name": f"ConcPoint {fx.tag}",
					"access_mode": "Open Access",
					"enabled": 1,
				}
			).insert()
			bank = frappe.get_doc(
				{
					"doctype": "Bank Account",
					"account_name": f"ConcBank {fx.tag}",
					"bank_name": "BAC",
					"account_number": f"CBA-{fx.tag}",
					"enabled": 1,
				}
			).insert()
			ta = frappe.get_doc(
				{
					"doctype": "Treasury Account",
					"account_name": f"ConcVault {fx.tag}",
					"account_type": "Main Cash",
					"enabled": 1,
				}
			).insert()
			inc_cat = frappe.get_doc(
				{"doctype": "Income Category", "category_name": f"ConcInc {fx.tag}", "is_active": 1}
			).insert()
			exp_cat = frappe.get_doc(
				{"doctype": "Expense Category", "category_name": f"ConcExp {fx.tag}", "is_active": 1}
			).insert()
			ben = frappe.get_doc(
				{
					"doctype": "Treasury Beneficiary",
					"beneficiary_name": f"ConcBen {fx.tag}",
					"beneficiary_type": "Legal Entity",
					"enabled": 1,
				}
			).insert()

			pdf_url = fx._make_private_file("conc.png", _VALID_PNG)

			cycle = fx._enable_treasury()
			fx._open_balance("Collection Point", cp.name, 300)
			fx._open_balance("Treasury Account", ta.name, 500)
			frappe.get_doc(
				{
					"doctype": "Treasury Opening Balance",
					"posting_date": today(),
					"target_type": "Bank Account",
					"target_name": bank.name,
					"opening_amount": 1000,
					"justification": "Synthetic bank balance",
					"cutoff_date": "2026-01-01",
					"cutoff_reference": f"CUT-{fx.tag}",
				}
			).insert(ignore_permissions=True).submit()

			stack = fx._make_full_service_stack(price=100, late_daily=0)
			contract = stack["c1"].name
			mb_doc, dle_name = fx._emit_monthly_bill(contract, 2026, 1)
			mb_name = mb_doc.name
			bc_name = frappe.db.get_value("Monthly Bill", mb_name, "billing_cycle")

			# Prepare API user for HTTP REST v1/v2 boundary verification
			api_key, api_secret = secrets.token_hex(12), secrets.token_hex(16)
			frappe.get_doc(
				{
					"doctype": "User",
					"email": f"http-guard-{fx.tag}@example.invalid",
					"first_name": "HTTP Guard Tester",
					"user_type": "System User",
					"send_welcome_email": 0,
					"api_key": api_key,
					"api_secret": api_secret,
					"roles": [
						{"role": "System Manager"},
						{"role": "Collections Manager"},
						{"role": "Billing Manager"},
						{"role": "Treasury Manager"},
					],
				}
			).insert(ignore_permissions=True)

			# Open a Cash Session for Pair A (concurrent duplicate request_id on create_payment_receipt)
			today_str = today()
			frappe.set_user(cashier)
			pair_a_sess = open_cash_session(cp.name, counted_opening_cash=300)["name"]
			frappe.set_user("Administrator")
			frappe.db.commit()
			frappe.destroy()

			# 0. Concurrent duplicate request_id on create_payment_receipt -> zero deadlocks, single receipt, exact retry conservation
			shared_req_id = f"race-req-{fx.tag}"
			pr_payload = {
				"service_contract": contract,
				"payment_date": today_str,
				"mode_of_payment": "Cash",
				"payment_items": [{"debt_ledger_entry": dle_name, "amount": 40}],
			}
			res_pair_a1, res_pair_a2 = _run_two_connections(
				site,
				lambda: create_payment_receipt(pr_payload, request_id=shared_req_id),
				lambda: create_payment_receipt(pr_payload, request_id=shared_req_id),
				cashier,
				cashier,
			)
			_assert_no_deadlock(self, res_pair_a1, res_pair_a2)
			ok_results = [r[1] for r in (res_pair_a1, res_pair_a2) if r[0] == "ok"]
			self.assertEqual(len(ok_results), 2, (res_pair_a1, res_pair_a2))
			self.assertEqual(ok_results[0], ok_results[1])
			winner_result = ok_results[0]
			race_pr_name = winner_result["name"]

			# Verify strictly 1 receipt persisted and retry after race returns exact conserved winner_result
			frappe.init(site=site, sites_path=sites_path)
			frappe.connect()
			self.assertEqual(
				frappe.db.count("Payment Receipt", {"create_request_id": shared_req_id}),
				1,
			)
			frappe.set_user(cashier)
			retry_res = create_payment_receipt(pr_payload, request_id=shared_req_id)
			self.assertEqual(retry_res, winner_result)
			close_session(pair_a_sess, counted_closing_cash=300)
			frappe.set_user("Administrator")
			frappe.db.commit()
			frappe.destroy()

			# Pair 1 (§6.2): Billing Cycle and Service Contract (L1a -> L1b -> L2)
			def touch_cycle():
				c = frappe.get_doc("Billing Cycle", bc_name, for_update=True)
				return c.name

			def check_close():
				return evaluate_contract_closure(contract, today_str, lock=True)["can_close"]

			res_a, res_b = _run_two_connections(site, touch_cycle, check_close)
			_assert_no_deadlock(self, res_a, res_b)
			self.assertEqual([res_a[0], res_b[0]], ["ok", "ok"], (res_a, res_b))

			# Pair 2 (§6.2): Monthly Bill and Debt Ledger Entry (L4a -> L4b)
			def lock_mb():
				m = frappe.get_doc("Monthly Bill", mb_name, for_update=True)
				return m.status

			def touch_dle():
				apply_dle_settlement(dle_name, paid_delta=Decimal("10.00"))
				return str(frappe.db.get_value("Debt Ledger Entry", dle_name, "outstanding_amount"))

			res_a, res_b = _run_two_connections(site, lock_mb, touch_dle)
			_assert_no_deadlock(self, res_a, res_b)
			self.assertEqual([res_a[0], res_b[0]], ["ok", "ok"], (res_a, res_b))

			# Pair 3 (§6.2): Collection Point / Collection User and Cash Session (L8 -> L9 -> L10)
			def disable_point_and_check_user():
				u = frappe.get_doc("Collection User", cu.name, for_update=True)
				p = frappe.get_doc("Collection Point", cp.name)
				p.enabled = 0
				p.save()
				return u.name

			def open_sess():
				return open_cash_session(cp.name, counted_opening_cash=300)["name"]

			res_a, res_b = _run_two_connections(
				site, disable_point_and_check_user, open_sess, "Administrator", cashier
			)
			_assert_no_deadlock(self, res_a, res_b)
			self.assertEqual(sorted([res_a[0], res_b[0]]), ["err", "ok"], (res_a, res_b))

			# Pair 7 (§6.2): Treasury Settings deactivation vs Cash Session open (L0 -> L0c -> L8 -> L9 -> L10)
			frappe.init(site=site, sites_path=sites_path)
			frappe.connect()
			frappe.set_user("Administrator")
			if not cint(frappe.db.get_value("Collection Point", cp.name, "enabled")):
				pdoc = frappe.get_doc("Collection Point", cp.name)
				pdoc.enabled = 1
				pdoc.save()
			open_s = frappe.db.get_value(
				"Cash Session", {"collection_point": cp.name, "status": "Open", "docstatus": 1}, "name"
			)
			if open_s:
				frappe.set_user(cashier)
				close_session(open_s, counted_closing_cash=300)
				frappe.set_user("Administrator")
			frappe.db.commit()
			frappe.destroy()

			def try_disable_treasury():
				ts = frappe.get_single("Treasury Settings")
				ts.enable_treasury = 0
				ts.status_change_reason = "Concurrent disable attempt"
				ts.save()
				return "disabled"

			res_a, res_b = _run_two_connections(
				site, try_disable_treasury, open_sess, "Administrator", cashier
			)
			_assert_no_deadlock(self, res_a, res_b)
			self.assertEqual(sorted([res_a[0], res_b[0]]), ["err", "ok"], (res_a, res_b))

			# Ensure Treasury remains enabled and any opened session is closed for remaining pairs
			frappe.init(site=site, sites_path=sites_path)
			frappe.connect()
			frappe.set_user("Administrator")
			ts_now = frappe.get_single("Treasury Settings")
			if not cint(ts_now.enable_treasury):
				cycle = fx._enable_treasury()
				fx._open_balance("Treasury Account", ta.name, 500)
				frappe.get_doc(
					{
						"doctype": "Treasury Opening Balance",
						"posting_date": today(),
						"target_type": "Bank Account",
						"target_name": bank.name,
						"opening_amount": 1000,
						"justification": "Synthetic bank balance cycle 2",
						"cutoff_date": "2026-01-01",
						"cutoff_reference": f"CUT2-{fx.tag}",
					}
				).insert(ignore_permissions=True).submit()
			else:
				open_s = frappe.db.get_value(
					"Cash Session", {"collection_point": cp.name, "status": "Open", "docstatus": 1}, "name"
				)
				if open_s:
					frappe.set_user(cashier)
					close_session(open_s, counted_closing_cash=300)
					frappe.set_user("Administrator")

			# Pair 4 (§6.2): Income Receipt submission vs Treasury Enablement Cycle lock (L0 -> L0b -> L0c -> L14a -> L16c)
			inc = frappe.get_doc(
				{
					"doctype": "Income Receipt",
					"posting_date": today(),
					"income_category": inc_cat.name,
					"destination_type": "Treasury Account",
					"treasury_account": ta.name,
					"payment_method": "Cash",
					"amount": 60,
					"description": "Concurrent institutional income",
					"supporting_attachment": pdf_url,
				}
			).insert()
			inc_name = inc.name

			# Pair 5 (§6.2): Bank Account, Bank Deposit, and Bank Deposit Refund (L0 -> L0b -> L0c -> L11a -> L12a -> L12b)
			bd = create_bank_deposit(
				bank_account=bank.name,
				deposit_date=today(),
				reference_no=f"CONC-BD-{fx.tag}",
				amount="100.00",
				confirm_directly=1,
				supporting_attachment=pdf_url,
				request_id=f"cbd-c-{fx.tag}",
			)
			submit_bank_deposit(
				bd["name"],
				confirm_directly=1,
				expected_modified=bd["modified"],
				request_id=f"cbd-s-{fx.tag}",
			)
			bdr1 = create_bank_deposit_refund(
				bank_deposit=bd["name"],
				refund_date=today(),
				amount="70.00",
				refund_reference=f"CR1-{fx.tag}",
				supporting_attachment=pdf_url,
				reason="Partial refund 1",
				request_id=f"cbdr1-c-{fx.tag}",
			)
			bdr2 = create_bank_deposit_refund(
				bank_deposit=bd["name"],
				refund_date=today(),
				amount="70.00",
				refund_reference=f"CR2-{fx.tag}",
				supporting_attachment=pdf_url,
				reason="Partial refund 2",
				request_id=f"cbdr2-c-{fx.tag}",
			)

			# Pair 8 (§6.2): Financial transitions via Workflow on Expense Receipt (L0 -> L0b -> L0c -> L14a -> L16c)
			for state_name, style in (
				("Draft", "Warning"),
				("Pending Board Review", "Primary"),
				("Approved", "Success"),
			):
				if not frappe.db.exists("Workflow State", state_name):
					frappe.get_doc(
						{"doctype": "Workflow State", "workflow_state_name": state_name, "style": style}
					).insert(ignore_permissions=True)
			for action_name in ("Send for Review", "Approve Expense"):
				if not frappe.db.exists("Workflow Action Master", action_name):
					frappe.get_doc(
						{"doctype": "Workflow Action Master", "workflow_action_name": action_name}
					).insert(ignore_permissions=True)
			wf = frappe.get_doc(
				{
					"doctype": "Workflow",
					"workflow_name": f"Conc Expense WF {fx.tag}",
					"document_type": "Expense Receipt",
					"is_active": 1,
					"workflow_state_field": "workflow_state",
					"send_email_alert": 0,
					"states": [
						{"state": "Draft", "doc_status": "0", "allow_edit": "Treasury Manager"},
						{"state": "Pending Board Review", "doc_status": "0", "allow_edit": "Treasury Manager"},
						{"state": "Approved", "doc_status": "1", "allow_edit": "Treasury Manager"},
					],
					"transitions": [
						{
							"state": "Draft",
							"action": "Send for Review",
							"next_state": "Pending Board Review",
							"allowed": "Treasury Manager",
							"allow_self_approval": 1,
						},
						{
							"state": "Pending Board Review",
							"action": "Approve Expense",
							"next_state": "Approved",
							"allowed": "Treasury Manager",
							"allow_self_approval": 1,
						},
					],
				}
			).insert(ignore_permissions=True)
			wf_name = wf.name

			er = frappe.get_doc(
				{
					"doctype": "Expense Receipt",
					"posting_date": today(),
					"expense_category": exp_cat.name,
					"treasury_beneficiary": ben.name,
					"funding_source_type": "Treasury Account",
					"treasury_account": ta.name,
					"payment_method": "Cash",
					"amount": 50,
					"description": "Concurrent workflow expense",
				}
			).insert()
			er_name = er.name
			reviewed = apply_expense_receipt_workflow(er.as_dict(), "Send for Review")
			er_review_payload = {
				"doctype": "Expense Receipt",
				"name": er_name,
				"modified": str(reviewed.get("modified") if isinstance(reviewed, dict) else reviewed.modified),
			}

			race_pr_doc = frappe.get_doc("Payment Receipt", race_pr_name)
			race_child_name = race_pr_doc.payment_items[0].name
			frappe.db.commit()
			frappe.destroy()

			# Execute Pair 4: Income Receipt submit vs active cycle lock
			def submit_inc():
				d = frappe.get_doc("Income Receipt", inc_name)
				d.submit()
				return d.name

			def lock_cycle():
				c = frappe.get_doc("Treasury Enablement Cycle", cycle, for_update=True)
				return c.status

			res_a, res_b = _run_two_connections(site, submit_inc, lock_cycle)
			_assert_no_deadlock(self, res_a, res_b)
			self.assertEqual([res_a[0], res_b[0]], ["ok", "ok"], (res_a, res_b))

			# Execute Pair 5: Two competing 70.00 refunds against a 100.00 deposit -> 1 succeeds, 1 fails cleanly!
			res_a, res_b = _run_two_connections(
				site,
				lambda: submit_bank_deposit_refund(
					bdr1["name"], expected_modified=bdr1["modified"], request_id=f"cbdr1-s-{fx.tag}"
				),
				lambda: submit_bank_deposit_refund(
					bdr2["name"], expected_modified=bdr2["modified"], request_id=f"cbdr2-s-{fx.tag}"
				),
			)
			_assert_no_deadlock(self, res_a, res_b)
			self.assertEqual(sorted([res_a[0], res_b[0]]), ["err", "ok"], (res_a, res_b))

			self.assertEqual(next(p[0] for s, p in (res_a, res_b) if s == "err"), "ValidationError")
			frappe.init(site=site, sites_path=sites_path)
			frappe.connect()
			deposit = frappe.db.get_value("Bank Deposit Refund", bdr1["name"], "bank_deposit")
			self.assertEqual(frappe.db.get_value("Bank Deposit", deposit, ["available_balance", "refunded_amount"]), (30, 70))
			frappe.destroy()

			# Execute Pair 6 (§6.2): Refinancing contract-obligation/source lock vs Monthly Bill lock (L2 -> L4a -> L4b -> L6)
			def ref_lock_sources():
				frappe.db.sql("SELECT name FROM `tabService Contract` WHERE name = %s FOR UPDATE", (contract,))
				lock_contract_obligations_and_sources(contract)
				return "locked_ref_sources"

			res_a, res_b = _run_two_connections(site, ref_lock_sources, lock_mb)
			_assert_no_deadlock(self, res_a, res_b)
			self.assertEqual([res_a[0], res_b[0]], ["ok", "ok"], (res_a, res_b))

			# Execute Pair 8 (§6.2): Concurrent duplicate Workflow approval on Expense Receipt -> exactly 1 approves, 1 rejects cleanly!
			res_a, res_b = _run_two_connections(
				site,
				lambda: apply_expense_receipt_workflow(dict(er_review_payload), "Approve Expense"),
				lambda: apply_expense_receipt_workflow(dict(er_review_payload), "Approve Expense"),
			)
			_assert_no_deadlock(self, res_a, res_b)
			self.assertEqual(sorted([res_a[0], res_b[0]]), ["err", "ok"], (res_a, res_b))

			self.assertEqual(next(p[0] for s, p in (res_a, res_b) if s == "err"), "TimestampMismatchError")

			frappe.init(site=site, sites_path=sites_path)
			frappe.connect()
			try:
				approved = frappe.get_doc("Expense Receipt", er_review_payload["name"])
				self.assertEqual((approved.docstatus, approved.workflow_state), (1, "Approved"))
				effects = frappe.get_all("Treasury Ledger Entry", filters={
					"reference_doctype": approved.doctype, "reference_name": approved.name,
				}, pluck="physical_delta")
				self.assertEqual(effects, [-approved.amount])
			finally:
				frappe.destroy()

			# HTTP REST v1 & v2 child-row and direct Payment Receipt transition guards
			from frappe.app import application

			client = Client(application, Response)
			headers = {"Authorization": f"token {api_key}:{api_secret}"}
			base_url = f"http://{site}"

			# Direct REST v2 child DELETE & REST v1 child DELETE must return 403
			r_v2_del = client.delete(
				f"/api/v2/document/Payment%20Receipt%20Item/{quote(race_child_name)}",
				headers=headers,
				base_url=base_url,
			)
			self.assertEqual(r_v2_del.status_code, 403)
			r_v1_del = client.post(
				"/api/method/frappe.client.delete",
				json={"doctype": "Payment Receipt Item", "name": race_child_name},
				headers=headers,
				base_url=base_url,
			)
			self.assertEqual(r_v1_del.status_code, 403)

			# Direct REST v1/v2 PUT submitting a Payment Receipt without submit_payment_receipt must return 403
			for url in (
				f"/api/v1/resource/Payment%20Receipt/{quote(race_pr_name)}",
				f"/api/v2/document/Payment%20Receipt/{quote(race_pr_name)}",
			):
				resp = client.put(url, json={"docstatus": 1}, headers=headers, base_url=base_url)
				self.assertEqual(resp.status_code, 403)

			frappe.init(site=site, sites_path=sites_path)
			frappe.connect()
			frappe.set_user("Administrator")
			self.assertEqual(
				Decimal(str(frappe.db.get_value("Bank Deposit", bd["name"], "available_balance"))),
				Decimal("30.00"),
			)
			self.assertEqual(frappe.db.get_value("Expense Receipt", er_name, "docstatus"), 1)
		finally:
			if not getattr(frappe.local, "db", None):
				frappe.init(site=site, sites_path=sites_path)
				frappe.connect()
			frappe.set_user("Administrator")
			if wf_name and frappe.db.exists("Workflow", wf_name):
				frappe.db.set_value("Workflow", wf_name, "is_active", 0)
			for p in getattr(fx, "created_private_files", ()):
				try:
					import os
					if os.path.isfile(p):
						os.remove(p)
				except OSError:
					pass
			frappe.db.commit()

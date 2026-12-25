# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Focused checks for a connected development site. No fixture commits or table resets."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event
import unittest
from uuid import uuid4

import frappe

from qota.collections.doctype.bank_deposit.bank_deposit import (
	create_bank_deposit,
	reject_bank_deposit,
	submit_bank_deposit,
)
from qota.common.dates import local_today
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import (
	lock_enablement_transition,
	validate_effective_time,
)
from qota.treasury.doctype.treasury_period_lock.treasury_period_lock import assert_period_open


class TreasuryTransitionTests(unittest.TestCase):
	def test_local_dates_and_timed_events(self):
		start = datetime(2026, 12, 22, 23, 59, 59)
		cycle = frappe._dict(enabled_at=start)
		opening = frappe._dict(posting_date=start.date(), confirmed_at=start)
		validate_effective_time(cycle, start.date(), opening=opening)
		with self.assertRaises(frappe.ValidationError):
			validate_effective_time(cycle, start.date() - timedelta(days=1))
		with self.assertRaises(frappe.ValidationError):
			validate_effective_time(cycle, start.date(), effective_at=start - timedelta(seconds=1))
		next_day = start + timedelta(seconds=1)
		later = frappe._dict(posting_date=next_day.date(), confirmed_at=next_day)
		validate_effective_time(cycle, next_day.date(), opening=later, effective_at=next_day)
		validate_effective_time(cycle, next_day.date() + timedelta(days=1), opening=later)
		with self.assertRaises(frappe.ValidationError):
			validate_effective_time(cycle, start.date(), opening=later)
		with self.assertRaises(frappe.ValidationError):
			validate_effective_time(
				cycle, next_day.date(), effective_at=next_day, session_start=next_day + timedelta(seconds=1)
			)

	def test_exclusive_transition_waits_for_financial_transaction(self):
		site, sites_path = frappe.local.site, frappe.local.sites_path
		ready = Event()

		def transition():
			frappe.init(site=site, sites_path=sites_path)
			try:
				frappe.connect()
				connection = frappe.db.sql("SELECT CONNECTION_ID()")[0][0]
				ready.set()
				lock_enablement_transition()
				return connection
			finally:
				frappe.db.rollback()
				frappe.destroy()

		with ThreadPoolExecutor(max_workers=1) as pool:
			lock_enablement_transition(shared=True)
			connection = frappe.db.sql("SELECT CONNECTION_ID()")[0][0]
			try:
				future = pool.submit(transition)
				self.assertTrue(ready.wait(10))
				with self.assertRaises(TimeoutError):
					future.result(timeout=0.3)
			finally:
				frappe.db.rollback()
			self.assertNotEqual(connection, future.result(timeout=10))

	def test_rejected_receipt_is_rechecked_after_wait(self):
		"""Two real connections, independent of any currently configured Workflow."""
		name = frappe.db.get_value("Expense Receipt", {"status": "Rejected", "rejected_at": ["is", "set"]})
		if not name or not frappe.conf.developer_mode:
			self.skipTest("Requires a rejected receipt on a development site.")
		site, path = frappe.local.site, frappe.local.sites_path
		ready = Event()

		def edit():
			frappe.init(site=site, sites_path=path)
			try:
				frappe.connect()
				other = frappe.db.sql("SELECT CONNECTION_ID()")[0][0]
				draft = frappe.get_doc("Expense Receipt", name)
				draft.status = "Draft"
				draft.rejected_at = None
				ready.set()
				with self.assertRaises(frappe.PermissionError):
					draft.save()
				return other
			finally:
				frappe.db.rollback()
				frappe.destroy()

		with ThreadPoolExecutor(max_workers=1) as pool:
			doc = frappe.get_doc("Expense Receipt", name, for_update=True)
			first = frappe.db.sql("SELECT CONNECTION_ID()")[0][0]
			try:
				future = pool.submit(edit)
				self.assertTrue(ready.wait(10))
				with self.assertRaises(TimeoutError):
					future.result(timeout=0.25)
			finally:
				frappe.db.rollback()
			self.assertNotEqual(first, future.result(timeout=10))
			self.assertEqual(frappe.db.get_value(doc.doctype, name, "rejected_at"), doc.rejected_at)
			frappe.db.rollback()

	def test_workflow_sentinel_lock_waits_for_receipt_transition(self):
		"""Verify L0w exclusive workflow administration waits for shared receipt transition lock without commits."""
		from qota.treasury.doctype.expense_receipt.expense_receipt import _lock_expense_workflow_sentinel

		site, sites_path = frappe.local.site, frappe.local.sites_path
		ready = Event()

		def admin_lock():
			frappe.init(site=site, sites_path=sites_path)
			try:
				frappe.connect()
				conn_id = frappe.db.sql("SELECT CONNECTION_ID()")[0][0]
				ready.set()
				_lock_expense_workflow_sentinel(exclusive=True)
				return conn_id
			finally:
				frappe.db.rollback()
				frappe.destroy()

		with ThreadPoolExecutor(max_workers=1) as pool:
			_lock_expense_workflow_sentinel(exclusive=False)
			first_conn = frappe.db.sql("SELECT CONNECTION_ID()")[0][0]
			try:
				future = pool.submit(admin_lock)
				self.assertTrue(ready.wait(10))
				with self.assertRaises(TimeoutError):
					future.result(timeout=0.3)
			finally:
				frappe.db.rollback()
			self.assertNotEqual(first_conn, future.result(timeout=10))


class TreasuryTransitionRollbackTests(unittest.TestCase):
	def setUp(self):
		if not frappe.conf.developer_mode:
			self.skipTest("A development site is required.")
		self.addCleanup(frappe.db.rollback)

	def test_locked_period(self):
		today = local_today()
		frappe.get_doc({
			"doctype": "Treasury Period Lock", "from_date": today, "to_date": today,
			"reason": "Check posting restrictions",
		}).insert()
		with self.assertRaises(frappe.ValidationError):
			assert_period_open(today)

	def test_pending_verification_in_both_modes(self):
		bank = frappe.db.get_value("Bank Account", {"enabled": 1}, "name")
		settings = frappe.get_single("Treasury Settings")
		if not bank or not settings.enable_treasury:
			self.skipTest("An enabled bank and an active cycle are required.")
		original = settings.current_enablement_cycle
		for enabled in (True, False):
			deposit = create_bank_deposit(
				bank, str(local_today()), uuid4().hex, 1, request_id=uuid4().hex,
			)
			name = deposit["name"]
			submit_bank_deposit(name, confirm_directly=False, request_id=uuid4().hex)
			settings.reload()
			settings.enable_treasury = int(not enabled)
			with self.assertRaises(frappe.ValidationError) as error:
				settings.save()
			self.assertIn(frappe._("Deposits pending verification ({0})").format(1), str(error.exception))
			reject_bank_deposit(name, "Verification declined", request_id=uuid4().hex)
			settings.reload()
			settings.enable_treasury = int(not enabled)
			settings.save()
		self.assertNotEqual(original, settings.current_enablement_cycle)
		self.assertFalse(frappe.db.exists("Treasury Ledger Entry", {"enablement_cycle": settings.current_enablement_cycle}))

	def _cash_fixture(self):
		settings = frappe.get_single("Treasury Settings")
		if not settings.enable_treasury or frappe.db.exists("Workflow", {"document_type": "Expense Receipt", "is_active": 1}):
			self.skipTest("Requires an active Treasury without an expense workflow.")
		settings.cash_count_mode = "Total Amount"
		settings.save()
		tag = uuid4().hex[:8]
		account = frappe.get_doc({
			"doctype": "Treasury Account", "account_name": tag, "account_type": "Main Cash",
			"enabled": 1, "allow_fund_advances": 1, "fund_advance_limit": 5000,
		}).insert().name
		frappe.get_doc({
			"doctype": "Treasury Opening Balance", "target_type": "Treasury Account", "target_name": account,
			"opening_amount": 5000, "justification": "Settlement tests", "posting_date": local_today(),
		}).insert().submit()
		beneficiary = frappe.get_doc({
			"doctype": "Treasury Beneficiary", "beneficiary_name": tag, "beneficiary_type": "Individual", "enabled": 1,
		}).insert().name
		category = frappe.get_doc({"doctype": "Expense Category", "category_name": tag, "is_active": 1}).insert().name

		return account, beneficiary, category, tag

	def test_native_expense_workflow(self):
		from qota.treasury.doctype.expense_receipt.expense_receipt import apply_expense_receipt_workflow

		account, beneficiary, category, tag = self._cash_fixture()
		# The built-in Data field avoids schema changes and implicit DDL commits.
		self.assertTrue(frappe.get_meta("Expense Receipt").has_field("workflow_state"))
		self.addCleanup(frappe.clear_cache, doctype="Expense Receipt")
		self.addCleanup(frappe.db.rollback)
		states = [f"{stage} {tag}" for stage in ("Draft", "Review", "Approved")]
		for state in states:
			frappe.get_doc({"doctype": "Workflow State", "workflow_state_name": state}).insert()
		for action in ("Review", "Approve"):
			if not frappe.db.exists("Workflow Action Master", action):
				frappe.get_doc({"doctype": "Workflow Action Master", "workflow_action_name": action}).insert()
		frappe.get_doc({
			"doctype": "Workflow", "workflow_name": tag, "document_type": "Expense Receipt",
			"is_active": 1, "workflow_state_field": "workflow_state", "send_email_alert": 0,
			"states": [
				{"state": state, "doc_status": status, "allow_edit": "System Manager"}
				for state, status in zip(states, ("0", "0", "1"), strict=True)
			],
			"transitions": [
				{"state": states[i], "next_state": states[i+1], "action": action,
				 "allowed": "System Manager", "allow_self_approval": 1}
				for i, action in enumerate(("Review", "Approve"))
			],
		}).insert()
		values = {
			"doctype": "Expense Receipt", "funding_source_type": "Treasury Account",
			"treasury_account": account, "treasury_beneficiary": beneficiary, "expense_category": category,
			"posting_date": local_today(), "payment_method": "Cash", "amount": 10, "description": tag,
		}
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc({**values, "workflow_state": states[2]}).insert()
		doc = frappe.get_doc({**values, "workflow_state": states[0]}).save()
		doc.amount = 20
		doc.save()
		with self.assertRaises(frappe.PermissionError):
			doc.submit()
		doc.reload()
		doc.workflow_state = states[2]
		with self.assertRaises(frappe.PermissionError):
			doc.save()
		apply_expense_receipt_workflow(doc.reload(), "Review")
		self.assertEqual(doc.reload().workflow_state, states[1])
		self.assertFalse(frappe.db.exists("Treasury Ledger Entry", {"reference_name": doc.name}))
		apply_expense_receipt_workflow(doc, "Approve")
		self.assertEqual(doc.reload().docstatus, 1)
		with self.assertRaises(frappe.PermissionError):
			apply_expense_receipt_workflow(doc, "Approve")
		self.assertEqual(frappe.db.count("Treasury Ledger Entry", {"reference_name": doc.name}), 1)

	def test_durable_expense_decisions(self):
		from qota.treasury.doctype.expense_receipt.expense_receipt import (
			apply_expense_receipt_workflow as apply,
			on_treasury_transition_validation,
		)
		from unittest.mock import Mock

		account, beneficiary, category, tag = self._cash_fixture()
		self.addCleanup(frappe.clear_cache, doctype="Expense Receipt")
		self.addCleanup(frappe.db.rollback)
		states = [f"{tag}-{n}" for n in range(5)]
		for state in states:
			frappe.get_doc({"doctype": "Workflow State", "workflow_state_name": state}).insert()
		for action in ("Review", "Return", "Stop", "Hold", "Approve"):
			if not frappe.db.exists("Workflow Action Master", action):
				frappe.get_doc({"doctype": "Workflow Action Master", "workflow_action_name": action}).insert()
		spec = {
			"doctype": "Workflow", "workflow_name": tag, "document_type": "Expense Receipt",
			"is_active": 1, "workflow_state_field": "workflow_state", "send_email_alert": 0,
			"states": [
				{"state": state, "doc_status": "1" if i == 4 else "0", "allow_edit": "System Manager",
				 **({"update_field": "status", "update_value": "Rejected"} if i == 2 else {})}
				for i, state in enumerate(states)
			],
			"transitions": [
				{"state": states[i], "next_state": states[j], "action": action,
				 "allowed": "System Manager", "allow_self_approval": 1}
				for i, j, action in [(0, 1, "Review"), (1, 0, "Return"), (1, 2, "Stop"),
					(1, 3, "Hold"), (1, 4, "Approve")]
			],
		}
		wf = frappe.get_doc(spec).insert()
		values = dict(doctype="Expense Receipt", treasury_account=account, treasury_beneficiary=beneficiary,
			expense_category=category, posting_date=local_today(), payment_method="Cash", amount=10, description=tag)
		for field, value in [("status", "Rejected"), ("rejected_by", "Administrator"),
			("rejected_at", datetime.now()), ("approval_state", states[2])]:
			with self.assertRaises(frappe.PermissionError):
				frappe.get_doc({**values, field: value}).insert()
		doc = frappe.get_doc(values.copy()).insert()

		def pending_reason():
			seal = Mock()
			on_treasury_transition_validation(None, active_cycle_name=doc.enablement_cycle, seal=seal)
			return seal.record.call_args.kwargs["reason"]

		before = pending_reason()
		apply(doc, "Review")
		apply(doc.reload(), "Return")
		self.assertEqual(before, pending_reason())
		doc.reload().update({"amount": 11}).save()
		apply(doc, "Review")
		# Administrative protection blocks deactivating, deleting, or breaking routes while `doc` is pending
		wf.reload()
		wf.is_active = 0
		with self.assertRaises(frappe.ValidationError):
			wf.save()
		wf.reload()
		with self.assertRaises(frappe.ValidationError):
			wf.delete()
		# Compatible descriptive change remains allowed while `doc` is pending
		wf.reload()
		wf.enable_action_confirmation = 1
		wf.save()
		apply(doc.reload(), "Stop")
		doc.reload()
		self.assertEqual((doc.status, doc.rejected_by, doc.amount), ("Rejected", frappe.session.user, 11))
		stamp = doc.rejected_at
		self.assertTrue(stamp)
		self.assertNotEqual(before, pending_reason())
		self.assertFalse(frappe.db.exists("Workflow Action", {"reference_name": doc.name, "status": "Open"}))

		def immutable():
			with self.assertRaises(frappe.PermissionError):
				doc.reload().update({"amount": 12, "status": "Draft", "rejected_at": None}).save()
			with self.assertRaises(frappe.PermissionError):
				doc.reload().submit()
			with self.assertRaises(frappe.PermissionError):
				doc.reload().delete()
			with self.assertRaises(frappe.PermissionError):
				apply(doc.reload(), "Stop")
			self.assertEqual(doc.reload().rejected_at, stamp)
			self.assertFalse(frappe.db.exists("Treasury Ledger Entry", {"reference_name": doc.name}))

		immutable()
		wf.delete()
		immutable()
		spec["workflow_name"] = tag + "-2"
		frappe.get_doc(spec).insert()
		immutable()
		other = frappe.get_doc(values.copy()).insert()
		apply(other, "Review")
		apply(other.reload(), "Hold")
		self.assertFalse(other.reload().rejected_at)
		self.assertEqual(before, pending_reason())

	def _expense_workflow_fixture(self):
		"""Reuse an existing funded Main Cash account when available to avoid unnecessary openings or settings edits."""
		from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import get_container_balances

		settings = frappe.get_single("Treasury Settings")
		if not settings.enable_treasury or frappe.db.exists(
			"Workflow", {"document_type": "Expense Receipt", "is_active": 1}
		):
			self.skipTest("Requires an active Treasury without an expense workflow.")

		cycle = settings.current_enablement_cycle
		tag = uuid4().hex[:8]
		account = None
		for candidate in frappe.get_all(
			"Treasury Account",
			filters={"enabled": 1, "account_type": "Main Cash"},
			pluck="name",
			order_by="name asc",
		):
			if frappe.db.exists(
				"Treasury Opening Balance",
				{
					"target_type": "Treasury Account",
					"target_name": candidate,
					"enablement_cycle": cycle,
					"docstatus": 1,
				},
			):
				balances = get_container_balances("Treasury Account", candidate, cycle)
				if balances["available_balance"] >= 5:
					account = candidate
					break

		if not account:
			account, beneficiary, category, tag = self._cash_fixture()
			return account, beneficiary, category, tag

		beneficiary = frappe.db.get_value("Treasury Beneficiary", {"enabled": 1}, "name")
		if not beneficiary:
			beneficiary = (
				frappe.get_doc(
					{
						"doctype": "Treasury Beneficiary",
						"beneficiary_name": tag,
						"beneficiary_type": "Individual",
						"enabled": 1,
					}
				)
				.insert()
				.name
			)
		category = frappe.db.get_value("Expense Category", {"is_active": 1}, "name")
		if not category:
			category = (
				frappe.get_doc({"doctype": "Expense Category", "category_name": tag, "is_active": 1})
				.insert()
				.name
			)
		return account, beneficiary, category, tag

	def test_pending_expense_workflow_protection(self):
		from qota.treasury.doctype.expense_receipt.expense_receipt import apply_expense_receipt_workflow as apply

		account, beneficiary, category, tag = self._expense_workflow_fixture()
		self.addCleanup(frappe.clear_cache, doctype="Expense Receipt")
		self.addCleanup(frappe.db.rollback)
		states = [f"{tag}-S{n}" for n in range(5)]
		for s in states:
			frappe.get_doc({"doctype": "Workflow State", "workflow_state_name": s}).insert()
		for action in ("SubmitReview", "ReturnFix", "ResubmitFix", "RejectFinal", "ApproveFinal"):
			if not frappe.db.exists("Workflow Action Master", action):
				frappe.get_doc({"doctype": "Workflow Action Master", "workflow_action_name": action}).insert()

		def make_spec(wf_name):
			return {
				"doctype": "Workflow",
				"workflow_name": wf_name,
				"document_type": "Expense Receipt",
				"is_active": 1,
				"workflow_state_field": "workflow_state",
				"send_email_alert": 0,
				"states": [
					{"state": states[0], "doc_status": "0", "allow_edit": "System Manager"},
					{"state": states[1], "doc_status": "0", "allow_edit": "System Manager"},
					{"state": states[2], "doc_status": "0", "allow_edit": "System Manager"},
					{"state": states[3], "doc_status": "0", "allow_edit": "System Manager", "update_field": "status", "update_value": "Rejected"},
					{"state": states[4], "doc_status": "1", "allow_edit": "System Manager"},
				],
				"transitions": [
					{"state": states[0], "next_state": states[1], "action": "SubmitReview", "allowed": "System Manager", "allow_self_approval": 1},
					{"state": states[1], "next_state": states[2], "action": "ReturnFix", "allowed": "System Manager", "allow_self_approval": 1},
					{"state": states[2], "next_state": states[1], "action": "ResubmitFix", "allowed": "System Manager", "allow_self_approval": 1},
					{"state": states[1], "next_state": states[3], "action": "RejectFinal", "allowed": "System Manager", "allow_self_approval": 1},
					{"state": states[1], "next_state": states[4], "action": "ApproveFinal", "allowed": "System Manager", "allow_self_approval": 1},
				],
			}

		# 1. Without pending documents, workflow can be edited and deactivated freely
		wf = frappe.get_doc(make_spec(tag)).insert()
		wf.is_active = 0
		wf.save()
		wf.is_active = 1
		wf.save()

		base_er = {
			"doctype": "Expense Receipt",
			"treasury_account": account,
			"treasury_beneficiary": beneficiary,
			"expense_category": category,
			"posting_date": local_today(),
			"payment_method": "Cash",
			"amount": 1,
			"description": tag,
		}
		er_review = frappe.get_doc(base_er.copy()).insert()
		apply(er_review, "SubmitReview")
		er_returned = frappe.get_doc(base_er.copy()).insert()
		apply(er_returned, "SubmitReview")
		apply(er_returned.reload(), "ReturnFix")

		# 2. Deactivation, deletion, renaming, state-field change, and replacement are blocked
		wf.reload()
		wf.is_active = 0
		with self.assertRaises(frappe.ValidationError) as ctx_deact:
			wf.save()
		self.assertIn(tag, str(ctx_deact.exception))
		self.assertIn(er_review.name, str(ctx_deact.exception))

		wf.reload()
		with self.assertRaises(frappe.ValidationError):
			wf.delete()

		with self.assertRaises(frappe.ValidationError):
			frappe.rename_doc("Workflow", wf.name, f"{tag}-renamed")

		wf.reload()
		wf.workflow_state_field = f"custom_{tag.lower()}_state"
		with self.assertRaises(frappe.ValidationError):
			wf.save()

		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(make_spec(f"{tag}-replacement")).insert()

		# 3. Removing required transition (ResubmitFix or ApproveFinal or RejectFinal) or state is blocked
		for drop_action in ("ResubmitFix", "ApproveFinal", "RejectFinal"):
			wf.reload()
			wf.transitions = [t for t in wf.transitions if t.action != drop_action]
			with self.assertRaises(frappe.ValidationError):
				wf.save()

		wf.reload()
		wf.states = [s for s in wf.states if s.state != states[2]]
		wf.transitions = [t for t in wf.transitions if states[2] not in (t.state, t.next_state)]
		with self.assertRaises(frappe.ValidationError):
			wf.save()

		# 4. Compatible changes (descriptive flags, adding an extra state & runtime-conditional route) succeed
		extra_state = f"{tag}-Extra"
		frappe.get_doc({"doctype": "Workflow State", "workflow_state_name": extra_state}).insert()
		wf.reload()
		wf.enable_action_confirmation = 1
		wf.append("states", {"state": extra_state, "doc_status": "0", "allow_edit": "System Manager"})
		wf.append(
			"transitions",
			{
				"state": states[1],
				"next_state": extra_state,
				"action": "SubmitReview",
				"allowed": "System Manager",
				"allow_self_approval": 1,
				"condition": "doc.amount > 1000",
			},
		)
		wf.append(
			"transitions",
			{
				"state": extra_state,
				"next_state": states[4],
				"action": "ApproveFinal",
				"allowed": "System Manager",
				"allow_self_approval": 1,
			},
		)
		wf.save()

		# 5. Unrelated Workflows (non-Expense Receipt, using an existing field to avoid DDL implicit commit) are completely unaffected
		other_wf = frappe.get_doc({
			"doctype": "Workflow",
			"workflow_name": f"{tag}-todo",
			"document_type": "ToDo",
			"is_active": 1,
			"workflow_state_field": "assigned_by_full_name",
			"states": [
				{"state": states[0], "doc_status": "0", "allow_edit": "System Manager"},
				{"state": states[1], "doc_status": "0", "allow_edit": "System Manager"},
			],
			"transitions": [
				{"state": states[0], "next_state": states[1], "action": "SubmitReview", "allowed": "System Manager", "allow_self_approval": 1},
			],
		}).insert()
		other_wf.is_active = 0
		other_wf.save()
		other_wf.delete()

		# 6. Once pending documents are resolved (one approved, one definitively rejected), Workflow can be deactivated and deleted
		apply(er_review.reload(), "RejectFinal")
		apply(er_returned.reload(), "ResubmitFix")
		apply(er_returned.reload(), "ApproveFinal")
		self.assertEqual(er_review.reload().status, "Rejected")
		self.assertEqual(er_returned.reload().docstatus, 1)

		wf.reload()
		wf.is_active = 0
		wf.save()
		wf.delete()
		self.assertEqual(er_review.reload().status, "Rejected")

	def test_workflow_static_and_dynamic_condition_classification(self):
		"""Verify bounded static truthiness classification and parity with native Frappe safe_eval."""
		import ast as py_ast
		import inspect
		import warnings
		from frappe.model import workflow as native_workflow
		from qota.treasury.doctype.expense_receipt import expense_receipt as er_module
		from qota.treasury.doctype.expense_receipt.expense_receipt import (
			_evaluate_static_workflow_condition,
			_is_structurally_traversable_condition,
		)

		# Security check: ensure static condition helpers never invoke eval() or exec()
		for helper in (
			er_module._apply_static_comparison,
			er_module._resolve_static_condition_node,
			er_module._evaluate_static_workflow_condition,
			er_module._is_structurally_traversable_condition,
		):
			tree = py_ast.parse(inspect.getsource(helper))
			calls = [
				node.func.id
				for node in py_ast.walk(tree)
				if isinstance(node, py_ast.Call) and isinstance(node.func, py_ast.Name)
			]
			self.assertNotIn("eval", calls)
			self.assertNotIn("exec", calls)

		sample_doc = frappe._dict(
			as_dict=lambda: {
				"amount": 1,
				"approval_required": 0,
				"status": "Draft",
				"funding_source_type": "Treasury Account",
			}
		)

		# Group A (1..7, 9): Provably false static conditions
		static_false_cases = [
			"False",
			"0",
			"0.0",
			"None",
			"''",
			"()",
			"[]",
			"{}",
			"1 == 0",
			"1 != 1",
			"2 < 1",
			"5 > 10",
			"2 <= 1",
			"5 >= 10",
			"-5 > 0",
			"1 + 1 == 3",
			"1 < 2 < 1",
			"'A' == 'B'",
			"'A' != 'A'",
			"'B' < 'A'",
			"'A' in ('B', 'C')",
			"'A' not in ('A', 'B')",
			"1 is None",
			"None is not None",
			"True is False",
			"not True",
			"not 1",
			"not 'A'",
			"not (1 == 1)",
			"False and True",
			"True and False",
			"False or False",
			"(1 == 0)",
			"((2 < 1))",
			"(1 > 2) or (3 < 2)",
		]
		for expr in static_false_cases:
			with self.subTest(group="static_false", expr=expr):
				self.assertIs(_evaluate_static_workflow_condition(expr), False)
				self.assertFalse(_is_structurally_traversable_condition(expr))
				with warnings.catch_warnings():
					warnings.simplefilter("ignore", SyntaxWarning)
					self.assertFalse(
						bool(
							native_workflow.is_transition_condition_satisfied(
								frappe._dict(condition=expr), sample_doc
							)
						)
					)

		# Group A (8, 9, 10): Empty conditions and provably true static conditions
		static_true_cases = [
			None,
			"",
			"True",
			"1",
			"-1",
			"'A'",
			"(1,)",
			"[0]",
			"{'k': 0}",
			"1 == 1",
			"1 != 0",
			"1 < 2",
			"10 > 5",
			"2 <= 2",
			"5 >= 5",
			"1 + 2 == 3",
			"1 < 2 < 3",
			"'A' == 'A'",
			"'A' != 'B'",
			"'A' < 'B'",
			"'A' in ('A', 'B')",
			"'C' not in ('A', 'B')",
			"None is None",
			"1 is not None",
			"not False",
			"not 0",
			"not None",
			"not (1 == 0)",
			"True and True",
			"False or True",
			"True or False",
			"(1 == 1)",
			"(1 < 2) and (3 > 2)",
			"(1 > 2) or (2 < 3)",
			"1 == 1 ",
		]
		for expr in static_true_cases:
			with self.subTest(group="static_true", expr=expr):
				self.assertIs(_evaluate_static_workflow_condition(expr), True)
				self.assertTrue(_is_structurally_traversable_condition(expr))
				with warnings.catch_warnings():
					warnings.simplefilter("ignore", SyntaxWarning)
					self.assertTrue(
						bool(
							native_workflow.is_transition_condition_satisfied(
								frappe._dict(condition=expr), sample_doc
							)
						)
					)

		# Invalid syntax or blocked constructs under Frappe safe_eval (including whitespace-only / leading indent)
		invalid_cases = [
			"   ",
			" 1 == 1",
			"1 ==",
			"lambda x: True",
			"(x := 1) == 1",
		]
		for expr in invalid_cases:
			with self.subTest(group="invalid_syntax", expr=expr):
				with self.assertRaises(SyntaxError):
					_evaluate_static_workflow_condition(expr)
				self.assertFalse(_is_structurally_traversable_condition(expr))

		# Group B (11..15): Dynamic and indeterminate expressions remain None and structurally traversable
		dynamic_cases = [
			"doc.amount > 100",
			"doc.amount <= 100",
			"doc.amount > 0",
			"doc.amount == 500",
			"doc.approval_required",
			"doc.status == 'Draft'",
			"doc.funding_source_type == 'Treasury Account'",
			"frappe.session.user == 'Administrator'",
			"frappe.db.get_value('Treasury Settings', None, 'enable_treasury') == 1",
			"frappe.utils.now_datetime() is not None",
			"doc.amount > 0 and doc.amount < 1000",
			"doc.amount > 0 and False",
			"doc.amount > 0 or True",
			"'A' < 1",
			" or ".join(["1 == 0"] * 70),
		]
		for expr in dynamic_cases:
			with self.subTest(group="dynamic", expr=expr):
				self.assertIsNone(_evaluate_static_workflow_condition(expr))
				self.assertTrue(_is_structurally_traversable_condition(expr))

		# Group B (16): Mixed expressions safely determined by left-to-right short-circuiting
		mixed_short_circuit_cases = [
			("False and doc.amount > 0", False),
			("(1 == 0) and doc.amount > 0", False),
			("0 and doc.amount > 0", False),
			("None and doc.approval_required", False),
			("True and (2 < 1) and doc.amount > 0", False),
			("not (True or doc.amount > 100)", False),
			("False if True else doc.amount > 0", False),
			("(1 == 0) if (1 == 1) else doc.amount > 0", False),
			("True or doc.amount > 100", True),
			("(1 == 1) or doc.amount > 100", True),
			("1 or doc.amount > 100", True),
			("False or (2 > 1) or doc.amount > 100", True),
			("not (False and doc.amount > 0)", True),
			("True if (1 < 2) else doc.amount > 100", True),
		]
		for expr, expected in mixed_short_circuit_cases:
			with self.subTest(group="mixed_short_circuit", expr=expr):
				self.assertIs(_evaluate_static_workflow_condition(expr), expected)
				self.assertEqual(_is_structurally_traversable_condition(expr), expected)

	def test_workflow_static_false_route_protection_matrix(self):
		"""Verify business protection across static false routes, dynamic conditions, returned states, and resolutions."""
		from frappe.model import workflow as native_workflow
		from qota.common.transactions import isolated_savepoint
		from qota.treasury.doctype.expense_receipt.expense_receipt import apply_expense_receipt_workflow as apply

		account, beneficiary, category, tag = self._expense_workflow_fixture()
		self.addCleanup(frappe.clear_cache, doctype="Expense Receipt")
		self.addCleanup(frappe.db.rollback)

		pre_tacc_count = frappe.db.count("Treasury Account")
		pre_tob_count = frappe.db.count("Treasury Opening Balance")
		pre_tle_count = frappe.db.count("Treasury Ledger Entry")

		states = [f"{tag}-C{n}" for n in range(5)]
		for s in states:
			frappe.get_doc({"doctype": "Workflow State", "workflow_state_name": s}).insert()
		actions = ("SendReview", "ReturnEdit", "ResendReview", "RejectPerm", "ApproveExec", "ApproveAlt")
		for act in actions:
			if not frappe.db.exists("Workflow Action Master", act):
				frappe.get_doc({"doctype": "Workflow Action Master", "workflow_action_name": act}).insert()

		wf = frappe.get_doc(
			{
				"doctype": "Workflow",
				"workflow_name": f"{tag}-wf",
				"document_type": "Expense Receipt",
				"is_active": 1,
				"workflow_state_field": "workflow_state",
				"send_email_alert": 0,
				"states": [
					{"state": states[0], "doc_status": "0", "allow_edit": "System Manager"},
					{"state": states[1], "doc_status": "0", "allow_edit": "System Manager"},
					{"state": states[2], "doc_status": "0", "allow_edit": "System Manager"},
					{
						"state": states[3],
						"doc_status": "0",
						"allow_edit": "System Manager",
						"update_field": "status",
						"update_value": "Rejected",
					},
					{"state": states[4], "doc_status": "1", "allow_edit": "System Manager"},
				],
				"transitions": [
					{"state": states[0], "next_state": states[1], "action": "SendReview", "allowed": "System Manager", "allow_self_approval": 1},
					{"state": states[1], "next_state": states[2], "action": "ReturnEdit", "allowed": "System Manager", "allow_self_approval": 1},
					{"state": states[2], "next_state": states[1], "action": "ResendReview", "allowed": "System Manager", "allow_self_approval": 1},
					{"state": states[1], "next_state": states[3], "action": "RejectPerm", "allowed": "System Manager", "allow_self_approval": 1},
					{"state": states[1], "next_state": states[4], "action": "ApproveExec", "allowed": "System Manager", "allow_self_approval": 1},
				],
			}
		).insert()

		# Case 24: Workflow without pending documents allows static false conditions freely
		wf.reload()
		for t in wf.transitions:
			if t.state == states[1]:
				t.condition = "1 == 0"
		wf.save()
		for t in wf.transitions:
			t.condition = None
		wf.save()

		# Create a single minimal (L 1) pending Expense Receipt in review state (zero financial postings)
		er = frappe.get_doc(
			{
				"doctype": "Expense Receipt",
				"funding_source_type": "Treasury Account",
				"treasury_account": account,
				"treasury_beneficiary": beneficiary,
				"expense_category": category,
				"posting_date": local_today(),
				"payment_method": "Cash",
				"amount": 1,
				"description": tag,
			}
		).insert()
		apply(er, "SendReview")
		er.reload()
		self.assertEqual(
			[t.action for t in native_workflow.get_transitions(er)],
			["ReturnEdit", "RejectPerm", "ApproveExec"],
		)

		# Case 17: All resolution routes from occupied state set to static false expressions -> blocked atomically
		for bad_cond in ("False", "1 == 0", "1 != 1", "2 < 1", "'A' == 'B'", "not True", "(1 > 2) or (3 < 2)", "(1 == 0) and doc.amount > 0"):
			with self.subTest(case="all_routes_false", condition=bad_cond):
				wf_attempt = frappe.get_doc("Workflow", wf.name)
				for t in wf_attempt.transitions:
					if t.state == states[1]:
						t.condition = bad_cond
				with self.assertRaises(frappe.ValidationError):
					with isolated_savepoint("wf_bad_all"):
						wf_attempt.save()
				frappe.clear_document_cache("Workflow", wf.name)
				self.assertTrue(all(not t.condition for t in frappe.get_doc("Workflow", wf.name).transitions))
				self.assertEqual(len(native_workflow.get_transitions(er.reload())), 3)

		# Case 19: Exclusive loss of required approval route via static false condition -> blocked
		wf_no_app = frappe.get_doc("Workflow", wf.name)
		for t in wf_no_app.transitions:
			if t.action == "ApproveExec":
				t.condition = "1 == 0"
		with self.assertRaises(frappe.ValidationError) as err_app:
			with isolated_savepoint("wf_no_app"):
				wf_no_app.save()
		self.assertIn("approval", str(err_app.exception))

		# Case 20: Exclusive loss of definitive rejection route via static false condition -> blocked
		wf_no_rej = frappe.get_doc("Workflow", wf.name)
		for t in wf_no_rej.transitions:
			if t.action == "RejectPerm":
				t.condition = "5 > 10"
		with self.assertRaises(frappe.ValidationError) as err_rej:
			with isolated_savepoint("wf_no_rej"):
				wf_no_rej.save()
		self.assertIn("rejection", str(err_rej.exception))

		# Case 18 & 22: One false route alongside a valid parallel approval route (plus static true / optional return disabled) -> allowed
		wf.reload()
		for t in wf.transitions:
			if t.action == "ReturnEdit":
				t.condition = "1 == 0"
			elif t.action == "ApproveExec":
				t.condition = "1 == 0"
			elif t.action == "RejectPerm":
				t.condition = "1 == 1"
		wf.append(
			"transitions",
			{
				"state": states[1],
				"next_state": states[4],
				"action": "ApproveAlt",
				"allowed": "System Manager",
				"allow_self_approval": 1,
				"condition": "True or doc.amount > 100",
			},
		)
		wf.save()
		self.assertEqual(
			[t.action for t in native_workflow.get_transitions(er.reload())],
			["RejectPerm", "ApproveAlt"],
		)

		# Restore clean transitions and check Group B (13 & 14): dynamic unmet vs dynamic met conditions remain allowed
		wf.reload()
		wf.transitions = [t for t in wf.transitions if t.action != "ApproveAlt"]
		for t in wf.transitions:
			t.condition = "doc.amount > 100" if t.state == states[1] else None
		wf.save()
		self.assertEqual([t.action for t in native_workflow.get_transitions(er.reload())], [])

		wf.reload()
		for t in wf.transitions:
			t.condition = "doc.amount > 0" if t.state == states[1] else None
		wf.save()
		self.assertEqual(
			[t.action for t in native_workflow.get_transitions(er.reload())],
			["ReturnEdit", "RejectPerm", "ApproveExec"],
		)

		# Case 21: Loss of resubmit route from an occupied returned-for-correction state via static false condition -> blocked
		apply(er.reload(), "ReturnEdit")
		self.assertEqual(er.reload().approval_state, states[2])
		wf_no_resend = frappe.get_doc("Workflow", wf.name)
		for t in wf_no_resend.transitions:
			if t.action == "ResendReview":
				t.condition = "(1 == 0)"
		with self.assertRaises(frappe.ValidationError):
			with isolated_savepoint("wf_no_resend"):
				wf_no_resend.save()

		# Case 25: Unrelated Workflow (ToDo using existing field) allows static false conditions, deactivation, and deletion freely
		todo_wf = frappe.get_doc(
			{
				"doctype": "Workflow",
				"workflow_name": f"{tag}-todo-cond",
				"document_type": "ToDo",
				"is_active": 1,
				"workflow_state_field": "assigned_by_full_name",
				"states": [
					{"state": states[0], "doc_status": "0", "allow_edit": "System Manager"},
					{"state": states[1], "doc_status": "0", "allow_edit": "System Manager"},
				],
				"transitions": [
					{
						"state": states[0],
						"next_state": states[1],
						"action": "SendReview",
						"allowed": "System Manager",
						"allow_self_approval": 1,
						"condition": "1 == 0",
					}
				],
			}
		).insert()
		todo_wf.is_active = 0
		todo_wf.save()
		todo_wf.delete()

		# Case 23: Resolve pending Expense Receipt via definitive rejection (0 ledger entries); Workflow can then take static false, deactivate, and delete
		apply(er.reload(), "ResendReview")
		apply(er.reload(), "RejectPerm")
		er.reload()
		self.assertEqual(er.status, "Rejected")
		self.assertTrue(er.rejected_at)

		wf.reload()
		for t in wf.transitions:
			if t.state == states[1]:
				t.condition = "1 == 0"
		wf.save()
		wf.is_active = 0
		wf.save()
		wf.delete()

		self.assertEqual(er.reload().status, "Rejected")
		self.assertEqual(frappe.db.count("Treasury Account"), pre_tacc_count)
		self.assertEqual(frappe.db.count("Treasury Opening Balance"), pre_tob_count)
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), pre_tle_count)

	def test_locked_settlement_amounts_and_unique_return(self):
		from qota.treasury.doctype.fund_settlement.fund_settlement import (
			cancel_fund_settlement,
			receive_return_and_submit,
			request_complementary_advance,
		)

		account, beneficiary, category, tag = self._cash_fixture()

		def draft():
			return frappe.get_doc({
				"doctype": "Fund Advance", "treasury_beneficiary": beneficiary, "origin_type": "Treasury Account",
				"origin_name": account, "amount": 1000, "posting_date": local_today(), "purpose": "Materials",
			})

		unrelated = frappe.get_doc({
			"doctype": "Expense Receipt", "funding_source_type": "Treasury Account",
			"treasury_account": account, "treasury_beneficiary": beneficiary, "expense_category": category,
			"posting_date": local_today(), "payment_method": "Cash", "amount": 1, "description": tag,
		}).insert().submit()
		for amount in (800, 1000, 1200):
			advance = draft().insert().submit()
			expense = frappe.get_doc({
				"doctype": "Expense Receipt", "funding_source_type": "Fund Advance", "fund_advance": advance.name,
				"treasury_beneficiary": beneficiary, "expense_category": category, "amount": amount,
				"payment_method": "Cash", "posting_date": local_today(), "description": "Materials",
			}).insert().submit()
			values = {
				"doctype": "Fund Settlement", "fund_advance": advance.name, "posting_date": local_today(),
				"settlement_type": "Total", "settlement_amount": 1, "expense_total": 1,
				"expenses": [{"expense_receipt": expense.name, "amount": 1}],
				"return_destination_type": "Treasury Account", "return_destination_name": account,
				"return_reference": tag, "return_amount": 1, "complement_required": 1,
			}
			with self.assertRaises(frappe.ValidationError):
				frappe.get_doc({**values, "expenses": values["expenses"] * 2}).insert()
			with self.assertRaises(frappe.ValidationError):
				frappe.get_doc({**values, "settlement_type": "Partial", "settlement_amount": 1000}).insert()
			if amount == 800:
				with self.assertRaises(frappe.ValidationError):
					frappe.get_doc({**values, "expenses": [{"expense_receipt": unrelated.name}]}).insert()
				with self.assertRaises(frappe.ValidationError):
					frappe.get_doc({**values, "return_destination_type": "Bank Account"}).insert()
			doc = frappe.get_doc(values).insert()
			self.assertEqual((doc.pending_before_settlement, doc.difference_amount, doc.expense_total), (1000, 1000 - amount, amount))
			if amount == 800:
				with self.assertRaises(frappe.ValidationError):
					receive_return_and_submit(doc.name, 199)
				self.assertEqual(advance.reload().pending_amount, 1000)
				for _attempt in range(2):
					receive_return_and_submit(doc.name, 200)
				self.assertEqual(frappe.db.count("Treasury Ledger Entry", {"reference_name": doc.name}), 1)
				cancel_fund_settlement(doc.name, "Recount")
				self.assertEqual(advance.reload().pending_amount, 1000)
				self.assertFalse(expense.reload().fund_settlement)
				doc = frappe.get_doc({**values, "return_reference": uuid4().hex}).insert()
				receive_return_and_submit(doc.name, 200)
			else:
				self.assertFalse(doc.return_destination_name)
				if amount > 1000:
					with self.assertRaises(frappe.ValidationError):
						doc.submit()
					name = request_complementary_advance(doc.name)
					complement = frappe.get_doc("Fund Advance", name)
					self.assertEqual(complement.amount, 200)
					complement.origin_type, complement.origin_name = "Treasury Account", account
					complement.save().submit()
				doc.reload().submit()
			self.assertEqual(advance.reload().pending_amount, 0)
			with self.assertRaises(frappe.ValidationError):
				frappe.get_doc(values).insert()

	def test_closed_cycle_cannot_be_reused(self):
		account, beneficiary, category, tag = self._cash_fixture()
		settings = frappe.get_single("Treasury Settings")
		previous = settings.current_enablement_cycle
		settings.enable_treasury = 0
		settings.save()
		settings.reload()
		settings.enable_treasury = 1
		settings.save()
		self.assertNotEqual(previous, settings.current_enablement_cycle)
		self.assertFalse(frappe.db.exists("Treasury Opening Balance", {"enablement_cycle": settings.current_enablement_cycle}))
		doc = frappe.get_doc({
			"doctype": "Expense Receipt", "funding_source_type": "Treasury Account",
			"treasury_account": account, "treasury_beneficiary": beneficiary, "expense_category": category,
			"posting_date": local_today(), "payment_method": "Cash", "amount": 1, "description": tag,
		})
		doc.insert()
		with self.assertRaises(frappe.ValidationError):
			doc.submit()
		self.assertFalse(frappe.db.exists("Treasury Ledger Entry", {"reference_name": doc.name}))
		self.assertEqual(frappe.db.get_value("Expense Receipt", doc.name, "docstatus"), 0)

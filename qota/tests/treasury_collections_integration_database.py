# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Database integration tests for Collections + Treasury sessions, verification, credits, refunds, income, and expenses."""

from __future__ import annotations

from calendar import month_name, monthrange
from contextlib import ExitStack
from datetime import date, timedelta
from decimal import Decimal
import os
import unittest
from unittest.mock import patch
import uuid

import frappe
from frappe.utils import add_days, cint, today

from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import (
	AVAILABLE_CREDIT,
	get_contract_available_credit_balance,
	record_advance_credit,
)
from qota.collections.doctype.payment_receipt.payment_receipt import (
	cancel_payment_receipt_with_reason,
	refund_custodial_receipt_balance,
)
from qota.collections.doctype.payment_verification.payment_verification import (
	approve_payment_verification,
	reject_payment_verification,
)
from qota.common.dates import local_now, local_today
from qota.common.money import get_institutional_currency
from qota.roles import DEFAULT_ROLES, ensure_default_roles
from qota.service_management.contract_closure import evaluate_contract_closure
from qota.service_management.doctype.contract_service.contract_service import activate_service
from qota.service_management.doctype.service_status_cycle.service_status_cycle import (
	evaluate_service_suspension_eligibility,
)
from qota.service_management.service_policy_weekdays import WEEKDAY_NAMES
from qota.treasury.doctype.cash_session.cash_session import (
	close_session,
	close_session_exceptionally,
	get_operator_cash_session_status,
	open_cash_session,
)
from qota.treasury.doctype.treasury_beneficiary.treasury_beneficiary import (
	get_beneficiary_financial_history,
)
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import (
	get_container_balances,
)


def connect_disposable_site():
	site = os.environ.get("QOTA_TEST_SITE", "test-qota-services-clean-20261129.localhost")
	if site == "qota.localhost":
		raise RuntimeError("Refusing to run mutating Treasury integration tests on qota.localhost.")
	sites_path = "/home/frappe/frappe-bench/sites"
	frappe.init(site=site, sites_path=sites_path)
	os.chdir(sites_path)
	frappe.connect()
	frappe.set_user("Administrator")


class TreasuryCollectionsIntegrationDatabaseTests(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		if not getattr(frappe.local, "site", None):
			connect_disposable_site()
		if frappe.local.site == "qota.localhost":
			raise RuntimeError("Refusing to run mutating Treasury integration tests on qota.localhost.")

	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		self.stack = ExitStack()
		self.stack.enter_context(patch.object(frappe.db, "commit", lambda: None))
		self.addCleanup(self._cleanup)
		self.tag = uuid.uuid4().hex[:8]
		self.created_private_files: list[str] = []
		self.currency = get_institutional_currency()

		bs = frappe.get_single("Billing Settings")
		bs.company_name = bs.company_name or "Qota Test Utility"
		bs.water_service_label = bs.water_service_label or "Water"
		bs.default_currency = self.currency
		bs.cycle_start_day = bs.cycle_start_day or 1
		bs.days_until_due = 10
		bs.allow_fine_modification = 1
		bs.allow_surcharge_modification = 1
		bs.save(ignore_permissions=True)

		cs = frappe.get_single("Collections Settings")
		cs.allow_partial_payments = 1
		cs.enable_change_calculation = 0
		cs.enable_payment_verification = 0
		cs.available_credit_application = "Automatic"
		cs.allow_balance_transfer = 1
		cs.allow_own_contract_transfer = 1
		cs.allow_third_party_transfer = 1
		cs.allow_partial_balance_transfer = 1
		cs.save(ignore_permissions=True)

	def _cleanup(self):
		frappe.set_user("Administrator")
		for path in self.created_private_files:
			try:
				if os.path.isfile(path):
					os.remove(path)
			except OSError:
				pass
		frappe.db.rollback()
		frappe.clear_document_cache("Treasury Settings", "Treasury Settings")
		frappe.clear_document_cache("Collections Settings", "Collections Settings")
		self.stack.close()

	def _create_user(self, label: str, roles: list[str]) -> str:
		email = f"int-{label}-{self.tag}-{uuid.uuid4().hex[:5]}@example.invalid"
		u = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": f"Int {label}",
				"enabled": 1,
				"user_type": "System User",
				"send_welcome_email": 0,
			}
		)
		u.insert(ignore_permissions=True)
		for role in roles:
			frappe.get_doc(
				{
					"doctype": "Has Role",
					"parent": email,
					"parenttype": "User",
					"parentfield": "roles",
					"role": role,
				}
			).db_insert()
		frappe.clear_cache(user=email)
		return email

	def _restrict_user(self, user_email: str, doctype: str, record_name: str):
		up = frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": user_email,
				"allow": doctype,
				"for_value": record_name,
				"apply_to_all_doctypes": 1,
			}
		)
		up.insert(ignore_permissions=True)
		frappe.clear_cache(user=user_email)
		return up

	def _enable_treasury(self):
		ts = frappe.get_single("Treasury Settings")
		ts.enable_treasury = 1
		ts.cash_count_mode = "Total Amount"
		ts.status_change_reason = "Integration test activation"
		ts.save(ignore_permissions=True)
		return ts.current_enablement_cycle

	def _open_balance(self, target_type: str, target_name: str, amount: float):
		ob = frappe.get_doc(
			{
				"doctype": "Treasury Opening Balance",
				"posting_date": today(),
				"target_type": target_type,
				"target_name": target_name,
				"opening_amount": amount,
				"justification": "Initial test balance",
			}
		)
		ob.insert(ignore_permissions=True)
		ob.submit()
		return ob

	def _make_private_file(self, filename: str, content: bytes) -> str:
		fdoc = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": f"{self.tag}_{filename}",
				"is_private": 1,
				"content": content,
			}
		)
		fdoc.insert(ignore_permissions=True)
		full_path = frappe.get_site_path(fdoc.file_url.lstrip("/"))
		self.created_private_files.append(full_path)
		return fdoc.file_url

	def _make_full_service_stack(self, price: float = 100.0, late_daily: float = 5.0):
		sub = frappe.get_doc(
			{
				"doctype": "Subscriber",
				"full_name": f"Sub {self.tag} {uuid.uuid4().hex[:4]}",
				"id_type": "National ID",
				"id_number": uuid.uuid4().hex[:10].upper(),
			}
		).insert(ignore_permissions=True)

		prem1 = frappe.get_doc(
			{"doctype": "Premises", "sector": f"S-{self.tag}", "block": "1", "house_number": uuid.uuid4().hex[:4]}
		).insert(ignore_permissions=True)
		prem2 = frappe.get_doc(
			{"doctype": "Premises", "sector": f"S-{self.tag}", "block": "2", "house_number": uuid.uuid4().hex[:4]}
		).insert(ignore_permissions=True)

		st = frappe.get_doc(
			{
				"doctype": "Service Type",
				"service_name": f"ST-{self.tag}-{uuid.uuid4().hex[:3]}",
				"policy_effective_from": "2026-01-01",
				"allowed_billing_modalities": "Both",
				"incomplete_period_policy": "Full Charge",
				"is_suspendable": 1,
				"overdue_cycles_for_suspension": 1,
				"min_suspension_notice_days": 0,
				"allow_suspension_on_request": 1,
				"allow_suspension_for_fine": 1,
				"requires_technical_cut": 0,
				"requires_reconnection_charge": 0,
				"apply_automatic_late_surcharge": 1 if late_daily > 0 else 0,
				"late_surcharge_grace_days": 0,
				"allowed_suspension_weekdays": [{"weekday": w} for w in WEEKDAY_NAMES],
				"allowed_reconnection_weekdays": [{"weekday": w} for w in WEEKDAY_NAMES],
			}
		).insert(ignore_permissions=True)

		cat = frappe.get_doc(
			{
				"doctype": "Service Category",
				"service_name": f"CAT-{self.tag}-{uuid.uuid4().hex[:3]}",
				"service_type": st.name,
				"is_active": 1,
			}
		).insert(ignore_permissions=True)

		rate = frappe.get_doc(
			{
				"doctype": "Service Rate",
				"rate_name": f"Rate {self.tag} {uuid.uuid4().hex[:3]}",
				"rate_scope": "Standard",
				"service_type": st.name,
				"service_category": cat.name,
				"billing_basis": "Flat Rate",
				"flat_rate_price": price,
				"effective_from": "2026-01-01",
				"is_active": 1,
			}
		).insert(ignore_permissions=True)
		rate.submit()

		if late_daily > 0:
			from qota.service_management.doctype.service_charge_type.service_charge_type import (
				ensure_native_charge_types,
			)

			ensure_native_charge_types()
			late_ct = frappe.db.get_value(
				"Service Charge Type", {"charge_code": "LATE_PAYMENT_SURCHARGE"}, "name"
			)
			if late_ct:
				scr = frappe.get_doc(
					{
						"doctype": "Service Charge Rate",
						"charge_type": late_ct,
						"scope": "Service Type",
						"service_type": st.name,
						"calculation_mode": "Daily Fixed Amount",
						"amount": late_daily,
						"effective_from": "2026-01-01",
					}
				).insert(ignore_permissions=True)
				scr.submit()

		fine_suffix = uuid.uuid4().hex[:3].upper()
		fine_ct = frappe.get_doc(
			{
				"doctype": "Service Charge Type",
				"charge_name": f"Fine {self.tag} {fine_suffix}",
				"charge_code": f"FINE_{self.tag}_{fine_suffix}",
				"charge_category": "Fine",
				"is_active": 1,
			}
		).insert(ignore_permissions=True)
		fine_rate = frappe.get_doc(
			{
				"doctype": "Service Charge Rate",
				"charge_type": fine_ct.name,
				"scope": "General",
				"calculation_mode": "Fixed Amount",
				"amount": 50.0,
				"effective_from": "2026-01-01",
			}
		).insert(ignore_permissions=True)
		fine_rate.submit()

		c1 = frappe.get_doc(
			{"doctype": "Service Contract", "subscriber": sub.name, "premises": prem1.name, "start_date": "2026-01-01"}
		).insert(ignore_permissions=True)
		c1.submit()
		cs1 = frappe.get_doc(
			{
				"doctype": "Contract Service",
				"service_contract": c1.name,
				"service_type": st.name,
				"service_category": cat.name,
				"billing_basis": "Flat Rate",
				"start_date": "2026-01-01",
			}
		).insert(ignore_permissions=True)
		activate_service(cs1.name, "2026-01-01")

		c2 = frappe.get_doc(
			{"doctype": "Service Contract", "subscriber": sub.name, "premises": prem2.name, "start_date": "2026-01-01"}
		).insert(ignore_permissions=True)
		c2.submit()
		cs2 = frappe.get_doc(
			{
				"doctype": "Contract Service",
				"service_contract": c2.name,
				"service_type": st.name,
				"service_category": cat.name,
				"billing_basis": "Flat Rate",
				"start_date": "2026-01-01",
			}
		).insert(ignore_permissions=True)
		activate_service(cs2.name, "2026-01-01")

		return {
			"subscriber": sub,
			"service_type": st,
			"category": cat,
			"fine_charge_type": fine_ct,
			"c1": c1,
			"cs1": cs1,
			"c2": c2,
			"cs2": cs2,
		}

	def _emit_monthly_bill(self, contract_name: str, year_int: int, month_num: int, due_date: str | None = None):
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

		m_name = month_name[month_num]
		start_dt = date(year_int, month_num, 1)
		end_dt = date(year_int, month_num, monthrange(year_int, month_num)[1])
		cyc_name = frappe.db.get_value(
			"Billing Cycle", {"fiscal_year": year_str, "fiscal_month": m_name, "docstatus": ["!=", 2]}, "name"
		)
		if not cyc_name:
			cyc = frappe.get_doc(
				{
					"doctype": "Billing Cycle",
					"fiscal_year": year_str,
					"fiscal_month": m_name,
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

		post_eval = str(add_days(end_dt, 7))
		with (
			patch("qota.billing.doctype.monthly_bill.monthly_bill.today", return_value=post_eval),
			patch("qota.billing.engine.frappe.utils.today", return_value=post_eval),
		):
			mb = frappe.get_doc(
				{
					"doctype": "Monthly Bill",
					"service_contract": contract_name,
					"billing_cycle": cyc_name,
					"fiscal_year": year_str,
					"fiscal_month": m_name,
					"start_date": start_dt,
					"end_date": end_dt,
					"posting_date": post_eval,
				}
			).insert(ignore_permissions=True)
			mb.submit()

		dle_name = frappe.db.get_value(
			"Debt Ledger Entry", {"reference_doctype": "Monthly Bill", "reference_name": mb.name}, "name"
		)
		if due_date:
			frappe.db.set_value("Debt Ledger Entry", dle_name, "due_date", due_date, update_modified=False)
		return mb, dle_name

	def test_01_native_authorization_custom_roles_user_permissions_and_expense_workflow(self):
		ensure_default_roles()
		for role_name in DEFAULT_ROLES:
			self.assertTrue(frappe.db.exists("Role", role_name))

		# Create a custom role managed via native DocPerm (Custom DocPerm) without hardcoded role names in controllers.
		custom_role = f"Board Expense Approver {self.tag}"
		frappe.get_doc({"doctype": "Role", "role_name": custom_role, "desk_access": 1}).insert(ignore_permissions=True)
		for dt, perms in (
			("Expense Receipt", {"read": 1, "write": 1, "create": 1, "submit": 1, "cancel": 1}),
			("Treasury Account", {"read": 1, "select": 1}),
			("Expense Category", {"read": 1, "select": 1}),
			("Treasury Beneficiary", {"read": 1, "select": 1}),
			("Cash Session Exceptional Closure", {"read": 1, "write": 1, "create": 1, "submit": 1}),
			("Collection Point", {"read": 1, "select": 1}),
			("Cash Session", {"read": 1}),
		):
			frappe.get_doc(
				{
					"doctype": "Custom DocPerm",
					"parent": dt,
					"role": custom_role,
					"permlevel": 0,
					**perms,
				}
			).insert(ignore_permissions=True)
		frappe.clear_cache()

		board_user = self._create_user("board", [custom_role])
		acc_allowed = frappe.get_doc(
			{"doctype": "Treasury Account", "account_name": f"AllowedCash {self.tag}", "account_type": "Main Cash", "enabled": 1}
		).insert()
		acc_blocked = frappe.get_doc(
			{"doctype": "Treasury Account", "account_name": f"BlockedCash {self.tag}", "account_type": "Main Cash", "enabled": 1}
		).insert()
		self._restrict_user(board_user, "Treasury Account", acc_allowed.name)

		cat = frappe.get_doc({"doctype": "Expense Category", "category_name": f"Fuel {self.tag}", "is_active": 1}).insert()
		ben = frappe.get_doc(
			{"doctype": "Treasury Beneficiary", "beneficiary_name": f"Supplier {self.tag}", "beneficiary_type": "Legal Entity", "enabled": 1}
		).insert()
		cycle = self._enable_treasury()
		self._open_balance("Treasury Account", acc_allowed.name, 500.0)
		self._open_balance("Treasury Account", acc_blocked.name, 500.0)

		# Configure native Frappe Workflow on Expense Receipt: Draft -> Pending Board Review (doc_status=0) -> Approved (doc_status=1)
		for state_name, style in (("Draft", "Warning"), ("Pending Board Review", "Primary"), ("Approved", "Success")):
			if not frappe.db.exists("Workflow State", state_name):
				frappe.get_doc({"doctype": "Workflow State", "workflow_state_name": state_name, "style": style}).insert(
					ignore_permissions=True
				)
		for action_name in ("Send for Review", "Approve Expense"):
			if not frappe.db.exists("Workflow Action Master", action_name):
				frappe.get_doc({"doctype": "Workflow Action Master", "workflow_action_name": action_name}).insert(
					ignore_permissions=True
				)

		wf = frappe.get_doc(
			{
				"doctype": "Workflow",
				"workflow_name": f"Expense Approval {self.tag}",
				"document_type": "Expense Receipt",
				"is_active": 1,
				"workflow_state_field": "workflow_state",
				"send_email_alert": 0,
				"states": [
					{"state": "Draft", "doc_status": "0", "allow_edit": custom_role},
					{"state": "Pending Board Review", "doc_status": "0", "allow_edit": custom_role},
					{"state": "Approved", "doc_status": "1", "allow_edit": custom_role},
				],
				"transitions": [
					{
						"state": "Draft",
						"action": "Send for Review",
						"next_state": "Pending Board Review",
						"allowed": custom_role,
						"allow_self_approval": 1,
					},
					{
						"state": "Pending Board Review",
						"action": "Approve Expense",
						"next_state": "Approved",
						"allowed": custom_role,
						"allow_self_approval": 1,
					},
				],
			}
		).insert(ignore_permissions=True)
		self.addCleanup(lambda: frappe.db.set_value("Workflow", wf.name, "is_active", 0))

		# User Permission blocks creating/submitting on acc_blocked.
		frappe.set_user(board_user)
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc(
				{
					"doctype": "Expense Receipt",
					"posting_date": today(),
					"expense_category": cat.name,
					"treasury_beneficiary": ben.name,
					"funding_source_type": "Treasury Account",
					"treasury_account": acc_blocked.name,
					"payment_method": "Cash",
					"amount": 80.0,
					"description": "Unauthorized account test",
				}
			).insert()

		# Create Draft on acc_allowed -> 0 new TLEs.
		tle_before = frappe.db.count("Treasury Ledger Entry", {"container_name": acc_allowed.name})
		exp = frappe.get_doc(
			{
				"doctype": "Expense Receipt",
				"posting_date": today(),
				"expense_category": cat.name,
				"treasury_beneficiary": ben.name,
				"funding_source_type": "Treasury Account",
				"treasury_account": acc_allowed.name,
				"payment_method": "Cash",
				"amount": 120.0,
				"description": "Pump maintenance parts",
			}
		).insert()
		self.assertEqual(exp.docstatus, 0)
		self.assertEqual(frappe.db.count("Treasury Ledger Entry", {"container_name": acc_allowed.name}), tle_before)

		# Transition to intermediate Workflow state 'Pending Board Review' (docstatus=0) -> STILL 0 new TLEs!
		from frappe.model.workflow import apply_workflow

		exp = apply_workflow(exp, "Send for Review")
		self.assertEqual(exp.docstatus, 0)
		self.assertEqual(exp.workflow_state, "Pending Board Review")
		self.assertEqual(frappe.db.count("Treasury Ledger Entry", {"container_name": acc_allowed.name}), tle_before)

		# Transition to 'Approved' (docstatus=1) -> posts Direct Expense (-120.00)!
		exp = apply_workflow(exp, "Approve Expense")
		self.assertEqual(exp.docstatus, 1)
		self.assertEqual(exp.status, "Submitted")
		self.assertTrue(exp.treasury_ledger_entry)
		self.assertEqual(
			get_container_balances("Treasury Account", acc_allowed.name, cycle)["available_balance"],
			Decimal("380.00"),
		)

		# Guest is rejected on whitelisted endpoints.
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			get_beneficiary_financial_history(ben.name)

	def test_02_cash_session_daily_validity_same_day_reopen_and_exceptional_closure_relief(self):
		mgr = self._create_user("mgr2", ["Treasury Manager"])
		csh1 = self._create_user("csh2a", ["Collections User"])
		csh2 = self._create_user("csh2b", ["Collections User"])
		cu1 = frappe.get_doc({"doctype": "Collection User", "user": csh1, "enabled": 1}).insert()
		frappe.get_doc({"doctype": "Collection User", "user": csh2, "enabled": 1}).insert()
		cp = frappe.get_doc({"doctype": "Collection Point", "point_name": f"MainWindow {self.tag}", "access_mode": "Open Access", "enabled": 1}).insert()

		self._enable_treasury()
		self._open_balance("Collection Point", cp.name, 100.0)
		stack = self._make_full_service_stack(price=100.0, late_daily=0.0)
		_mb, dle = self._emit_monthly_bill(stack["c1"].name, 2026, 1)

		frappe.set_user(csh1)
		st_none = get_operator_cash_session_status()
		self.assertEqual(st_none["state"], "none")

		receipt_values = {
			"doctype": "Payment Receipt",
			"service_contract": stack["c1"].name,
			"payment_date": local_today(),
			"mode_of_payment": "Bank Transfer",
			"reference_no": "TRF-DAILY-1",
			"payment_items": [{"debt_ledger_entry": dle, "amount": 100.0}],
		}
		with self.assertRaisesRegex(frappe.ValidationError, "No Open Cash Session"):
			frappe.get_doc(receipt_values).insert()

		s1_res = open_cash_session(cp.name, counted_opening_cash=100.0)
		s1_name = s1_res["name"]
		st_valid = get_operator_cash_session_status()
		self.assertEqual(st_valid["state"], "open_valid")
		draft = frappe.get_doc(receipt_values).insert()
		draft.payment_methods[0].reference_no = "TRF-DAILY-2"
		draft.save()

		# Simulate a session left open from yesterday (institutional daily validity).
		yesterday_dt = local_now() - timedelta(days=1)
		frappe.db.set_value("Cash Session", s1_name, "opened_at", yesterday_dt, update_modified=False)

		st_stale = get_operator_cash_session_status()
		self.assertEqual(st_stale["state"], "open_stale")

		with self.assertRaisesRegex(frappe.ValidationError, "before the current institutional date"):
			frappe.get_doc(receipt_values).insert()
		with self.assertRaisesRegex(frappe.ValidationError, "before the current institutional date"):
			draft.save()
		with self.assertRaisesRegex(frappe.ValidationError, "before the current institutional date"):
			draft.reload().submit()

		# Close yesterday's session with real count and open today's session -> same-day close & reopen also works!
		close_session(s1_name, counted_closing_cash=95.0, closing_difference_reason="5 shortage from yesterday")
		with self.assertRaisesRegex(frappe.ValidationError, "No Open Cash Session"):
			draft.reload().save()
		with self.assertRaisesRegex(frappe.ValidationError, "No Open Cash Session"):
			draft.reload().submit()
		self.assertEqual(draft.reload().payment_methods[0].reference_no, "TRF-DAILY-2")
		s2_res = open_cash_session(cp.name, counted_opening_cash=95.0)
		draft.save()
		close_session(s2_res["name"], counted_closing_cash=95.0)
		s3_res = open_cash_session(cp.name, counted_opening_cash=95.0)
		self.assertEqual(get_operator_cash_session_status()["state"], "open_valid")

		# Custodian csh1 becomes unavailable -> mgr executes Cash Session Exceptional Closure, preserving cu1 as original custodian!
		frappe.set_user(mgr)
		exc_res = close_session_exceptionally(
			s3_res["name"],
			exceptional_closure_reason="Custodian left for urgent medical appointment",
			counted_closing_cash=95.0,
		)
		self.assertTrue(exc_res["exceptional_closure"].startswith("CSEC-"))
		self.assertEqual(exc_res["collection_user"], cu1.name)
		self.assertEqual(frappe.db.get_value("Cash Session", s3_res["name"], "collection_user"), cu1.name)

		# Cash Session Exceptional Closure cannot be cancelled.
		exc_doc = frappe.get_doc("Cash Session Exceptional Closure", exc_res["exceptional_closure"])
		with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
			exc_doc.cancel()

		# Second operator csh2 can now open a fresh session on the relieved Collection Point!
		frappe.set_user(csh2)
		s4_res = open_cash_session(cp.name, counted_opening_cash=95.0)
		self.assertEqual(s4_res["status"], "Open")

	def test_03_five_methods_change_validation_effective_date_and_contract_blocks(self):
		mgr = self._create_user("mgr3", ["Treasury Manager", "Collections Manager"])
		csh = self._create_user("csh3", ["Collections User"])
		frappe.get_doc({"doctype": "Collection User", "user": csh, "enabled": 1}).insert()
		cp = frappe.get_doc({"doctype": "Collection Point", "point_name": f"Win3 {self.tag}", "access_mode": "Open Access", "enabled": 1}).insert()
		bank = frappe.get_doc(
			{"doctype": "Treasury Account", "account_name": f"Bank3 {self.tag}", "account_type": "Bank", "bank_name": "BCH", "enabled": 1}
		).insert()

		cycle = self._enable_treasury()
		# Drawer starts with only 20.00 available cash!
		self._open_balance("Collection Point", cp.name, 20.0)
		self._open_balance("Treasury Account", bank.name, 0.0)

		cs = frappe.get_single("Collections Settings")
		cs.enable_change_calculation = 1
		cs.save(ignore_permissions=True)

		stack = self._make_full_service_stack(price=100.0, late_daily=5.0)
		mb1, dle1 = self._emit_monthly_bill(stack["c1"].name, 2026, 1, due_date="2026-02-10")
		_mb2_c2, dle_c2 = self._emit_monthly_bill(stack["c2"].name, 2026, 1, due_date="2026-02-10")

		frappe.set_user(csh)
		sess_name = open_cash_session(cp.name, counted_opening_cash=20.0)["name"]

		# 1. Count cash tendered when checking change, and post only the retained cash.
		pr_change_ok = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": stack["c2"].name,
				"payment_date": "2026-02-08 10:00:00",
				"mode_of_payment": "Cash",
				"payment_items": [{"debt_ledger_entry": dle_c2, "amount": 100.0}],
			}
		).insert()
		pr_change_ok.__dict__["__cash_confirmation"] = {"required": "100.00", "received": "150.00"}
		pr_change_ok.submit()
		self.assertEqual(pr_change_ok.status, "Paid")
		self.assertEqual(pr_change_ok.change_returned_amount, 50.0)
		self.assertEqual(get_container_balances("Collection Point", cp.name, cycle)["physical_balance"], Decimal("120.00"))

		# 2. Submit non-cash Bank Deposit on c1 with effective payment_date ON TIME (2026-02-09 <= due 2026-02-10)
		import io
		from pypdf import PdfWriter

		slip_buf = io.BytesIO()
		slip_writer = PdfWriter()
		slip_writer.add_blank_page(width=72, height=72)
		slip_writer.write(slip_buf)
		pdf_url = self._make_private_file("deposit_slip.pdf", slip_buf.getvalue())
		pr_dep = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": stack["c1"].name,
				"payment_date": "2026-02-09 14:30:00",
				"edit_posting_date": 1,
				"mode_of_payment": "Bank Deposit",
				"reference_no": "DEP-9001",
				"supporting_attachment": pdf_url,
				"payment_items": [{"debt_ledger_entry": dle1, "amount": 100.0}],
			}
		).insert()
		pr_dep.submit()
		pr_dep.reload()
		self.assertEqual(pr_dep.status, "Pending Verification")
		self.assertTrue(pr_dep.payment_verification)

		# Non-cash receipt does NOT increase physical cash in Cash Session!
		self.assertEqual(get_container_balances("Collection Point", cp.name, cycle)["physical_balance"], Decimal("120.00"))

		# 3. Contract c1 blocks while verification is Pending:
		frappe.set_user("Administrator")
		# (a) Blocks any new Payment Receipt on c1 (even an advance deposit)
		with self.assertRaisesRegex(frappe.ValidationError, "pending verification"):
			frappe.get_doc(
				{
					"doctype": "Payment Receipt",
					"service_contract": stack["c1"].name,
					"payment_date": "2026-02-12 09:00:00",
					"mode_of_payment": "Cash",
					"payment_items": [{"debt_ledger_entry": dle1, "amount": 100.0}],
				}
			).insert()

		# (b) Blocks Service Suspension eligibility & order creation on c1
		elig = evaluate_service_suspension_eligibility(stack["cs1"].name, "Delinquency", eval_date="2026-02-20")
		self.assertFalse(elig["eligible"])
		self.assertIn("pending verification", elig["reason"])

		# (c) Blocks Service Charge (Fine) on c1
		with self.assertRaisesRegex(frappe.ValidationError, "pending verification"):
			frappe.get_doc(
				{
					"doctype": "Service Charge",
					"posting_date": "2026-02-15",
					"service_contract": stack["c1"].name,
					"contract_service": stack["cs1"].name,
					"charge_type": stack["fine_charge_type"].name,
					"amount": 50.0,
					"description": "Manual fine attempt while pending verification",
				}
			).insert()

		# (d) Blocks Monthly Bill cancellation, Debt Refinancing, and Billing Regularization on c1
		with self.assertRaisesRegex(frappe.ValidationError, "pending verification"):
			mb1.cancel()
		with self.assertRaisesRegex(frappe.ValidationError, "pending verification"):
			frappe.get_doc(
				{
					"doctype": "Debt Refinancing",
					"service_contract": stack["c1"].name,
					"posting_date": "2026-02-15",
					"num_installments": 3,
					"interest_modality": "No Interest",
					"reason": "Blocked while pending verification",
				}
			).insert()

		# (e) Blocks contract closure on c1
		closure_eval = evaluate_contract_closure(stack["c1"].name, "2026-03-01")
		self.assertFalse(closure_eval["can_close"])

		# (f) Sibling contract c2 of SAME subscriber remains 100% operational, AND ordinary Monthly Bill emission on c1 for February continues normally!
		mb_feb_c1, dle_feb_c1 = self._emit_monthly_bill(stack["c1"].name, 2026, 2, due_date="2026-03-10")
		self.assertEqual(mb_feb_c1.docstatus, 1)
		_mb_feb_c2, dle_feb_c2 = self._emit_monthly_bill(stack["c2"].name, 2026, 2, due_date="2026-03-10")

		frappe.set_user(csh)
		pr_c2_card = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": stack["c2"].name,
				"payment_date": "2026-03-05 11:00:00",
				"mode_of_payment": "Card",
				"reference_no": "AUTH-7788",
				"payment_items": [{"debt_ledger_entry": dle_feb_c2, "amount": 100.0}],
			}
		).insert()
		pr_c2_card.submit()
		self.assertEqual(pr_c2_card.status, "Pending Verification")

		# Close Cash Session BEFORE verification is approved -> closing_snapshot records non-cash & pending verifications, and later approval does NOT mutate the closed session!
		close_res = close_session(sess_name, counted_closing_cash=120.0)
		self.assertEqual(close_res["status"], "Closed")
		closed_snap_before = frappe.db.get_value("Cash Session", sess_name, "closing_snapshot_json")

		# Approve c1's Bank Deposit days AFTER due_date -> evaluates late surcharge at effective payment_date (2026-02-09 -> 0 surcharge!)
		frappe.set_user(mgr)
		app_res = approve_payment_verification(pr_dep.payment_verification, destination_account=bank.name)
		self.assertEqual(app_res["status"], "Approved")
		self.assertEqual(app_res["receipt_status"], "Paid")
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle1, "status"), "Paid")
		self.assertEqual(get_container_balances("Treasury Account", bank.name, cycle)["available_balance"], Decimal("100.00"))
		self.assertEqual(frappe.db.get_value("Cash Session", sess_name, "closing_snapshot_json"), closed_snap_before)

		# Contextual reference uniqueness blocks reusing DEP-9001 on the same Bank account for Bank Deposit!
		frappe.set_user(csh)
		open_cash_session(cp.name, counted_opening_cash=120.0)
		pr_dup_ref = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": stack["c1"].name,
				"payment_date": "2026-03-06 10:00:00",
				"mode_of_payment": "Bank Deposit",
				"reference_no": " dep-9001 ",
				"payment_items": [{"debt_ledger_entry": dle_feb_c1, "amount": 100.0}],
			}
		).insert()
		pr_dup_ref.submit()
		frappe.set_user(mgr)
		with self.assertRaisesRegex(frappe.ValidationError, "already registered on Paid Payment Receipt"):
			approve_payment_verification(pr_dup_ref.payment_verification, destination_account=bank.name)
		reject_payment_verification(pr_dup_ref.payment_verification, "Duplicate deposit slip reference")

		# Also verify Check payment method on c1 February bill!
		frappe.set_user(csh)
		pr_chk = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": stack["c1"].name,
				"payment_date": "2026-03-07 10:00:00",
				"mode_of_payment": "Check",
				"reference_no": "CHK-5500",
				"check_bank": "Banco Atlantida",
				"check_date": "2026-03-07",
				"payment_items": [{"debt_ledger_entry": dle_feb_c1, "amount": 100.0}],
			}
		).insert()
		pr_chk.submit()
		frappe.set_user(mgr)
		approve_payment_verification(pr_chk.payment_verification, destination_account=bank.name)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle_feb_c1, "status"), "Paid")

	def test_04_combined_payment_rejection_converts_net_retained_cash_to_available_credit(self):
		mgr = self._create_user("mgr4", ["Treasury Manager"])
		csh = self._create_user("csh4", ["Collections User"])
		frappe.get_doc({"doctype": "Collection User", "user": csh, "enabled": 1}).insert()
		cp = frappe.get_doc({"doctype": "Collection Point", "point_name": f"Win4 {self.tag}", "access_mode": "Open Access", "enabled": 1}).insert()

		cycle = self._enable_treasury()
		self._open_balance("Collection Point", cp.name, 100.0)

		cs = frappe.get_single("Collections Settings")
		cs.enable_change_calculation = 1
		cs.save(ignore_permissions=True)

		stack = self._make_full_service_stack(price=500.0, late_daily=0.0)
		_mb, dle = self._emit_monthly_bill(stack["c1"].name, 2026, 1)

		frappe.set_user(csh)
		session = open_cash_session(cp.name, counted_opening_cash=100.0)["name"]

		# Combined payment: 300.00 net cash (350.00 tendered, 50.00 change returned) + 200.00 Bank Transfer = 500.00 total!
		pr_comb = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": stack["c1"].name,
				"payment_date": today(),
				"mode_of_payment": "Combined",
				"payment_methods": [
					{"payment_method": "Cash", "amount": 300.0},
					{"payment_method": "Bank Transfer", "amount": 200.0, "reference_no": "TRF-BOUNCED-200"},
				],
				"payment_items": [{"debt_ledger_entry": dle, "amount": 500.0}],
			}
		).insert()
		pr_comb.__dict__["__cash_confirmation"] = {"required": "300.00", "received": "350.00"}
		pr_comb.submit()
		pr_comb.reload()

		self.assertEqual(pr_comb.status, "Pending Verification")
		self.assertEqual(Decimal(str(pr_comb.cash_received_amount)), Decimal("350.00"))
		self.assertEqual(Decimal(str(pr_comb.change_returned_amount)), Decimal("50.00"))

		# While Pending Verification: physical = 100 + 300 = 400, verification_reserved = 300, available = 100!
		bal_pending = get_container_balances("Collection Point", cp.name, cycle)
		self.assertEqual(bal_pending["physical_balance"], Decimal("400.00"))
		self.assertEqual(bal_pending["verification_reserved"], Decimal("300.00"))
		self.assertEqual(bal_pending["available_balance"], Decimal("100.00"))

		# Direct manual cancellation of Pending Verification receipt is blocked!
		frappe.set_user("Administrator")
		with self.assertRaisesRegex(frappe.ValidationError, "must be resolved via Payment Verification"):
			cancel_payment_receipt_with_reason(pr_comb.name, "Attempt direct cancel")

		frappe.set_user(csh)
		close_session(session, counted_closing_cash=400.0)
		closing_snapshot = frappe.db.get_value("Cash Session", session, "closing_snapshot_json")

		# Rejection after closing releases the reserve without touching the cash count.
		frappe.set_user(mgr)
		rej_res = reject_payment_verification(pr_comb.payment_verification, "Bank transfer reference invalid")
		self.assertEqual(rej_res["status"], "Rejected")
		self.assertEqual(rej_res["receipt_status"], "Cancelled")
		self.assertTrue(rej_res["generated_credit_entry"])
		self.assertEqual(frappe.db.get_value("Cash Session", session, "closing_snapshot_json"), closing_snapshot)

		# Check balances: physical stays 400.00 (no double income, no fictitious refund), verification_reserved = 0.00, available = 400.00!
		bal_after = get_container_balances("Collection Point", cp.name, cycle)
		self.assertEqual(bal_after["physical_balance"], Decimal("400.00"))
		self.assertEqual(bal_after["verification_reserved"], Decimal("0.00"))
		self.assertEqual(bal_after["custodial_reserved"], Decimal("0.00"))
		self.assertEqual(bal_after["available_balance"], Decimal("400.00"))

		# DLE is Unpaid & unreserved; c1 has 300.00 Available Credit traceable to pr_comb & pv!
		dle_row = frappe.db.get_value(
			"Debt Ledger Entry", dle, ["status", "outstanding_amount", "is_reserved"], as_dict=True
		)
		self.assertEqual(dle_row.status, "Unpaid")
		self.assertEqual(Decimal(str(dle_row.outstanding_amount)), Decimal("500.00"))
		self.assertEqual(cint(dle_row.is_reserved), 0)
		self.assertEqual(get_contract_available_credit_balance(stack["c1"].name), Decimal("300.00"))

		ale = frappe.get_doc("Advance Ledger Entry", rej_res["generated_credit_entry"])
		self.assertEqual(ale.balance_type, AVAILABLE_CREDIT)
		self.assertEqual(ale.movement_type, "Combined Payment Rejection Credit")
		self.assertEqual(ale.reference_doctype, "Payment Verification")
		self.assertEqual(ale.reference_name, pr_comb.payment_verification)
		self.assertEqual(ale.origin_payment_receipt, pr_comb.name)

		# Contract c1 is now free to settle the 500.00 DLE using the 300.00 Available Credit + 200.00 Cash!
		frappe.set_user(csh)
		open_cash_session(cp.name, counted_opening_cash=400.0)
		pr_followup = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": stack["c1"].name,
				"payment_date": today(),
				"mode_of_payment": "Cash",
				"payment_items": [{"debt_ledger_entry": dle, "amount": 500.0}],
			}
		).insert()
		pr_followup.__dict__["__cash_confirmation"] = {"required": "200.00", "received": "200.00"}
		pr_followup.submit()
		self.assertEqual(pr_followup.status, "Paid")
		self.assertEqual(Decimal(str(pr_followup.available_credit_applied)), Decimal("300.00"))
		self.assertEqual(Decimal(str(pr_followup.net_cash_retained)), Decimal("200.00"))
		self.assertEqual(get_container_balances("Collection Point", cp.name, cycle)["physical_balance"], Decimal("600.00"))

	def test_05_historical_cancellations_custody_advance_operations_and_treasury_disabled_autonomy(self):
		mgr = self._create_user("mgr5", ["Treasury Manager", "Collections Manager"])
		csh = self._create_user("csh5", ["Collections User"])
		frappe.get_doc({"doctype": "Collection User", "user": csh, "enabled": 1}).insert()
		cp = frappe.get_doc({"doctype": "Collection Point", "point_name": f"Win5 {self.tag}", "access_mode": "Open Access", "enabled": 1}).insert()
		bank = frappe.get_doc(
			{"doctype": "Treasury Account", "account_name": f"Bank5 {self.tag}", "account_type": "Bank", "bank_name": "BAC", "enabled": 1}
		).insert()

		cycle = self._enable_treasury()
		self._open_balance("Collection Point", cp.name, 100.0)
		self._open_balance("Treasury Account", bank.name, 500.0)

		stack = self._make_full_service_stack(price=150.0, late_daily=0.0)
		_mb1, dle1 = self._emit_monthly_bill(stack["c1"].name, 2026, 1)
		_mb2, dle2 = self._emit_monthly_bill(stack["c2"].name, 2026, 1)

		frappe.set_user(csh)
		s_hist = open_cash_session(cp.name, counted_opening_cash=100.0)["name"]
		pr1 = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": stack["c1"].name,
				"payment_date": today(),
				"mode_of_payment": "Cash",
				"payment_items": [{"debt_ledger_entry": dle1, "amount": 150.0}],
			}
		).insert()
		pr1.submit()
		pr2 = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": stack["c2"].name,
				"payment_date": today(),
				"mode_of_payment": "Cash",
				"payment_items": [{"debt_ledger_entry": dle2, "amount": 150.0}],
			}
		).insert()
		pr2.submit()

		# Close historical Cash Session (expected 100 + 150 + 150 = 400)!
		close_session(s_hist, counted_closing_cash=400.0)
		snap_closed = frappe.db.get_value("Cash Session", s_hist, "closing_snapshot_json")

		# Direct Payment Receipt Adjustment on a closed Cash Session remains prohibited!
		frappe.set_user(mgr)
		with self.assertRaisesRegex(frappe.ValidationError, "Closed"):
			frappe.get_doc(
				{
					"doctype": "Payment Receipt Adjustment",
					"payment_receipt": pr1.name,
					"discrepancy_cause": "Subscriber Cash Delivery Difference",
					"actual_delivered_amount": 100.0,
					"reason": "Blocked on closed session",
				}
			).insert()

		# Historical cancellation Modality A (Effective Refund from Bank without touching closed Cash Session s_hist):
		cancel_payment_receipt_with_reason(
			pr1.name,
			"Historical cancellation refunded via bank transfer",
			cancellation_fund_treatment="Effective Refund",
			container_type="Treasury Account",
			container_name=bank.name,
		)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle1, "status"), "Unpaid")
		self.assertEqual(get_container_balances("Treasury Account", bank.name, cycle)["available_balance"], Decimal("350.00"))
		self.assertEqual(frappe.db.get_value("Cash Session", s_hist, "closing_snapshot_json"), snap_closed)

		# Historical cancellation Modality B (Retain in Custody on Collection Point -> Reapply 100 + Refund 50):
		cancel_payment_receipt_with_reason(
			pr2.name,
			"Misapplied payment retained in custody",
			cancellation_fund_treatment="Retain in Custody",
			container_type="Collection Point",
			container_name=cp.name,
		)
		self.assertEqual(Decimal(str(frappe.db.get_value("Payment Receipt", pr2.name, "custodial_remaining_amount"))), Decimal("150.00"))
		self.assertEqual(get_container_balances("Collection Point", cp.name, cycle)["custodial_reserved"], Decimal("150.00"))

		# Reapply 100.00 to c1 and disburse remaining 50.00 via Custodial Refund!
		frappe.set_user(csh)
		s_today = open_cash_session(cp.name, counted_opening_cash=400.0)["name"]
		pr_reapp = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": stack["c1"].name,
				"payment_date": today(),
				"mode_of_payment": "Combined",
				"payment_methods": [
					{"payment_method": "Custodial Reapplication", "amount": 100.0, "custodial_source_receipt": pr2.name},
					{"payment_method": "Cash", "amount": 50.0},
				],
				"payment_items": [{"debt_ledger_entry": dle1, "amount": 150.0}],
			}
		).insert()
		pr_reapp.submit()
		self.assertEqual(pr_reapp.status, "Paid")
		self.assertEqual(Decimal(str(frappe.db.get_value("Payment Receipt", pr2.name, "custodial_remaining_amount"))), Decimal("50.00"))

		# A non-custodian manager cannot disburse physical cash out of csh's open drawer!
		frappe.set_user(mgr)
		with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
			refund_custodial_receipt_balance(pr2.name, amount=50.0, refund_reason="Unauthorized drawer access", operation_id=str(uuid.uuid4()))

		# Custodian csh closes shift (400 + 50 new cash = 450); supervisor opens own shift to disburse 50 cash custodial refund!
		frappe.set_user(csh)
		close_session(s_today, counted_closing_cash=450.0)
		frappe.set_user("Administrator")
		frappe.get_doc({"doctype": "Collection User", "user": mgr, "enabled": 1}).insert()
		frappe.set_user(mgr)
		s_mgr = open_cash_session(cp.name, counted_opening_cash=450.0)["name"]
		ref_cust = refund_custodial_receipt_balance(pr2.name, amount=50.0, refund_reason="Return remaining custody cash", operation_id=str(uuid.uuid4()))
		self.assertEqual(Decimal(str(ref_cust["custodial_remaining_amount"])), Decimal("0.00"))
		self.assertEqual(get_container_balances("Collection Point", cp.name, cycle)["custodial_reserved"], Decimal("0.00"))
		# Physical cash in CP: 450 - 50 (custodial refund) = 400.00!
		self.assertEqual(get_container_balances("Collection Point", cp.name, cycle)["physical_balance"], Decimal("400.00"))

		# Advance Operation: Conversion, Transfer, Renunciation produce 0 TLEs; Refund posts Subscriber Advance Refund (-M) & Reversal (+M)!
		frappe.set_user("Administrator")
		record_advance_credit(
			stack["c1"].name,
			200.0,
			movement_type="Receipt Deposit",
			reference_doctype="Payment Receipt",
			reference_name=pr_reapp.name,
			reason="Seed monthly advance for Advance Operation tests",
		)
		tle_count_before_adv = frappe.db.count("Treasury Ledger Entry")

		frappe.set_user(mgr)
		for op_type, amt, extra in (
			("Conversion", 60.0, {"source_balance_type": "Monthly Advance"}),
			("Transfer", 40.0, {"destination_contract": stack["c2"].name}),
			("Renunciation", 20.0, {"source_balance_type": "Monthly Advance"}),
		):
			ao = frappe.get_doc(
				{
					"doctype": "Advance Operation",
					"service_contract": stack["c1"].name,
					"operation_type": op_type,
					"amount": amt,
					"authorization_reference": f"AUTH-{op_type}",
					"reason": f"Test {op_type}",
					**extra,
				}
			).insert()
			ao.submit()
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), tle_count_before_adv)

		ao_ref = frappe.get_doc(
			{
				"doctype": "Advance Operation",
				"service_contract": stack["c1"].name,
				"operation_type": "Refund",
				"source_balance_type": "Both Balances",
				"amount": 50.0,
				"refund_mode": "Bank Transfer",
				"funding_source_type": "Treasury Account",
				"funding_source_name": bank.name,
				"treasury_reference": "REF-BNK-50",
				"authorization_reference": "AUTH-REFUND",
				"reason": "Subscriber requested refund",
			}
		).insert()
		ao_ref.submit()
		self.assertTrue(ao_ref.treasury_ledger_entry)
		self.assertEqual(get_container_balances("Treasury Account", bank.name, cycle)["available_balance"], Decimal("300.00"))

		ao_ref.cancel()
		self.assertEqual(get_container_balances("Treasury Account", bank.name, cycle)["available_balance"], Decimal("350.00"))

		# Close active session, disable Treasury, and verify Collections verification autonomy when enable_treasury == 0!
		frappe.set_user(mgr)
		close_session(s_mgr, counted_closing_cash=400.0)
		ts = frappe.get_single("Treasury Settings")
		ts.enable_treasury = 0
		ts.status_change_reason = "Test Collections autonomy"
		ts.save()

		cs_doc = frappe.get_single("Collections Settings")
		cs_doc.enable_payment_verification = 1
		cs_doc.save(ignore_permissions=True)

		tle_total_off = frappe.db.count("Treasury Ledger Entry")
		pr_off = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": stack["c2"].name,
				"payment_date": today(),
				"mode_of_payment": "Bank Transfer",
				"reference_no": "OFF-TRF-1",
				"payment_items": [{"debt_ledger_entry": dle2, "amount": 150.0}],
			}
		).insert()
		pr_off.submit()
		self.assertEqual(pr_off.status, "Pending Verification")
		approve_payment_verification(pr_off.payment_verification)
		self.assertEqual(frappe.db.get_value("Payment Receipt", pr_off.name, "status"), "Paid")
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), tle_total_off)

	def test_corrective_daily_collection_historical_cash_bank_credit_and_change(self):
		from qota.collections.report.daily_collection.daily_collection import execute

		stack = self._make_full_service_stack(price=150, late_daily=0)
		cs = frappe.get_single("Collections Settings")
		cs.enable_change_calculation = 1
		cs.save()
		contracts = [stack[key].name for key in ("c1", "c2")]
		debts = [
			self._emit_monthly_bill(contracts[0], 2026, 1)[1],
			self._emit_monthly_bill(contracts[1], 2026, 1)[1],
			self._emit_monthly_bill(contracts[1], 2026, 2)[1],
		]
		bank = frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": contracts[0], "payment_date": today(),
			"mode_of_payment": "Bank Transfer", "reference_no": f"BANK-{self.tag}",
			"payment_items": [{"debt_ledger_entry": debts[0], "amount": 150}],
		}).insert().submit()
		cash = frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": contracts[1], "payment_date": today(),
			"payment_items": [{"debt_ledger_entry": debts[1], "amount": 150}],
		}).insert()
		cash.__dict__["__cash_confirmation"] = {"required": "150", "received": "200"}
		cash.submit()
		frappe.get_doc({
			"doctype": "Payment Receipt Adjustment", "payment_receipt": cash.name,
			"discrepancy_cause": "Subscriber Cash Delivery Difference", "actual_delivered_amount": 300,
			"reason": "Credit for documented overpayment",
		}).insert().submit()
		credit = frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": contracts[1], "payment_date": today(),
			"payment_items": [{"debt_ledger_entry": debts[2], "amount": 150}],
		}).insert().submit()
		legacy = frappe.get_doc({
			"doctype": "Payment Receipt", "name": f"LEGACY-{self.tag}", "service_contract": contracts[1],
			"payment_date": today(), "mode_of_payment": "Cash", "docstatus": 1,
			"status": "Paid", "total_to_pay": 25,
		})
		legacy.db_insert()

		self.assertEqual([bank.cash_session, cash.cash_session, credit.cash_session], [None, None, None])
		self.assertEqual([bank.net_cash_retained, cash.net_cash_retained, credit.net_cash_retained], [0, 150, 0])
		_, records, _, chart, summary = execute({"from_date": today(), "to_date": today()})
		by_name = {row["name"]: row for row in records}
		self.assertEqual(by_name[bank.name]["non_cash_received"], 150)
		self.assertEqual(by_name[cash.name]["change_returned"], 50)
		self.assertEqual(by_name[credit.name]["available_credit_applied"], 150)
		self.assertEqual(by_name[legacy.name]["net_cash_received"], 25)
		self.assertEqual(chart["data"]["datasets"][0]["values"], [175, 150, 150])
		self.assertEqual({row["label"]: row["value"] for row in summary}["Total Economic Settled"], 475)
		self.assertEqual([row["name"] for row in execute({"mode_of_payment": "Available Credit"})[1]], [credit.name])

	def test_corrective_custody_cash_reporting_and_verification_permissions(self):
		from frappe.client import get
		from frappe.permissions import setup_custom_perms

		from qota.collections.doctype.payment_verification.payment_verification import get_payment_verification_details
		from qota.collections.report.daily_collection.daily_collection import execute

		cashier = self._create_user("cashier", ["Collections User"])
		frappe.get_doc({"doctype": "Collection User", "user": cashier, "enabled": 1}).insert()
		point = frappe.get_doc({
			"doctype": "Collection Point", "point_name": f"Corrections {self.tag}",
			"access_mode": "Open Access", "enabled": 1,
		}).insert()
		banks = [
			frappe.get_doc({
				"doctype": "Treasury Account", "account_name": f"Bank {index} {self.tag}",
				"account_type": "Bank", "bank_name": "BAC", "enabled": 1,
			}).insert().name
			for index in range(2)
		]
		role = frappe.get_doc({"doctype": "Role", "role_name": f"Verifier {self.tag}", "desk_access": 1}).insert().name
		for doctype in ("Payment Verification", "Payment Receipt", "Collection Point", "Treasury Account"):
			setup_custom_perms(doctype)
			frappe.get_doc({
				"doctype": "Custom DocPerm", "parent": doctype, "role": role,
				"permlevel": 0, "read": 1, "write": int(doctype == "Payment Verification"),
			}).insert()
		frappe.clear_cache()
		fully_authorized = self._create_user("full-verifier", [role])
		restricted = [self._create_user("restricted-verifier", [role]) for _ in banks]
		for user, bank in zip(restricted, banks, strict=True):
			self._restrict_user(user, "Treasury Account", bank)
		cycle = self._enable_treasury()
		self._open_balance("Collection Point", point.name, 0)
		for bank in banks:
			self._open_balance("Treasury Account", bank, 150)

		stack = self._make_full_service_stack(price=150, late_daily=0)
		contracts = [stack[key].name for key in ("c1", "c2")]
		debts = [self._emit_monthly_bill(name, 2026, 1)[1] for name in contracts]

		def new_receipt(index, lines=None):
			return frappe.get_doc({
				"doctype": "Payment Receipt", "service_contract": contracts[index],
				"payment_date": today(), "mode_of_payment": "Combined" if lines else "Cash",
				"payment_methods": lines or [],
				"payment_items": [{"debt_ledger_entry": debts[index], "amount": 150}],
			})

		frappe.set_user(cashier)
		open_cash_session(point.name, counted_opening_cash=0)
		source = new_receipt(0).insert().submit()
		frappe.set_user("Administrator")
		cancel_payment_receipt_with_reason(
			source.name, "Custody test", "Retain in Custody", "Treasury Account", banks[1],
		)
		lines = [
			{"payment_method": "Bank Transfer", "amount": 60, "reference_no": f"Mix {self.tag}",
			 "destination_account": banks[0]},
			{"payment_method": "Custodial Reapplication", "amount": 90, "custodial_source_receipt": source.name},
		]
		restriction = self._restrict_user(cashier, "Treasury Account", banks[0])
		frappe.set_user(cashier)
		with self.assertRaises(frappe.PermissionError):
			new_receipt(1, lines).insert()
		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value("Payment Receipt", source.name, "custodial_remaining_amount"), 150)
		frappe.delete_doc("User Permission", restriction.name)
		frappe.clear_cache(user=cashier)
		frappe.set_user(cashier)
		mixed = new_receipt(1, lines).insert().submit()
		frappe.set_user(fully_authorized)
		self.assertEqual(len(get_payment_verification_details(mixed.payment_verification)["non_cash_lines"]), 1)
		approve_payment_verification(mixed.payment_verification)
		frappe.set_user("Administrator")
		mixed.reload()
		self.assertEqual((mixed.net_cash_retained, mixed.cash_received_amount, mixed.total_settled), (0, 0, 150))
		self.assertEqual(get_container_balances("Collection Point", point.name, cycle)["physical_balance"], 150)
		self.assertEqual(get_container_balances("Treasury Account", banks[0], cycle)["physical_balance"], 210)
		self.assertEqual(get_container_balances("Treasury Account", banks[1], cycle)["custodial_reserved"], 60)
		_, rows, _, chart, summaries = execute({"from_date": today(), "to_date": today()})
		row = next(row for row in rows if row["name"] == mixed.name)
		self.assertEqual(tuple(row[f] for f in ("total_settled", "non_cash_received", "custodial_reapplied", "net_cash_received")),
			(150, 60, 90, 0))
		self.assertEqual(dict(zip(chart["data"]["labels"], chart["data"]["datasets"][0]["values"])),
			{"Non-Cash Payments": 60, "Custodial Reapplication": 90})
		self.assertEqual(next(s["value"] for s in summaries if s["label"] == "Net Cash Received"), 0)
		with self.assertRaisesRegex(frappe.ValidationError, "No adjustment is needed"):
			frappe.get_doc({
				"doctype": "Payment Receipt Adjustment", "payment_receipt": mixed.name,
				"discrepancy_cause": "Subscriber Cash Delivery Difference", "actual_delivered_amount": 0,
				"reason": "The receipt had no cash tender",
			}).insert()

		for decision in ("reject", "approve"):
			frappe.set_user(cashier)
			multi = new_receipt(0, [
				{"payment_method": "Bank Transfer", "amount": 75, "reference_no": f"{decision}-{idx}-{self.tag}",
				 "destination_account": bank}
				for idx, bank in enumerate(banks)
			]).insert().submit()
			verification = multi.payment_verification
			before = frappe.db.count("Treasury Ledger Entry")
			for actor in restricted:
				frappe.set_user(actor)
				for action in (
					lambda: get_payment_verification_details(verification),
					lambda: approve_payment_verification(verification),
					lambda: reject_payment_verification(verification, "Test denied reversal"),
				):
					with self.assertRaises(frappe.PermissionError):
						action()
				document = get("Payment Verification", verification)
				self.assertFalse(document.get("non_cash_breakdown_json"))
				self.assertFalse(document.get("reference_summary"))
			frappe.set_user("Administrator")
			self.assertEqual(frappe.db.count("Treasury Ledger Entry"), before)
			self.assertEqual(frappe.db.get_value("Payment Verification", verification, "status"), "Pending")
			frappe.set_user(fully_authorized)
			self.assertEqual(len(get_payment_verification_details(verification)["non_cash_lines"]), 2)
			if decision == "reject":
				self.assertEqual(reject_payment_verification(verification, "Authorized rejection")["status"], "Rejected")
			else:
				self.assertEqual(approve_payment_verification(verification)["status"], "Approved")

	def test_06_direct_income_expense_private_attachments_and_stale_snapshot(self):
		mgr = self._create_user("mgr6", ["Treasury Manager"])
		bank = frappe.get_doc(
			{"doctype": "Treasury Account", "account_name": f"Bank6 {self.tag}", "account_type": "Bank", "bank_name": "Ficohsa", "enabled": 1}
		).insert()
		cp = frappe.get_doc({"doctype": "Collection Point", "point_name": f"CP6 {self.tag}", "access_mode": "Open Access", "enabled": 1}).insert()
		inc_cat = frappe.get_doc({"doctype": "Income Category", "category_name": f"Grant {self.tag}", "is_active": 1}).insert()
		exp_cat = frappe.get_doc({"doctype": "Expense Category", "category_name": f"Pipes {self.tag}", "is_active": 1}).insert()
		ben = frappe.get_doc(
			{"doctype": "Treasury Beneficiary", "beneficiary_name": f"Municipal Fund {self.tag}", "beneficiary_type": "Legal Entity", "enabled": 1}
		).insert()

		cycle = self._enable_treasury()
		self._open_balance("Treasury Account", bank.name, 0.0)
		self._open_balance("Collection Point", cp.name, 100.0)

		# Private attachment validation: reject public URL and forged image magic bytes; accept valid private PDF!
		import io
		from pypdf import PdfWriter

		pdf_buf = io.BytesIO()
		pdf_writer = PdfWriter()
		pdf_writer.add_blank_page(width=72, height=72)
		pdf_writer.write(pdf_buf)
		other_pdf_buf = io.BytesIO()
		other_pdf_writer = PdfWriter()
		other_pdf_writer.add_blank_page(width=73, height=72)
		other_pdf_writer.write(other_pdf_buf)
		other_private_file = self._make_private_file("another_document.pdf", other_pdf_buf.getvalue())
		frappe.set_user(mgr)
		bad_pdf_url = self._make_private_file("fake.png", b"NOT_A_PNG_HEADER")
		good_pdf_url = self._make_private_file("grant.pdf", pdf_buf.getvalue())

		from qota.common.files import validate_private_supporting_attachment

		with self.assertRaises(frappe.PermissionError):
			validate_private_supporting_attachment(other_private_file)
		with self.assertRaisesRegex(frappe.ValidationError, "private file"):
			frappe.get_doc(
				{
					"doctype": "Income Receipt",
					"posting_date": today(),
					"income_category": inc_cat.name,
					"treasury_beneficiary": ben.name,
					"treasury_account": bank.name,
					"payment_method": "Bank Transfer",
					"reference_no": "GR-100",
					"amount": 500.0,
					"description": "Public attachment test",
					"supporting_attachment": "/files/public_leak.pdf",
				}
			).insert()

		with self.assertRaisesRegex(frappe.ValidationError, "does not match its declared file format"):
			frappe.get_doc(
				{
					"doctype": "Income Receipt",
					"posting_date": today(),
					"income_category": inc_cat.name,
					"treasury_beneficiary": ben.name,
					"treasury_account": bank.name,
					"payment_method": "Bank Transfer",
					"reference_no": "GR-100",
					"amount": 500.0,
					"description": "Forged magic bytes test",
					"supporting_attachment": bad_pdf_url,
				}
			).insert()

		inc = frappe.get_doc(
			{
				"doctype": "Income Receipt",
				"posting_date": today(),
				"income_category": inc_cat.name,
				"treasury_beneficiary": ben.name,
				"treasury_account": bank.name,
				"payment_method": "Bank Transfer",
				"reference_no": "GR-100",
				"amount": 500.0,
				"description": "Municipal water infrastructure grant",
				"supporting_attachment": good_pdf_url,
			}
		).insert()
		inc.submit()
		self.assertTrue(inc.name.startswith("IRC-"))
		self.assertIn(inc.name, frappe.get_print("Income Receipt", inc.name, print_format="Income Receipt"))
		self.assertEqual(get_container_balances("Treasury Account", bank.name, cycle)["available_balance"], Decimal("500.00"))

		# Direct Expense strictly rejects Collection Point at both schema Link level and Treasury Ledger level!
		with self.assertRaises(frappe.LinkValidationError):
			frappe.get_doc(
				{
					"doctype": "Expense Receipt",
					"posting_date": today(),
					"expense_category": exp_cat.name,
					"treasury_beneficiary": ben.name,
					"funding_source_type": "Treasury Account",
					"treasury_account": cp.name,
					"payment_method": "Cash",
					"amount": 50.0,
					"description": "Illegal CP direct expense",
				}
			).insert()
		from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import record_treasury_movement

		with self.assertRaisesRegex(frappe.ValidationError, "Collection Point"):
			record_treasury_movement(
				enablement_cycle=cycle,
				container_type="Collection Point",
				container_name=cp.name,
				movement_category="Expense",
				movement_type="Direct Expense",
				amount=50.0,
				physical_delta=-50.0,
				reference_doctype="Expense Receipt",
				reference_name="ERC-26-99999",
				idempotency_key=f"ILLEGAL-CP-EXP:{self.tag}",
			)

		exp = frappe.get_doc(
			{
				"doctype": "Expense Receipt",
				"posting_date": today(),
				"expense_category": exp_cat.name,
				"treasury_beneficiary": ben.name,
				"funding_source_type": "Treasury Account",
				"treasury_account": bank.name,
				"payment_method": "Bank Transfer",
				"reference_no": "EXP-320",
				"has_invoice": 1,
				"invoice_number": "FAC-001-99",
				"invoice_date": today(),
				"amount": 320.0,
				"description": "PVC pipes purchase",
				"supporting_attachment": good_pdf_url,
			}
		).insert()
		exp.submit()
		self.assertTrue(exp.name.startswith("ERC-"))
		self.assertIn(exp.name, frappe.get_print("Expense Receipt", exp.name, print_format="Expense Receipt"))
		self.assertEqual(get_container_balances("Treasury Account", bank.name, cycle)["available_balance"], Decimal("180.00"))

		# Income Receipt cancellation is blocked while remaining available balance (180.00) < 500.00!
		inc.cancellation_reason = "Attempt cancel after spending funds"
		with self.assertRaisesRegex(frappe.ValidationError, "available balance"):
			inc.cancel()

		# Beneficiary financial history returns both records.
		hist = get_beneficiary_financial_history(ben.name)
		self.assertEqual([r["name"] for r in hist["incomes"]], [inc.name])
		self.assertEqual([r["name"] for r in hist["expenses"]], [exp.name])

		# Stale settlement_snapshot check on Payment Receipt:
		frappe.set_user("Administrator")
		csh = self._create_user("csh6", ["Collections User"])
		frappe.get_doc({"doctype": "Collection User", "user": csh, "enabled": 1}).insert()
		stack = self._make_full_service_stack(price=100.0, late_daily=0.0)
		_mb, dle = self._emit_monthly_bill(stack["c1"].name, 2026, 1)

		frappe.set_user(csh)
		open_cash_session(cp.name, counted_opening_cash=100.0)
		draft_pr = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": stack["c1"].name,
				"payment_date": today(),
				"mode_of_payment": "Cash",
				"payment_items": [{"debt_ledger_entry": dle, "amount": 100.0}],
			}
		).insert()
		self.assertIn('"digest":', draft_pr.settlement_snapshot)

		# Simulate an external waiver changing DLE before submit -> stale snapshot must block submit!
		frappe.set_user("Administrator")
		from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import apply_dle_settlement

		apply_dle_settlement(dle, waived_delta=10.0)
		frappe.set_user(csh)
		with self.assertRaises(frappe.ValidationError):
			draft_pr.submit()


if __name__ == "__main__":
	connect_disposable_site()
	try:
		unittest.main()
	finally:
		frappe.destroy()

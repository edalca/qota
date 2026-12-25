# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Database integration tests for Collections + Treasury sessions, verification, credits, refunds, income, and expenses."""

from __future__ import annotations

from calendar import month_name, monthrange
from contextlib import ExitStack
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
import os
import json
import unittest
from unittest.mock import patch
import uuid

import frappe
from frappe.model.document import Document
from frappe.defaults import set_global_default
from frappe.utils import add_days, cint, today

from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import (
	AVAILABLE_CREDIT,
	get_contract_available_credit_balance,
	get_contract_cash_refundable_breakdown,
	record_advance_credit,
)
from qota.collections.doctype.bank_deposit.bank_deposit import (
	confirm_bank_deposit,
	create_bank_deposit,
	get_deposit_application_totals,
	reject_bank_deposit,
	submit_bank_deposit,
)
from qota.collections.doctype.payment_receipt.payment_receipt import (
	accredit_historical_bank_receipt,
	cancel_payment_receipt_with_reason,
)
from qota.common.dates import local_now, local_today
from qota.billing.doctype.billing_settings.billing_settings import get_institutional_currency
from qota.roles import DEFAULT_ROLES, ensure_default_roles
from qota.service_management.doctype.service_contract.service_contract import (
	evaluate_contract_closure,
)
from qota.service_management.doctype.service_charge_type.service_charge_type import ensure_native_charge_types
from qota.service_management.doctype.service_status_cycle.service_status_cycle import (
	evaluate_service_suspension_eligibility,
)
from qota.service_management.service_policy_weekdays import WEEKDAY_NAMES
from qota.treasury.doctype.cash_session.cash_session import (
	close_session,
	get_operator_cash_session_status,
	open_cash_session,
)
from qota.treasury.doctype.cash_session_exceptional_closure.cash_session_exceptional_closure import (
	close_session_exceptionally,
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
		self.reason = frappe.get_doc({
			"doctype": "Suspension Reason", "reason_name": f"Request {self.tag}", "enabled": 1,
		}).insert().name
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
				**(
					{"cutoff_date": today(), "cutoff_reference": f"CUT-{self.tag}"}
					if target_type == "Bank Account"
					else {}
				),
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

		ensure_native_charge_types()
		late_charge_type = frappe.db.get_value("Service Charge Type", {"surcharge_mode": "Automatic Late Payment"}, "name")
		self.assertTrue(late_charge_type)
		st = frappe.get_doc(
			{
				"doctype": "Service Type",
				"service_name": f"ST-{self.tag}-{uuid.uuid4().hex[:3]}",
				"policy_effective_from": "2026-01-01",
				"allowed_billing_modalities": "Both",
				"incomplete_period_policy": "Full Charge",
				"is_suspendable": 1,
				"allow_suspension_for_arrears": 1,
				"min_overdue_monthly_count": 1,
				"min_suspension_notice_days": 0,
				"allowed_reasons": [{"administrative_reason": self.reason}],
				"allows_fines": 1,
				"requires_technical_cut": 0,
				"enable_late_payment_charges": int(late_daily > 0),
				"late_payment_grace_days": 0,
				"late_payment_max_days": 10 if late_daily else 0,
				"late_payment_calculation_method": "Daily Fixed Amount" if late_daily else None,
				"late_payment_charge_type": late_charge_type if late_daily else None,
				"allowed_suspension_weekdays": [{"weekday": w} for w in WEEKDAY_NAMES],
				"allowed_reconnection_weekdays": [{"weekday": w} for w in WEEKDAY_NAMES],
			}
		).insert(ignore_permissions=True)

		cat = frappe.get_doc(
			{
				"doctype": "Service Category",
				"service_name": f"CAT-{self.tag}-{uuid.uuid4().hex[:3]}",
				"members": [{"service_type": st.name, "billing_basis": "Flat Rate"}],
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
			frappe.get_doc({
				"doctype": "Service Charge Rate",
				"charge_type": late_charge_type,
				"scope": "Service Type",
				"service_type": st.name,
				"calculation_mode": "Daily Fixed Amount",
				"amount": late_daily,
				"effective_from": "2026-01-01",
			}).insert().submit()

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
			{
				"doctype": "Service Contract", "subscriber": sub.name, "premises": prem1.name,
				"service_category": cat.name,
				"start_date": "2026-01-01",
			}
		).insert().submit()
		cs1 = frappe.get_doc("Contract Service", {"service_contract": c1.name, "service_type": st.name})

		c2 = frappe.get_doc(
			{
				"doctype": "Service Contract", "subscriber": sub.name, "premises": prem2.name,
				"service_category": cat.name,
				"start_date": "2026-01-01",
			}
		).insert().submit()
		cs2 = frappe.get_doc("Contract Service", {"service_contract": c2.name, "service_type": st.name})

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
		def new_expense(state):
			return frappe.get_doc({
				"doctype": "Expense Receipt",
				"__islocal": 1,
				"workflow_state": state,
				"posting_date": today(),
				"expense_category": cat.name,
				"treasury_beneficiary": ben.name,
				"funding_source_type": "Treasury Account",
				"treasury_account": acc_allowed.name,
				"payment_method": "Cash",
				"amount": 120.0,
				"description": "Pump maintenance parts",
			})

		with self.assertRaises(frappe.PermissionError):
			new_expense("Approved").save()
		with self.assertRaises(frappe.PermissionError):
			new_expense("Pending Board Review").insert()
		exp = new_expense("Draft").save()
		exp.description = "Replacement pump parts"
		exp.save()
		exp.workflow_state = "Approved"
		with self.assertRaises(frappe.PermissionError):
			exp.save()
		exp.reload()
		self.assertEqual(exp.docstatus, 0)
		self.assertEqual(frappe.db.count("Treasury Ledger Entry", {"container_name": acc_allowed.name}), tle_before)

		# Transition to intermediate Workflow state 'Pending Board Review' (docstatus=0) -> STILL 0 new TLEs!
		from qota.treasury.doctype.expense_receipt.expense_receipt import apply_expense_receipt_workflow as apply_workflow

		with self.assertRaises(frappe.PermissionError):
			exp.submit()
		exp.reload()
		self.assertEqual(exp.docstatus, 0)
		exp = apply_workflow(exp, "Send for Review")
		self.assertEqual(exp.docstatus, 0)
		self.assertEqual(exp.workflow_state, "Pending Board Review")
		self.assertEqual(frappe.db.count("Treasury Ledger Entry", {"container_name": acc_allowed.name}), tle_before)

		# Transition to 'Approved' (docstatus=1) -> posts Direct Expense (-120.00)!
		exp = apply_workflow(exp, "Approve Expense")
		self.assertEqual(exp.docstatus, 1)
		self.assertEqual(exp.status, "Submitted")
		self.assertEqual(frappe.db.count("Treasury Ledger Entry", {"reference_name": exp.name}), 1)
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
			"mode_of_payment": "Cash",
			"payment_items": [{"debt_ledger_entry": dle, "amount": 100.0}],
		}
		with self.assertRaisesRegex(frappe.ValidationError, "No Open Cash Session"):
			frappe.get_doc(receipt_values).insert()

		s1_res = open_cash_session(cp.name, counted_opening_cash=100.0)
		s1_name = s1_res["name"]
		st_valid = get_operator_cash_session_status()
		self.assertEqual(st_valid["state"], "open_valid")
		draft = frappe.get_doc(receipt_values).insert()
		draft.remarks = "DAILY-2"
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
		self.assertEqual(draft.reload().remarks, "DAILY-2")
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
			{"doctype": "Bank Account", "account_name": f"Bank3 {self.tag}", "bank_name": "BCH", "account_number": f"B3-{self.tag}", "enabled": 1}
		).insert()
		pos = frappe.get_doc(
			{"doctype": "POS Terminal", "terminal_name": f"POS3 {self.tag}", "terminal_identifier": f"T3-{self.tag}", "bank_account": bank.name, "enabled": 1}
		).insert()

		cycle = self._enable_treasury()
		self._open_balance("Collection Point", cp.name, 20.0)
		self._open_balance("Bank Account", bank.name, 0.0)

		cs = frappe.get_single("Collections Settings")
		cs.enable_change_calculation = 1
		cs.save(ignore_permissions=True)

		stack = self._make_full_service_stack(price=100.0, late_daily=5.0)
		mb1, dle1 = self._emit_monthly_bill(stack["c1"].name, 2026, 1, due_date="2026-02-10")
		_mb2_c2, dle_c2 = self._emit_monthly_bill(stack["c2"].name, 2026, 1, due_date="2026-02-10")
		_mb_feb_c1, dle_feb_c1 = self._emit_monthly_bill(stack["c1"].name, 2026, 2, due_date="2026-03-10")
		_mb_feb_c2, dle_feb_c2 = self._emit_monthly_bill(stack["c2"].name, 2026, 2, due_date="2026-03-10")

		frappe.set_user(csh)
		sess_name = open_cash_session(cp.name, counted_opening_cash=20.0)["name"]

		# 1. Cash with change calculation: posts only net cash retained.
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

		# 2. Confirmed Bank Deposit (Procedure B) applied on Payment Receipt (0 TLE at receipt submit!)
		frappe.set_user(mgr)
		bd = create_bank_deposit(
			bank_account=bank.name,
			deposit_date=today(),
			amount=200.0,
			reference_no=f"DEP-9001-{self.tag}",
			request_id=f"bd3-c-{self.tag}",
		)
		submit_bank_deposit(bd["name"], confirm_directly=0, request_id=f"bd3-s-{self.tag}")
		confirm_bank_deposit(
			bd["name"],
			same_day_cutoff_classification="After Cutoff",
			cutoff_determination_note="Verified after opening cutoff",
			request_id=f"bd3-cf-{self.tag}",
		)
		self.assertEqual(get_container_balances("Bank Account", bank.name, cycle)["available_balance"], Decimal("200.00"))
		tle_before_dep_pr = frappe.db.count("Treasury Ledger Entry")

		frappe.set_user(csh)
		pr_dep = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": stack["c1"].name,
				"payment_date": "2026-02-09 14:30:00",
				"edit_posting_date": 1,
				"mode_of_payment": "Bank Deposit",
				"bank_deposit": bd["name"],
				"payment_items": [{"debt_ledger_entry": dle1, "amount": 100.0}],
			}
		).insert()
		pr_dep.submit()
		self.assertEqual(pr_dep.status, "Paid")
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), tle_before_dep_pr)
		self.assertEqual(Decimal(str(frappe.db.get_value("Bank Deposit", bd["name"], "available_balance"))), Decimal("100.00"))
		self.assertEqual(get_container_balances("Collection Point", cp.name, cycle)["physical_balance"], Decimal("120.00"))

		# 3. Card payment via POS Terminal -> immediate Paid, 0 TLE at sale!
		pr_card = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": stack["c2"].name,
				"payment_date": "2026-03-05 11:00:00",
				"mode_of_payment": "Card",
				"pos_terminal": pos.name,
				"pos_reference": f"AUTH-7788-{self.tag}",
				"payment_items": [{"debt_ledger_entry": dle_feb_c2, "amount": 100.0}],
			}
		).insert()
		pr_card.submit()
		self.assertEqual(pr_card.status, "Paid")
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), tle_before_dep_pr)

		# 4. Close Cash Session & verify Bank Deposit remains reusable in next session without touching closed session
		close_res = close_session(sess_name, counted_closing_cash=120.0)
		self.assertEqual(close_res["status"], "Closed")
		closed_snap_before = frappe.db.get_value("Cash Session", sess_name, "closing_snapshot_json")

		open_cash_session(cp.name, counted_opening_cash=120.0)
		pr_dep2 = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": stack["c1"].name,
				"payment_date": "2026-03-06 10:00:00",
				"mode_of_payment": "Bank Deposit",
				"bank_deposit": bd["name"],
				"payment_items": [{"debt_ledger_entry": dle_feb_c1, "amount": 100.0}],
			}
		).insert().submit()
		self.assertEqual(pr_dep2.status, "Paid")
		self.assertEqual(Decimal(str(frappe.db.get_value("Bank Deposit", bd["name"], "available_balance"))), Decimal("0.00"))
		self.assertEqual(frappe.db.get_value("Cash Session", sess_name, "closing_snapshot_json"), closed_snap_before)

		# Duplicate Bank Deposit reference on same Bank Account is blocked!
		frappe.set_user(mgr)
		bd_dup = create_bank_deposit(
			bank_account=bank.name,
			deposit_date=today(),
			amount=50.0,
			reference_no=f" dep-9001-{self.tag} ",
			request_id=f"bd3-dup-{self.tag}",
		)
		with self.assertRaises(frappe.ValidationError):
			submit_bank_deposit(bd_dup["name"], confirm_directly=0, request_id=f"bd3-dups-{self.tag}")

	def test_shared_deposit_restores_only_the_original_application(self):
		bank = frappe.get_doc({
			"doctype": "Bank Account", "account_name": f"Shared {self.tag}",
			"bank_name": "BCH", "account_number": f"SHARED-{self.tag}", "enabled": 1,
		}).insert()
		deposit = create_bank_deposit(
			bank_account=bank.name, deposit_date=today(), reference_no=f"SHARED-{self.tag}",
			amount=100, request_id=f"create-{self.tag}",
		)["name"]
		submit_bank_deposit(deposit, confirm_directly=True, request_id=f"submit-{self.tag}")
		stack = self._make_full_service_stack(price=40, late_daily=0)
		receipts = []
		for contract in ("c1", "c2"):
			name = stack[contract].name
			_, obligation = self._emit_monthly_bill(name, 2026, 1)
			receipts.append(frappe.get_doc({
				"doctype": "Payment Receipt", "service_contract": name, "payment_date": today(),
				"mode_of_payment": "Bank Deposit", "bank_deposit": deposit,
				"payment_items": [{"debt_ledger_entry": obligation, "amount": 40}],
			}).insert().submit())

		first, second = receipts
		original_second = frappe.get_doc("Payment Receipt", second.name).as_dict()
		before = get_deposit_application_totals(deposit)
		self.assertEqual((before.available_balance, before.applied_amount, before.active_applications), (20, 80, 80))
		with self.assertRaises(frappe.PermissionError):
			first.db_set("bank_deposit_amount", 80)
		self.assertEqual(get_deposit_application_totals(deposit), before)

		args = dict(request_id=f"cancel-{self.tag}", expected_modified=str(first.modified))
		result = cancel_payment_receipt_with_reason(first.name, "Duplicate payment", **args)
		self.assertEqual(cancel_payment_receipt_with_reason(first.name, "Duplicate payment", **args), result)
		with self.assertRaises(frappe.ValidationError):
			cancel_payment_receipt_with_reason(first.name, "Different request content", **args)
		after = get_deposit_application_totals(deposit)
		self.assertEqual((after.available_balance, after.applied_amount, after.active_applications), (60, 40, 40))
		self.assertEqual(after.amount, after.available_balance + after.applied_amount + after.refunded_amount)
		from qota.collections.doctype.bank_deposit.bank_deposit import issue_deposit_mutation_claim

		first.reload()
		with self.assertRaises(frappe.PermissionError):
			issue_deposit_mutation_claim(
				owner=first, source_doctype=first.doctype, source_name=first.name, action="RESTORE",
				mutation_key=first.deposit_reversal_key, bank_account=first.bank_account,
				bank_deposit=deposit, amount=Decimal("40"),
			)
		self.assertEqual(get_deposit_application_totals(deposit), after)
		self.assertEqual(frappe.get_doc("Payment Receipt", second.name).as_dict(), original_second)

	def test_historical_accreditation_requires_cutover_and_verified_funds(self):
		bank = frappe.get_doc({
			"doctype": "Bank Account", "account_name": f"Historical evidence {self.tag}",
			"bank_name": "BCH", "account_number": f"ACCREDIT-{self.tag}", "enabled": 1,
		}).insert()
		stack = self._make_full_service_stack(price=40, late_daily=0)
		contract = stack["c1"].name
		_, obligation = self._emit_monthly_bill(contract, 2026, 1)
		current = frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": contract, "payment_date": today(),
			"mode_of_payment": "Cash", "payment_items": [{"debt_ledger_entry": obligation, "amount": 40}],
		}).insert().submit()
		from pypdf import PdfWriter

		proof = BytesIO()
		pdf = PdfWriter()
		pdf.add_blank_page(width=100, height=100)
		pdf.write(proof)
		attachment = self._make_private_file(f"historical-{self.tag}.pdf", proof.getvalue())
		cutoff = "2026-11-01 00:00:00"
		set_global_default("qota_historical_receipt_cutoff", cutoff)
		historical = frappe.get_doc({
			"doctype": "Payment Receipt", "name": f"LEGACY-ACCREDIT-{self.tag}",
			"service_contract": contract, "docstatus": 1, "status": "Paid", "payment_date": "2026-10-23",
			"total_to_pay": 40, "is_historical_migrated": 1, "legacy_mode_of_payment": "Check",
			"non_cash_portion_total": 40,
		})
		historical.legacy_origin_evidence = json.dumps({
			"receipt": historical.name, "contract": contract, "docstatus": 1, "cutoff": cutoff,
			"formalized_at": "2026-10-23 12:00:00", "mode": "Check", "amount": "40.00",
		})
		Document.db_insert(historical)
		historical.reload()
		values = {
			"bank_account": bank.name, "accreditation_date": "2026-10-28",
			"bank_reference": f"CLEARED-{self.tag}", "amount": 40, "attachment": attachment,
			"verification_note": "Reviewed the cleared check and confirmed receipt of the full amount.",
			"request_id": f"accredit-{self.tag}",
		}
		with self.assertRaises(frappe.ValidationError):
			accredit_historical_bank_receipt(current.name, expected_modified=str(current.modified), **values)
		with self.assertRaises(frappe.ValidationError):
			cancel_payment_receipt_with_reason(
				historical.name, "Refund requested", historical_bank_disposition="Convert to Available Credit",
				request_id=f"unverified-{self.tag}",
			)
		values["expected_modified"] = str(historical.modified)
		result = accredit_historical_bank_receipt(historical.name, **values)
		self.assertEqual(accredit_historical_bank_receipt(historical.name, **values), result)
		cancel_payment_receipt_with_reason(
			historical.name, "Subscriber requested credit", historical_bank_disposition="Convert to Available Credit",
			request_id=f"historic-cancel-{self.tag}", expected_modified=result["modified"],
		)
		self.assertEqual(get_contract_available_credit_balance(contract), Decimal("40.00"))
		self.assertEqual(frappe.db.get_value("Payment Receipt", current.name, "docstatus"), 1)
		self.assertEqual(frappe.db.count("Bank Deposit", {"bank_account": bank.name}), 0)

		cycle = self._enable_treasury()
		self._open_balance("Bank Account", bank.name, 100)
		refunded = frappe.copy_doc(historical)
		refunded.name = f"LEGACY-BANK-REFUND-{self.tag}"
		refunded.docstatus = 1
		origin = json.loads(historical.legacy_origin_evidence)
		origin["receipt"] = refunded.name
		refunded.legacy_origin_evidence = json.dumps(origin)
		Document.db_insert(refunded)
		refunded.reload()
		proof = accredit_historical_bank_receipt(
			refunded.name,
			**{**values, "bank_reference": f"CLEARED-REFUND-{self.tag}",
			   "expected_modified": str(refunded.modified), "request_id": f"accredit-refund-{self.tag}"},
		)
		cancel_payment_receipt_with_reason(
			refunded.name, "Documented refund of the cleared check", request_id=f"bank-refund-{self.tag}",
			expected_modified=proof["modified"], historical_bank_disposition="Bank Refund",
			refund_bank_account=bank.name, historical_refund_reference=f"REFUND-{self.tag}",
			historical_refund_date=today(), historical_refund_attachment=attachment,
			historical_same_day_cutoff_classification="After Cutoff",
			historical_cutoff_determination_note="The refund followed the confirmed opening balance.",
		)
		self.assertEqual(get_container_balances("Bank Account", bank.name, cycle)["available_balance"], 60)
		self.assertEqual(frappe.db.count("Treasury Ledger Entry", {
			"reference_name": refunded.name, "movement_type": "Historical Bank Receipt Refund",
		}), 1)
		self.assertEqual(frappe.db.count("Bank Deposit", {"bank_account": bank.name}), 0)

	def test_card_credit_remains_restricted_after_transfer_without_treasury(self):
		bank = frappe.get_doc({
			"doctype": "Bank Account", "account_name": f"Card credit {self.tag}",
			"bank_name": "BCH", "account_number": f"CARD-{self.tag}", "enabled": 1,
		}).insert()
		terminal = frappe.get_doc({
			"doctype": "POS Terminal", "terminal_name": f"Card {self.tag}",
			"terminal_identifier": f"POS-{self.tag}", "bank_account": bank.name, "enabled": 1,
		}).insert()
		stack = self._make_full_service_stack(price=40, late_daily=0)
		source, destination = stack["c1"].name, stack["c2"].name
		_, obligation = self._emit_monthly_bill(source, 2026, 1)
		receipt = frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": source, "payment_date": today(),
			"mode_of_payment": "Card", "pos_terminal": terminal.name, "card_amount": 40,
			"pos_reference": f"CHARGE-{self.tag}",
			"payment_items": [{"debt_ledger_entry": obligation, "amount": 40}],
		}).insert().submit()
		before = frappe.db.count("Treasury Ledger Entry")
		with self.assertRaises(frappe.PermissionError):
			receipt.cancel()
		cancel_payment_receipt_with_reason(
			receipt.name, "Convert the card payment to credit", request_id=f"card-credit-{self.tag}",
			card_cancellation_disposition="Convert to Available Credit",
		)
		frappe.get_doc({
			"doctype": "Advance Operation", "operation_type": "Transfer", "service_contract": source,
			"destination_contract": destination, "amount": 40, "reason": "Transfer restricted balance",
			"authorization_reference": f"TRANSFER-{self.tag}",
		}).insert().submit()
		self.assertEqual(get_contract_available_credit_balance(destination), 40)
		self.assertEqual(get_contract_cash_refundable_breakdown(destination)[AVAILABLE_CREDIT], 0)
		with self.assertRaisesRegex(frappe.ValidationError, "cash-refundable"):
			frappe.get_doc({
				"doctype": "Advance Operation", "operation_type": "Refund", "service_contract": destination,
				"amount": 40, "refund_mode": "Cash", "reason": "Cash refund requested",
				"authorization_reference": f"REFUND-{self.tag}",
			}).insert()
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), before)

	def test_card_down_payment_preserves_origin_through_refinancing_reversal(self):
		bank = frappe.get_doc({
			"doctype": "Bank Account", "account_name": f"Refinancing card {self.tag}",
			"bank_name": "BCH", "account_number": f"REF-CARD-{self.tag}", "enabled": 1,
		}).insert()
		terminal = frappe.get_doc({
			"doctype": "POS Terminal", "terminal_name": f"Refinancing terminal {self.tag}",
			"terminal_identifier": f"POS-REF-{self.tag}", "bank_account": bank.name, "enabled": 1,
		}).insert()
		settings = frappe.get_single("Collections Settings")
		settings.require_down_payment = 1
		settings.minimum_down_payment_percentage = 25
		settings.down_payment_validity_days = 5
		settings.save()
		contract = self._make_full_service_stack(price=40, late_daily=0)["c1"].name
		_, debt = self._emit_monthly_bill(contract, 2026, 1)
		refinancing = frappe.get_doc({
			"doctype": "Debt Refinancing", "service_contract": contract, "posting_date": today(),
			"start_payment_date": add_days(today(), 30), "installments": 2, "down_payment": 20,
			"settled_debts": [{"debt_ledger_entry": debt}],
		}).insert().submit()
		receipt = frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": contract, "payment_date": today(),
			"mode_of_payment": "Card", "pos_terminal": terminal.name, "card_amount": 20,
			"pos_reference": f"REF-DP-{self.tag}", "debt_refinancing": refinancing.name,
			"refinancing_operation_type": "Down Payment Formalization", "refinancing_operation_amount": 20,
		}).insert().submit()
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "restricted_settled_amount"), 20)
		cancel_payment_receipt_with_reason(
			receipt.name, "Reverse the card down payment", request_id=f"reverse-card-dp-{self.tag}",
			card_cancellation_disposition="Convert to Available Credit",
		)
		self.assertEqual(
			frappe.db.get_value("Debt Ledger Entry", debt, ["outstanding_amount", "restricted_settled_amount"]),
			(40, 0),
		)
		self.assertEqual(get_contract_available_credit_balance(contract), 20)
		self.assertEqual(get_contract_cash_refundable_breakdown(contract)[AVAILABLE_CREDIT], 0)


	def test_04_cash_and_card_cancellation_converts_credit_with_restriction_and_credit_application(self):
		mgr = self._create_user("mgr4", ["Treasury Manager", "Collections Manager"])
		csh = self._create_user("csh4", ["Collections User"])
		frappe.get_doc({"doctype": "Collection User", "user": csh, "enabled": 1}).insert()
		cp = frappe.get_doc({"doctype": "Collection Point", "point_name": f"Win4 {self.tag}", "access_mode": "Open Access", "enabled": 1}).insert()
		bank = frappe.get_doc(
			{"doctype": "Bank Account", "account_name": f"Bank4 {self.tag}", "bank_name": "BCH", "account_number": f"B4-{self.tag}", "enabled": 1}
		).insert()
		pos = frappe.get_doc(
			{"doctype": "POS Terminal", "terminal_name": f"POS4 {self.tag}", "terminal_identifier": f"T4-{self.tag}", "bank_account": bank.name, "enabled": 1}
		).insert()

		cycle = self._enable_treasury()
		self._open_balance("Collection Point", cp.name, 100.0)

		cs = frappe.get_single("Collections Settings")
		cs.enable_change_calculation = 1
		cs.save(ignore_permissions=True)

		stack = self._make_full_service_stack(price=500.0, late_daily=0.0)
		_mb, dle = self._emit_monthly_bill(stack["c1"].name, 2026, 1)

		frappe.set_user(csh)
		session = open_cash_session(cp.name, counted_opening_cash=100.0)["name"]

		# Cash and Card: 300 net cash (350 tendered, 50 change) + 200 Card = 500
		pr_comb = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": stack["c1"].name,
				"payment_date": today(),
				"mode_of_payment": "Cash and Card",
				"pos_terminal": pos.name,
				"card_amount": 200.0,
				"pos_reference": f"POS-COMB-{self.tag}",
				"payment_items": [{"debt_ledger_entry": dle, "amount": 500.0}],
			}
		).insert()
		pr_comb.__dict__["__cash_confirmation"] = {"required": "300.00", "received": "350.00"}
		pr_comb.submit()
		pr_comb.reload()

		self.assertEqual(pr_comb.status, "Paid")
		self.assertEqual(Decimal(str(pr_comb.cash_received_amount)), Decimal("350.00"))
		self.assertEqual(Decimal(str(pr_comb.change_returned_amount)), Decimal("50.00"))
		self.assertEqual(get_container_balances("Collection Point", cp.name, cycle)["physical_balance"], Decimal("400.00"))

		close_session(session, counted_closing_cash=400.0)
		closing_snapshot = frappe.db.get_value("Cash Session", session, "closing_snapshot_json")

		# Cancel converting both Cash (300 unrestricted) and Card (200 restricted) to Available Credit (0 TLE!)
		frappe.set_user(mgr)
		tle_before_cancel = frappe.db.count("Treasury Ledger Entry")
		cancel_payment_receipt_with_reason(
			pr_comb.name,
			"Subscriber requested credit conversion", request_id=frappe.generate_hash(length=24),
			cash_cancellation_disposition="Convert to Available Credit",
			card_cancellation_disposition="Convert to Available Credit",
		)
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), tle_before_cancel)

		self.assertEqual(frappe.db.get_value("Cash Session", session, "closing_snapshot_json"), closing_snapshot)
		self.assertEqual(get_contract_available_credit_balance(stack["c1"].name), Decimal("500.00"))

		# Re-settle full 500 using Available Credit -> cashless Credit Application (0 external money, 0 TLE)!
		frappe.set_user(csh)
		open_cash_session(cp.name, counted_opening_cash=400.0)
		pr_credit = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": stack["c1"].name,
				"payment_date": today(),
				"payment_items": [{"debt_ledger_entry": dle, "amount": 500.0}],
			}
		).insert().submit()
		self.assertEqual(pr_credit.status, "Paid")
		self.assertEqual(pr_credit.receipt_operation_type, "Credit Application")
		self.assertEqual(pr_credit.mode_of_payment or "", "")
		self.assertEqual(Decimal(str(pr_credit.available_credit_applied)), Decimal("500.00"))
		self.assertEqual(Decimal(str(pr_credit.net_cash_retained)), Decimal("0.00"))
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), tle_before_cancel)

		frappe.set_user(mgr)
		cancel_payment_receipt_with_reason(
			pr_credit.name, "Restore consumed credit lots", request_id=f"restore-credit-{self.tag}",
		)
		self.assertEqual(get_contract_available_credit_balance(stack["c1"].name), 500)
		self.assertEqual(get_contract_cash_refundable_breakdown(stack["c1"].name)[AVAILABLE_CREDIT], 300)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle, "outstanding_amount"), 500)
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), tle_before_cancel)


	def test_05_historical_cancellations_deposit_restoration_advance_operations_and_autonomy(self):
		mgr = self._create_user("mgr5", ["Treasury Manager", "Collections Manager"])
		csh = self._create_user("csh5", ["Collections User"])
		frappe.get_doc({"doctype": "Collection User", "user": csh, "enabled": 1}).insert()
		cp = frappe.get_doc({"doctype": "Collection Point", "point_name": f"Win5 {self.tag}", "access_mode": "Open Access", "enabled": 1}).insert()
		main_cash = frappe.get_doc(
			{"doctype": "Treasury Account", "account_name": f"Main5 {self.tag}", "account_type": "Main Cash", "enabled": 1}
		).insert()
		bank = frappe.get_doc(
			{"doctype": "Bank Account", "account_name": f"Bank5 {self.tag}", "bank_name": "BAC", "account_number": f"B5-{self.tag}", "enabled": 1}
		).insert()

		cycle = self._enable_treasury()
		self._open_balance("Collection Point", cp.name, 100.0)
		self._open_balance("Treasury Account", main_cash.name, 500.0)
		self._open_balance("Bank Account", bank.name, 500.0)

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
		).insert().submit()

		close_session(s_hist, counted_closing_cash=250.0)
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

		# Cash Refund from Treasury Account (Main Cash) without touching closed Cash Session s_hist!
		cancel_payment_receipt_with_reason(
			pr1.name,
			"Historical cash cancellation refunded from Main Cash", request_id=frappe.generate_hash(length=24),
			cash_cancellation_disposition="Cash Refund",
			refund_source_type="Treasury Account",
			refund_source_name=main_cash.name,
		)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle1, "status"), "Unpaid")
		self.assertEqual(get_container_balances("Treasury Account", main_cash.name, cycle)["available_balance"], Decimal("350.00"))
		self.assertEqual(frappe.db.get_value("Cash Session", s_hist, "closing_snapshot_json"), snap_closed)

		# Advance Operation: Conversion, Transfer, Renunciation produce 0 TLEs; Refund from Main Cash posts TLE & reverses!
		frappe.set_user("Administrator")
		record_advance_credit(
			stack["c1"].name,
			200.0,
			movement_type="Receipt Deposit",
			reference_doctype="Payment Receipt",
			reference_name=pr1.name,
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
				"refund_mode": "Cash",
				"funding_source_type": "Treasury Account",
				"funding_source_name": main_cash.name,
				"treasury_reference": "REF-MC-50",
				"authorization_reference": "AUTH-REFUND",
				"reason": "Subscriber requested refund",
			}
		).insert()
		ao_ref.submit()
		self.assertTrue(ao_ref.treasury_ledger_entry)
		self.assertEqual(get_container_balances("Treasury Account", main_cash.name, cycle)["available_balance"], Decimal("300.00"))

		ao_ref.cancel()
		self.assertEqual(get_container_balances("Treasury Account", main_cash.name, cycle)["available_balance"], Decimal("350.00"))

		# Disable Treasury -> Bank Deposit + Payment Receipt continue operating autonomously with 0 TLE!
		ts = frappe.get_single("Treasury Settings")
		ts.enable_treasury = 0
		ts.status_change_reason = "Test Collections autonomy"
		ts.save()

		tle_total_off = frappe.db.count("Treasury Ledger Entry")
		bd_off = create_bank_deposit(
			bank_account=bank.name,
			deposit_date=today(),
			amount=150.0,
			reference_no=f"OFF-BD-{self.tag}",
			request_id=f"bdoff-c-{self.tag}",
		)
		submit_bank_deposit(bd_off["name"], confirm_directly=1, request_id=f"bdoff-s-{self.tag}")
		pr_off = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": stack["c2"].name,
				"payment_date": today(),
				"mode_of_payment": "Bank Deposit",
				"bank_deposit": bd_off["name"],
				"payment_items": [{"debt_ledger_entry": dle2, "amount": 150.0}],
			}
		).insert().submit()
		self.assertEqual(pr_off.status, "Paid")
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), tle_total_off)

	def test_corrective_daily_collection_historical_cash_bank_credit_and_change(self):
		from qota.collections.report.daily_collection.daily_collection import execute

		stack = self._make_full_service_stack(price=150, late_daily=0)
		cs = frappe.get_single("Collections Settings")
		cs.enable_change_calculation = 1
		cs.save()
		ba = frappe.get_doc({
			"doctype": "Bank Account", "account_name": f"DailyBA {self.tag}",
			"bank_name": "BCH", "account_number": f"DBA-{self.tag}", "enabled": 1,
		}).insert()
		bd = create_bank_deposit(
			bank_account=ba.name, deposit_date=today(), amount=150,
			reference_no=f"DAILY-BD-{self.tag}", request_id=f"dbd-c-{self.tag}",
		)
		submit_bank_deposit(bd["name"], confirm_directly=1, request_id=f"dbd-s-{self.tag}")
		contracts = [stack[key].name for key in ("c1", "c2")]
		debts = [
			self._emit_monthly_bill(contracts[0], 2026, 1)[1],
			self._emit_monthly_bill(contracts[1], 2026, 1)[1],
			self._emit_monthly_bill(contracts[1], 2026, 2)[1],
		]
		bank = frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": contracts[0], "payment_date": today(),
			"mode_of_payment": "Bank Deposit", "bank_deposit": bd["name"],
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
		Document.db_insert(legacy)

		self.assertEqual([bank.cash_session, cash.cash_session, credit.cash_session], [None, None, None])
		self.assertEqual([bank.net_cash_retained, cash.net_cash_retained, credit.net_cash_retained], [0, 150, 0])
		self.assertEqual(credit.receipt_operation_type, "Credit Application")
		_, records, _, chart, summary = execute({"from_date": today(), "to_date": today()})
		by_name = {row["name"]: row for row in records}
		self.assertEqual(by_name[bank.name]["bank_deposit_received"], 150)
		self.assertEqual(by_name[cash.name]["change_returned"], 50)
		self.assertEqual(by_name[credit.name]["available_credit_applied"], 150)
		self.assertEqual(by_name[credit.name]["external_collection"], 0)
		self.assertEqual(by_name[legacy.name]["net_cash_received"], 25)
		self.assertEqual({row["label"]: row["value"] for row in summary}["Total Economic Settled"], 475)
		self.assertEqual([row["name"] for row in execute({"mode_of_payment": "Credit Application"})[1]], [credit.name])

	def test_corrective_bank_account_permissions_and_deposit_scoping(self):
		cashier = self._create_user("cashier", ["Collections User"])
		verifier = self._create_user("verifier", ["Collections Manager"])
		frappe.get_doc({"doctype": "Collection User", "user": cashier, "enabled": 1}).insert()
		point = frappe.get_doc({
			"doctype": "Collection Point", "point_name": f"Corrections {self.tag}",
			"access_mode": "Open Access", "enabled": 1,
		}).insert()
		banks = [
			frappe.get_doc({
				"doctype": "Bank Account", "account_name": f"Bank {index} {self.tag}",
				"bank_name": "BAC", "account_number": f"PERM-{index}-{self.tag}", "enabled": 1,
			}).insert().name
			for index in range(2)
		]
		self._restrict_user(verifier, "Bank Account", banks[0])
		self._restrict_user(cashier, "Bank Account", banks[0])
		cycle = self._enable_treasury()
		self._open_balance("Collection Point", point.name, 0)
		for bank in banks:
			self._open_balance("Bank Account", bank, 0)

		bd_allowed = create_bank_deposit(
			bank_account=banks[0], deposit_date=today(), amount=150,
			reference_no=f"PERM-OK-{self.tag}", request_id=f"pbd0-c-{self.tag}",
		)
		submit_bank_deposit(bd_allowed["name"], confirm_directly=0, request_id=f"pbd0-s-{self.tag}")
		bd_blocked = create_bank_deposit(
			bank_account=banks[1], deposit_date=today(), amount=150,
			reference_no=f"PERM-NO-{self.tag}", request_id=f"pbd1-c-{self.tag}",
		)
		submit_bank_deposit(bd_blocked["name"], confirm_directly=0, request_id=f"pbd1-s-{self.tag}")

		frappe.set_user(verifier)
		confirm_bank_deposit(
			bd_allowed["name"],
			same_day_cutoff_classification="After Cutoff",
			cutoff_determination_note="Authorized bank account",
			request_id=f"pbd0-cf-{self.tag}",
		)
		with self.assertRaises(frappe.PermissionError):
			confirm_bank_deposit(
				bd_blocked["name"],
				same_day_cutoff_classification="After Cutoff",
				cutoff_determination_note="Unauthorized bank account",
				request_id=f"pbd1-cf-{self.tag}",
			)
		with self.assertRaises(frappe.PermissionError):
			reject_bank_deposit(bd_blocked["name"], "Unauthorized reject", request_id=f"pbd1-rj-{self.tag}")

		frappe.set_user("Administrator")
		confirm_bank_deposit(
			bd_blocked["name"],
			same_day_cutoff_classification="After Cutoff",
			cutoff_determination_note="Admin confirmed",
			request_id=f"pbd1-cf-adm-{self.tag}",
		)
		stack = self._make_full_service_stack(price=150, late_daily=0)
		debt = self._emit_monthly_bill(stack["c1"].name, 2026, 1)[1]
		frappe.set_user(cashier)
		open_cash_session(point.name, counted_opening_cash=0)
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc({
				"doctype": "Payment Receipt", "service_contract": stack["c1"].name,
				"payment_date": today(), "mode_of_payment": "Bank Deposit",
				"bank_deposit": bd_blocked["name"],
				"payment_items": [{"debt_ledger_entry": debt, "amount": 150}],
			}).insert()
		pr_ok = frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": stack["c1"].name,
			"payment_date": today(), "mode_of_payment": "Bank Deposit",
			"bank_deposit": bd_allowed["name"],
			"payment_items": [{"debt_ledger_entry": debt, "amount": 150}],
		}).insert().submit()
		self.assertEqual(pr_ok.status, "Paid")
		self.assertEqual(get_container_balances("Bank Account", banks[0], cycle)["available_balance"], Decimal("150.00"))

	def test_06_direct_income_expense_private_attachments_and_stale_snapshot(self):
		mgr = self._create_user("mgr6", ["Treasury Manager"])
		bank = frappe.get_doc(
			{"doctype": "Bank Account", "account_name": f"Bank6 {self.tag}", "bank_name": "Ficohsa", "account_number": f"B6-{self.tag}", "enabled": 1}
		).insert()
		cp = frappe.get_doc({"doctype": "Collection Point", "point_name": f"CP6 {self.tag}", "access_mode": "Open Access", "enabled": 1}).insert()
		inc_cat = frappe.get_doc({"doctype": "Income Category", "category_name": f"Grant {self.tag}", "is_active": 1}).insert()
		exp_cat = frappe.get_doc({"doctype": "Expense Category", "category_name": f"Pipes {self.tag}", "is_active": 1}).insert()
		ben = frappe.get_doc(
			{"doctype": "Treasury Beneficiary", "beneficiary_name": f"Municipal Fund {self.tag}", "beneficiary_type": "Legal Entity", "enabled": 1}
		).insert()

		cycle = self._enable_treasury()
		self._open_balance("Bank Account", bank.name, 0.0)
		self._open_balance("Collection Point", cp.name, 100.0)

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
					"destination_type": "Bank Account",
					"bank_account": bank.name,
					"payment_method": "Bank Transfer",
					"reference_no": "GR-100",
					"amount": 500.0,
					"description": "Public attachment test",
					"same_day_cutoff_classification": "After Cutoff",
					"cutoff_determination_note": "After opening cutoff",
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
					"destination_type": "Bank Account",
					"bank_account": bank.name,
					"payment_method": "Bank Transfer",
					"reference_no": "GR-100",
					"amount": 500.0,
					"description": "Forged magic bytes test",
					"same_day_cutoff_classification": "After Cutoff",
					"cutoff_determination_note": "After opening cutoff",
					"supporting_attachment": bad_pdf_url,
				}
			).insert()

		inc = frappe.get_doc(
			{
				"doctype": "Income Receipt",
				"posting_date": today(),
				"income_category": inc_cat.name,
				"treasury_beneficiary": ben.name,
				"destination_type": "Bank Account",
				"bank_account": bank.name,
				"payment_method": "Bank Transfer",
				"reference_no": "GR-100",
				"amount": 500.0,
				"description": "Municipal water infrastructure grant",
				"same_day_cutoff_classification": "After Cutoff",
				"cutoff_determination_note": "After opening cutoff",
				"supporting_attachment": good_pdf_url,
			}
		).insert()
		inc.submit()
		self.assertTrue(inc.name.startswith("IRC-"))
		self.assertIn(inc.name, frappe.get_print("Income Receipt", inc.name, print_format="Income Receipt"))
		self.assertEqual(get_container_balances("Bank Account", bank.name, cycle)["available_balance"], Decimal("500.00"))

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
				"funding_source_type": "Bank Account",
				"bank_account": bank.name,
				"payment_method": "Bank Transfer",
				"reference_no": "EXP-320",
				"has_invoice": 1,
				"invoice_number": "FAC-001-99",
				"invoice_date": today(),
				"amount": 320.0,
				"description": "PVC pipes purchase",
				"same_day_cutoff_classification": "After Cutoff",
				"cutoff_determination_note": "After opening cutoff",
				"supporting_attachment": good_pdf_url,
			}
		).insert()
		exp.submit()
		self.assertTrue(exp.name.startswith("ERC-"))
		self.assertIn(exp.name, frappe.get_print("Expense Receipt", exp.name, print_format="Expense Receipt"))
		self.assertEqual(get_container_balances("Bank Account", bank.name, cycle)["available_balance"], Decimal("180.00"))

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

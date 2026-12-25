# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Permanent product tests for DocType business ownership, transactional capabilities,
financial idempotency, historical protection, causal debt coordination, bank opening
cutoffs, and permission-scoped batch projections.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import json
import secrets
import unittest
from unittest.mock import patch

import frappe
from frappe.utils import add_days, cint

from qota.billing.doctype.billing_cycle.billing_cycle import get_contiguous_cycle_range
from qota.billing.doctype.billing_regularization.billing_regularization import (
	BILL_REPLACEMENT,
	BILLING_ADJUSTMENT,
	DEBT_WAIVER,
	PERIOD_EXCLUSION,
)
from qota.billing.doctype.meter_reading.meter_reading import get_meter_reading_defaults
from qota.billing.home import get_home as get_billing_home
from qota.collections.doctype.advance_operation.advance_operation import AdvanceOperation
from qota.collections.doctype.bank_deposit.bank_deposit import (
	cancel_bank_deposit,
	confirm_bank_deposit,
	create_bank_deposit,
	submit_bank_deposit,
)
from qota.collections.doctype.bank_deposit_refund.bank_deposit_refund import (
	REGISTRATION_ERROR_CORRECTION,
	cancel_erroneous_bank_deposit_refund,
	create_bank_deposit_refund,
	submit_bank_deposit_refund,
)
from qota.collections.doctype.payment_receipt.payment_receipt import (
	cancel_payment_receipt_with_reason,
	create_payment_receipt,
	get_cash_session_non_cash_summaries,
	get_cash_session_non_cash_totals,
	submit_payment_receipt,
)
from qota.collections.home import get_home as get_collections_home
from qota.collections.report.customer_statement.customer_statement import (
	execute as execute_customer_statement,
)
from qota.common.transactions import (
	authorized_execution_plan,
	get_active_capability,
	isolated_savepoint,
)
from qota.service_management.doctype.contract_service.contract_service import (
	preview_category_change_decisions,
)
from qota.service_management.doctype.service_contract.service_contract import (
	check_premises_occupancy,
)
from qota.service_management.home import get_home as get_service_management_home
from qota.treasury.doctype.cash_session.cash_session import close_session, open_cash_session
from qota.treasury.doctype.expense_receipt.expense_receipt import (
	apply_expense_receipt_workflow,
	cancel_expense_receipt_with_reason,
)
from qota.treasury.doctype.income_receipt.income_receipt import (
	cancel_income_receipt_with_reason,
)
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import (
	get_container_balances,
	record_bank_deposit_movement,
	record_bank_deposit_refund_movement,
	record_expense_receipt_movement,
	record_fund_advance_movement,
	record_fund_settlement_return_movement,
	record_income_receipt_movement,
	record_reconciliation_operation_movement,
	record_transfer_movement,
	record_treasury_movement,
)
from qota.treasury.doctype.treasury_transfer.treasury_transfer import (
	accept_transfer,
	cancel_pending_transfer,
	reject_transfer,
)
from qota.treasury.report.cash_session_summary.cash_session_summary import (
	execute as execute_cash_session_summary,
)
from qota.treasury.report.monitor import get_treasury_monitor


_VALID_PNG = (
	b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
	b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
	b"\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
)


class ArchitecturalOwnershipAndTransactionsDatabaseTests(unittest.TestCase):
	def setUp(self):
		from qota.tests.treasury_collections_integration_database import (
			TreasuryCollectionsIntegrationDatabaseTests,
		)

		frappe.set_user("Administrator")
		self.fx = TreasuryCollectionsIntegrationDatabaseTests()
		self.fx.setUp()
		self.tag = self.fx.tag
		self.pdf_url = self.fx._make_private_file("support.png", _VALID_PNG)

	def tearDown(self):
		frappe.set_user("Administrator")
		self.fx._cleanup()
		frappe.db.rollback()

	def _open_bank_balance(self, bank_name: str, amount: float, cutoff_date: str):
		ob = frappe.get_doc(
			{
				"doctype": "Treasury Opening Balance",
				"posting_date": frappe.utils.today(),
				"target_type": "Bank Account",
				"target_name": bank_name,
				"opening_amount": amount,
				"justification": "Synthetic bank opening balance",
				"cutoff_date": cutoff_date,
				"cutoff_reference": f"CUT-{self.tag}-{secrets.token_hex(2)}",
			}
		)
		ob.insert(ignore_permissions=True)
		ob.submit()
		return ob

	def test_01_treasury_ledger_public_operations_reject_forged_or_unpersisted_sources(self):
		ta = frappe.get_doc(
			{
				"doctype": "Treasury Account",
				"account_name": f"MainVault {self.tag}",
				"account_type": "Main Cash",
				"enabled": 1,
			}
		).insert()
		cycle = self.fx._enable_treasury()
		self.fx._open_balance("Treasury Account", ta.name, 500)
		before_count = frappe.db.count("Treasury Ledger Entry", {"enablement_cycle": cycle})

		# Every public ledger operation must verify persisted source state under lock and reject forgery.
		probes = [
			lambda: record_transfer_movement("NONEXISTENT-TTR", "Transfer Reservation", "2026-02-10 10:00:00"),
			lambda: record_fund_advance_movement("NONEXISTENT-FADV"),
			lambda: record_fund_settlement_return_movement("NONEXISTENT-FSET"),
			lambda: record_reconciliation_operation_movement("NONEXISTENT-TRO", "NONEXISTENT-ALLOC"),
			lambda: record_expense_receipt_movement("NONEXISTENT-ERC"),
			lambda: record_income_receipt_movement("NONEXISTENT-INC"),
			lambda: record_bank_deposit_movement("NONEXISTENT-BDEP"),
			lambda: record_bank_deposit_refund_movement("NONEXISTENT-BDRF"),
			lambda: record_treasury_movement(
				enablement_cycle=cycle,
				container_type="Treasury Account",
				container_name=ta.name,
				movement_category="Income",
				movement_type="Direct Income",
				amount=Decimal("50.00"),
				physical_delta=Decimal("50.00"),
				reference_doctype="Income Receipt",
				reference_name="FORGED-INC",
				idempotency_key=f"FORGED:{self.tag}",
			),
		]
		for probe in probes:
			with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
				probe()

		# Draft Income Receipt must also be rejected before submission.
		inc_cat = frappe.get_doc(
			{"doctype": "Income Category", "category_name": f"IncCat {self.tag}", "is_active": 1}
		).insert()
		draft_inc = frappe.get_doc(
			{
				"doctype": "Income Receipt",
				"posting_date": "2026-02-10",
				"income_category": inc_cat.name,
				"destination_type": "Treasury Account",
				"treasury_account": ta.name,
				"payment_method": "Cash",
				"amount": 75,
				"description": "Draft income not yet submitted",
			}
		).insert()
		with self.assertRaises(frappe.PermissionError):
			record_income_receipt_movement(draft_inc.name)

		self.assertEqual(
			frappe.db.count("Treasury Ledger Entry", {"enablement_cycle": cycle}),
			before_count,
		)

		# Submitting and cancelling through the owning Income Receipt succeeds and conserves balances.
		draft_inc.submit()
		self.assertEqual(
			get_container_balances("Treasury Account", ta.name, cycle)["physical_balance"],
			Decimal("575.00"),
		)
		with self.assertRaises(frappe.PermissionError):
			record_treasury_movement(
				enablement_cycle=cycle, container_type="Treasury Account", container_name=ta.name,
				movement_type="Direct Income", amount=75, physical_delta=75,
				reference_doctype="Income Receipt", reference_name=draft_inc.name, idempotency_key=f"repeat-{self.tag}",
			)
		self.assertEqual(frappe.db.count("Treasury Ledger Entry", {"reference_name": draft_inc.name}), 1)
		self.assertEqual(get_container_balances("Treasury Account", ta.name, cycle)["physical_balance"], 575)
		res = cancel_income_receipt_with_reason(draft_inc.name, "Duplicate entry")
		self.assertEqual(res["status"], "Cancelled")
		replay = cancel_income_receipt_with_reason(draft_inc.name, "Duplicate entry")
		self.assertTrue(replay.get("idempotent_replay"))
		self.assertEqual(
			get_container_balances("Treasury Account", ta.name, cycle)["physical_balance"],
			Decimal("500.00"),
		)

	def test_02_cash_session_non_cash_projection_and_physical_cash_isolation(self):
		cashier = self.fx._create_user("cs-proj-cashier", ["Collections User", "Collections Manager"])
		frappe.get_doc({"doctype": "Collection User", "user": cashier, "enabled": 1}).insert()
		point = frappe.get_doc(
			{
				"doctype": "Collection Point",
				"point_name": f"FrontDesk {self.tag}",
				"access_mode": "Open Access",
				"enabled": 1,
			}
		).insert()
		bank = frappe.get_doc(
			{
				"doctype": "Bank Account",
				"account_name": f"MainBank {self.tag}",
				"bank_name": "BAC",
				"account_number": f"BA-{self.tag}",
				"enabled": 1,
			}
		).insert()
		pos = frappe.get_doc(
			{
				"doctype": "POS Terminal",
				"terminal_name": f"POS {self.tag}",
				"terminal_identifier": f"TERM-{self.tag}",
				"bank_account": bank.name,
				"enabled": 1,
			}
		).insert()
		cycle = self.fx._enable_treasury()
		self.fx._open_balance("Collection Point", point.name, 200)
		self._open_bank_balance(bank.name, 1000, cutoff_date="2026-01-01")

		stack = self.fx._make_full_service_stack(price=300, late_daily=0)
		contract = stack["c1"].name
		_mb, dle = self.fx._emit_monthly_bill(contract, 2026, 1)

		# Confirm reusable Bank Deposit of 100.00
		bd_created = create_bank_deposit(
			bank_account=bank.name,
			deposit_date=str(frappe.utils.today()),
			reference_no=f"DEP-{self.tag}",
			amount="100.00",
			confirm_directly=1,
			supporting_attachment=self.pdf_url,
			request_id=f"bd-create-{self.tag}",
		)
		submit_bank_deposit(
			bd_created["name"],
			confirm_directly=1,
			expected_modified=bd_created["modified"],
			request_id=f"bd-submit-{self.tag}",
		)

		frappe.set_user(cashier)
		opened = open_cash_session(point.name, counted_opening_cash=200)
		sname = opened["name"]

		# 1. Cash receipt: 60.00 (physical cash becomes 260.00)
		r_cash = create_payment_receipt(
			{
				"service_contract": contract,
				"payment_date": frappe.utils.today(),
				"mode_of_payment": "Cash",
				"payment_items": [{"debt_ledger_entry": dle, "amount": 60}],
			},
			request_id=f"pr-cash-c-{self.tag}",
		)
		submit_payment_receipt(
			r_cash["name"],
			expected_modified=r_cash["modified"],
			request_id=f"pr-cash-s-{self.tag}",
		)

		# 2. Bank Deposit receipt: 80.00 (non-cash = 80.00; physical cash stays 260.00)
		r_bd = create_payment_receipt(
			{
				"service_contract": contract,
				"payment_date": frappe.utils.today(),
				"mode_of_payment": "Bank Deposit",
				"bank_deposit": bd_created["name"],
				"payment_items": [{"debt_ledger_entry": dle, "amount": 80}],
			},
			request_id=f"pr-bd-c-{self.tag}",
		)
		submit_payment_receipt(
			r_bd["name"],
			expected_modified=r_bd["modified"],
			request_id=f"pr-bd-s-{self.tag}",
		)

		# 3. Two Card receipts: 50.00 and 40.00, then cancel the 40.00 receipt into Available Credit,
		#    then apply that 40.00 Available Credit in full (zero external tender).
		r_card1 = create_payment_receipt(
			{
				"service_contract": contract,
				"payment_date": frappe.utils.today(),
				"mode_of_payment": "Card",
				"pos_terminal": pos.name,
				"pos_reference": f"AUTH1-{self.tag}",
				"payment_items": [{"debt_ledger_entry": dle, "amount": 50}],
			},
			request_id=f"pr-card1-c-{self.tag}",
		)
		submit_payment_receipt(
			r_card1["name"],
			expected_modified=r_card1["modified"],
			request_id=f"pr-card1-s-{self.tag}",
		)

		r_card2 = create_payment_receipt(
			{
				"service_contract": contract,
				"payment_date": frappe.utils.today(),
				"mode_of_payment": "Card",
				"pos_terminal": pos.name,
				"pos_reference": f"AUTH2-{self.tag}",
				"payment_items": [{"debt_ledger_entry": dle, "amount": 40}],
			},
			request_id=f"pr-card2-c-{self.tag}",
		)
		sub_card2 = submit_payment_receipt(
			r_card2["name"],
			expected_modified=r_card2["modified"],
			request_id=f"pr-card2-s-{self.tag}",
		)

		# Card cancellation prohibits Cash Refund and creates restricted Available Credit lot.
		with self.assertRaises(frappe.ValidationError):
			cancel_payment_receipt_with_reason(
				r_card2["name"],
				cancellation_reason="Attempted cash refund on card",
				card_cancellation_disposition="Cash Refund",
				expected_modified=sub_card2["modified"],
				request_id=f"pr-card2-bad-{self.tag}",
			)

		cancel_payment_receipt_with_reason(
			r_card2["name"],
			cancellation_reason="Customer converted card payment to credit",
			card_cancellation_disposition="Convert to Available Credit",
			expected_modified=sub_card2["modified"],
			request_id=f"pr-card2-x-{self.tag}",
		)

		# Full credit application (40.00 credit applied -> 0 external tender, 0 new TLEs)
		tle_before_credit = frappe.db.count("Treasury Ledger Entry", {"enablement_cycle": cycle})
		r_cred = create_payment_receipt(
			{
				"service_contract": contract,
				"payment_date": frappe.utils.today(),
				"requested_available_credit": 40,
				"payment_items": [{"debt_ledger_entry": dle, "amount": 40}],
			},
			request_id=f"pr-cred-c-{self.tag}",
		)
		sub_cred = submit_payment_receipt(
			r_cred["name"],
			expected_modified=r_cred["modified"],
			request_id=f"pr-cred-s-{self.tag}",
		)
		self.assertEqual(sub_cred["receipt_operation_type"], "Credit Application")
		self.assertEqual(
			frappe.db.count("Treasury Ledger Entry", {"enablement_cycle": cycle}),
			tle_before_credit,
		)

		# Close session: physical expected cash MUST be strictly 200 + 60 = 260.00;
		# non-cash informational summary MUST be strictly 80 (Bank Deposit) + 50 (Card) = 130.00.
		closed = close_session(sname, counted_closing_cash=260)
		self.assertEqual(Decimal(str(closed["expected_closing_cash"])), Decimal("260.00"))
		self.assertEqual(Decimal(str(closed["closing_difference"])), Decimal("0.00"))

		frappe.set_user("Administrator")
		cs_doc = frappe.get_doc("Cash Session", sname)
		snap = json.loads(cs_doc.closing_snapshot_json)
		self.assertEqual(
			Decimal(snap["informational_non_cash_summary"]["total_amount"]),
			Decimal("130.00"),
		)
		self.assertEqual(
			snap["informational_non_cash_summary"]["by_method"],
			[
				{"payment_method": "Bank Deposit", "amount": "80.00"},
				{"payment_method": "Card", "amount": "50.00"},
			],
		)
		summaries = get_cash_session_non_cash_summaries(
			{sname: cs_doc}, {sname: Decimal("0.01")}, {bank.name}
		)
		self.assertEqual(summaries[sname]["total_amount"], Decimal("130.00"))
		self.assertEqual(
			get_cash_session_non_cash_totals({sname: cs_doc}, {sname: Decimal("0.01")}, {bank.name})[sname],
			Decimal("130.00"),
		)

	def test_03_synthetic_bank_opening_cutoff_matrix_and_cycle_transition(self):
		bank = frappe.get_doc(
			{
				"doctype": "Bank Account",
				"account_name": f"CutoffBank {self.tag}",
				"bank_name": "Atlantida",
				"account_number": f"CUT-{self.tag}",
				"enabled": 1,
			}
		).insert()
		cycle1 = self.fx._enable_treasury()
		cutoff = str(add_days(frappe.utils.today(), -2))
		before_cutoff = str(add_days(frappe.utils.today(), -3))
		after_cutoff = str(add_days(frappe.utils.today(), -1))
		self._open_bank_balance(bank.name, 1000, cutoff_date=cutoff)

		stack = self.fx._make_full_service_stack(price=200, late_daily=0)
		contract = stack["c1"].name
		_mb, dle = self.fx._emit_monthly_bill(contract, 2026, 1)

		# 1. Pre-cutoff deposit -> Included in Opening Balance (0 TLE)
		d_pre = create_bank_deposit(
			bank_account=bank.name,
			deposit_date=before_cutoff,
			reference_no=f"PRE-{self.tag}",
			amount="150.00",
			confirm_directly=1,
			supporting_attachment=self.pdf_url,
			request_id=f"c-pre-{self.tag}",
		)
		res_pre = submit_bank_deposit(
			d_pre["name"],
			confirm_directly=1,
			expected_modified=d_pre["modified"],
			request_id=f"s-pre-{self.tag}",
		)
		self.assertEqual(res_pre["confirmed_treasury_mode"], "Included in Opening Balance")
		self.assertIsNone(res_pre["treasury_ledger_entry"])
		self.assertEqual(
			get_container_balances("Bank Account", bank.name, cycle1)["physical_balance"],
			Decimal("1000.00"),
		)

		# 2. Same-day deposit without classification -> rejected; with Before Cutoff -> 0 TLE
		d_same_before = create_bank_deposit(
			bank_account=bank.name,
			deposit_date=cutoff,
			reference_no=f"SAMEB-{self.tag}",
			amount="120.00",
			supporting_attachment=self.pdf_url,
			request_id=f"c-sameb-{self.tag}",
		)
		sub_pending = submit_bank_deposit(
			d_same_before["name"],
			confirm_directly=0,
			expected_modified=d_same_before["modified"],
			request_id=f"s-sameb-{self.tag}",
		)
		with self.assertRaises(frappe.ValidationError):
			confirm_bank_deposit(
				d_same_before["name"],
				expected_modified=sub_pending["modified"],
				request_id=f"cf-sameb-bad-{self.tag}",
			)
		res_same_before = confirm_bank_deposit(
			d_same_before["name"],
			same_day_cutoff_classification="Before Cutoff",
			cutoff_determination_note="Included on morning bank cutoff statement",
			expected_modified=sub_pending["modified"],
			request_id=f"cf-sameb-ok-{self.tag}",
		)
		self.assertEqual(res_same_before["confirmed_treasury_mode"], "Included in Opening Balance")
		self.assertEqual(
			get_container_balances("Bank Account", bank.name, cycle1)["physical_balance"],
			Decimal("1000.00"),
		)

		# 3. Same-day After Cutoff (+250) and Post-cutoff (+300) -> Posted to Cycle (+550 TLE)
		d_same_after = create_bank_deposit(
			bank_account=bank.name,
			deposit_date=cutoff,
			reference_no=f"SAMEA-{self.tag}",
			amount="250.00",
			same_day_cutoff_classification="After Cutoff",
			cutoff_determination_note="Credited at 16:40 after bank statement cutoff",
			confirm_directly=1,
			supporting_attachment=self.pdf_url,
			request_id=f"c-samea-{self.tag}",
		)
		res_same_after = submit_bank_deposit(
			d_same_after["name"],
			confirm_directly=1,
			expected_modified=d_same_after["modified"],
			request_id=f"s-samea-{self.tag}",
		)
		self.assertEqual(res_same_after["confirmed_treasury_mode"], "Posted to Cycle")
		self.assertTrue(res_same_after["treasury_ledger_entry"])

		d_post = create_bank_deposit(
			bank_account=bank.name,
			deposit_date=after_cutoff,
			reference_no=f"POST-{self.tag}",
			amount="300.00",
			confirm_directly=1,
			supporting_attachment=self.pdf_url,
			request_id=f"c-post-{self.tag}",
		)
		res_post = submit_bank_deposit(
			d_post["name"],
			confirm_directly=1,
			expected_modified=d_post["modified"],
			request_id=f"s-post-{self.tag}",
		)
		self.assertEqual(res_post["confirmed_treasury_mode"], "Posted to Cycle")
		self.assertEqual(
			get_container_balances("Bank Account", bank.name, cycle1)["physical_balance"],
			Decimal("1550.00"),
		)

		# 4. Deposit application on Payment Receipt & cancellation -> 0 TLE delta, exact CAS restoration
		cashier = self.fx._create_user("cutoff-cashier", ["Collections User", "Collections Manager"])
		frappe.get_doc({"doctype": "Collection User", "user": cashier, "enabled": 1}).insert()
		point = frappe.get_doc(
			{
				"doctype": "Collection Point",
				"point_name": f"CutoffPoint {self.tag}",
				"access_mode": "Open Access",
				"enabled": 1,
			}
		).insert()
		self.fx._open_balance("Collection Point", point.name, 50)
		frappe.set_user(cashier)
		sess = open_cash_session(point.name, counted_opening_cash=50)["name"]
		pr = create_payment_receipt(
			{
				"service_contract": contract,
				"payment_date": frappe.utils.today(),
				"mode_of_payment": "Bank Deposit",
				"bank_deposit": d_post["name"],
				"payment_items": [{"debt_ledger_entry": dle, "amount": 200}],
			},
			request_id=f"pr-cut-c-{self.tag}",
		)
		pr_sub = submit_payment_receipt(
			pr["name"],
			expected_modified=pr["modified"],
			request_id=f"pr-cut-s-{self.tag}",
		)
		self.assertEqual(
			Decimal(str(frappe.db.get_value("Bank Deposit", d_post["name"], "available_balance"))),
			Decimal("100.00"),
		)
		cancel_payment_receipt_with_reason(
			pr["name"],
			cancellation_reason="Reallocate deposit",
			expected_modified=pr_sub["modified"],
			request_id=f"pr-cut-x-{self.tag}",
		)
		self.assertEqual(
			Decimal(str(frappe.db.get_value("Bank Deposit", d_post["name"], "available_balance"))),
			Decimal("300.00"),
		)
		close_session(sess, counted_closing_cash=50)
		frappe.set_user("Administrator")

		# 5. Real Bank Deposit Refund (-100 TLE) & erroneous cancellation (+100 TLE)
		ref_draft = create_bank_deposit_refund(
			bank_deposit=d_post["name"],
			refund_date=after_cutoff,
			amount="100.00",
			refund_reference=f"OUT-{self.tag}",
			supporting_attachment=self.pdf_url,
			reason="Subscriber over-transferred",
			request_id=f"bdr-c-{self.tag}",
		)
		ref_sub = submit_bank_deposit_refund(
			ref_draft["name"],
			expected_modified=ref_draft["modified"],
			request_id=f"bdr-s-{self.tag}",
		)
		self.assertEqual(
			get_container_balances("Bank Account", bank.name, cycle1)["physical_balance"],
			Decimal("1450.00"),
		)
		cancel_erroneous_bank_deposit_refund(
			ref_draft["name"],
			error_correction_type=REGISTRATION_ERROR_CORRECTION,
			reason="Duplicate voucher entry without real bank wire",
			expected_modified=ref_sub["modified"],
			request_id=f"bdr-x-{self.tag}",
		)
		self.assertEqual(
			get_container_balances("Bank Account", bank.name, cycle1)["physical_balance"],
			Decimal("1550.00"),
		)

		# 6. Close Cycle 1 and activate Cycle 2 -> zero retroactive or duplicated movements
		cycle1_tles = frappe.db.count("Treasury Ledger Entry", {"enablement_cycle": cycle1})
		ts = frappe.get_single("Treasury Settings")
		ts.enable_treasury = 0
		ts.status_change_reason = "Close cycle 1"
		ts.save()

		cycle2 = self.fx._enable_treasury()
		self.assertNotEqual(cycle1, cycle2)
		self.assertEqual(frappe.db.count("Treasury Ledger Entry", {"enablement_cycle": cycle1}), cycle1_tles)
		self.assertEqual(frappe.db.count("Treasury Ledger Entry", {"enablement_cycle": cycle2}), 0)

	def test_04_treasury_settings_deactivation_gates_block_pending_operations(self):
		cashier = self.fx._create_user("deact-cashier", ["Collections User"])
		frappe.get_doc({"doctype": "Collection User", "user": cashier, "enabled": 1}).insert()
		point = frappe.get_doc(
			{
				"doctype": "Collection Point",
				"point_name": f"DeactPoint {self.tag}",
				"access_mode": "Open Access",
				"enabled": 1,
			}
		).insert()
		ta1 = frappe.get_doc(
			{
				"doctype": "Treasury Account",
				"account_name": f"VaultA {self.tag}",
				"account_type": "Main Cash",
				"enabled": 1,
				"allow_fund_advances": 1,
				"fund_advance_limit": 500,
			}
		).insert()
		ta2 = frappe.get_doc(
			{
				"doctype": "Treasury Account",
				"account_name": f"VaultB {self.tag}",
				"account_type": "Main Cash",
				"enabled": 1,
			}
		).insert()
		cycle = self.fx._enable_treasury()
		self.fx._open_balance("Collection Point", point.name, 100)
		self.fx._open_balance("Treasury Account", ta1.name, 500)
		self.fx._open_balance("Treasury Account", ta2.name, 200)

		def attempt_disable():
			ts = frappe.get_single("Treasury Settings")
			ts.enable_treasury = 0
			ts.status_change_reason = "Attempt disable"
			ts.save()

		# (a) Open Cash Session blocks disablement and blocks Collection Point / User disablement
		frappe.set_user(cashier)
		sess = open_cash_session(point.name, counted_opening_cash=100)["name"]
		frappe.set_user("Administrator")
		with self.assertRaisesRegex(frappe.ValidationError, "Cash Session"):
			attempt_disable()
		point.reload()
		point.enabled = 0
		with self.assertRaisesRegex(frappe.ValidationError, "Cash Session"):
			point.save()
		frappe.set_user(cashier)
		close_session(sess, counted_closing_cash=100)
		frappe.set_user("Administrator")

		# (b) Pending Receipt Treasury Transfer blocks disablement
		ttr = frappe.get_doc(
			{
				"doctype": "Treasury Transfer",
				"origin_type": "Treasury Account",
				"origin_name": ta1.name,
				"destination_type": "Treasury Account",
				"destination_name": ta2.name,
				"amount": 50,
				"reason": "Internal move",
			}
		).insert()
		ttr.submit()
		with self.assertRaisesRegex(frappe.ValidationError, "reserves|Treasury Transfer"):
			attempt_disable()
		cancel_pending_transfer(ttr.name, "Cancelled before disable", custody_confirmed=True)

		# (c) Draft Treasury Account Reconciliation in active cycle blocks disablement
		tar = frappe.get_doc(
			{
				"doctype": "Treasury Account Reconciliation",
				"target_type": "Treasury Account",
				"target_name": ta1.name,
				"posting_date": frappe.utils.today(),
				"observed_balance": 500,
			}
		).insert()
		with self.assertRaisesRegex(frappe.ValidationError, "Treasury Account Reconciliation"):
			attempt_disable()
		tar.delete()

		# (d) Once clear, disablement succeeds cleanly
		attempt_disable()
		self.assertEqual(cint(frappe.db.get_single_value("Treasury Settings", "enable_treasury")), 0)
		self.assertEqual(frappe.db.get_value("Treasury Enablement Cycle", cycle, "status"), "Closed")

	def test_05_execution_capabilities_idempotency_and_historical_protection(self):
		stack = self.fx._make_full_service_stack(price=150, late_daily=0)
		contract = stack["c1"].name
		_mb, dle = self.fx._emit_monthly_bill(contract, 2026, 1)

		from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import void_unsettled_debt_for_source

		with self.assertRaises(frappe.ValidationError):
			void_unsettled_debt_for_source("Monthly Bill", _mb.name)
		self.assertEqual(_mb.reload().status, "Unpaid")
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", dle, "outstanding_amount"), 150)

		# 1. Child tables reject standalone mutations
		children = frappe.get_all(
			"DocType",
			filters={
				"istable": 1,
				"module": ["in", ["Billing", "Collections", "Service Management", "Treasury"]],
			},
			pluck="name",
		)
		for dt in children:
			row = frappe.new_doc(dt)
			for method, args in (("insert", ()), ("save", ()), ("db_insert", ()), ("db_update", ())):
				with self.assertRaises(frappe.PermissionError):
					getattr(row, method)(*args)

		# 2. Request-ID idempotency & divergent-payload rejection on Payment Receipt
		req_create = f"idem-create-{self.tag}"
		payload = {
			"service_contract": contract,
			"payment_date": frappe.utils.today(),
			"mode_of_payment": "Cash",
			"payment_items": [{"debt_ledger_entry": dle, "amount": 50}],
		}
		first = create_payment_receipt(payload, request_id=req_create)
		replay = create_payment_receipt(payload, request_id=req_create)
		self.assertEqual(replay, first)

		with self.assertRaises(frappe.ValidationError):
			create_payment_receipt(
				{**payload, "payment_items": [{"debt_ledger_entry": dle, "amount": 60}]},
				request_id=req_create,
			)

		# 3. Cross-parent child row transplant rejection
		second = create_payment_receipt(
			{
				"service_contract": contract,
				"payment_date": frappe.utils.today(),
				"mode_of_payment": "Cash",
				"payment_items": [{"debt_ledger_entry": dle, "amount": 40}],
			},
			request_id=f"idem-create-2-{self.tag}",
		)
		doc1 = frappe.get_doc("Payment Receipt", first["name"])
		doc2 = frappe.get_doc("Payment Receipt", second["name"])
		foreign_child_id = doc1.payment_items[0].name
		doc2.payment_items[0].name = foreign_child_id
		with self.assertRaises(frappe.PermissionError):
			doc2.save()
		doc2.reload()
		doc2.delete()  # Legitimate Draft deletion succeeds

		# 4. ExecutionCapability expiry across savepoint rollback & direct db_update/trash blocking
		with self.assertRaises(RuntimeError):
			with isolated_savepoint("cap_sp_test"):
				with authorized_execution_plan(
					doc1,
					operation="submit_payment_receipt",
					action="submit",
					from_docstatus=0,
					to_docstatus=1,
				):
					self.assertIsNotNone(get_active_capability(doc1))
					raise RuntimeError("abort inside savepoint")
		self.assertIsNone(get_active_capability(doc1))

		with self.assertRaises(frappe.PermissionError):
			doc1.db_update()

		sub = submit_payment_receipt(
			doc1.name,
			expected_modified=first["modified"],
			request_id=f"idem-sub-{self.tag}",
		)
		# Divergent expected_modified changes payload_hash -> must reject!
		with self.assertRaises(frappe.ValidationError):
			submit_payment_receipt(
				doc1.name,
				expected_modified="STALE-TIMESTAMP-DIVERGENT-PAYLOAD",
				request_id=f"idem-sub-{self.tag}",
			)
		self.assertIsNotNone(sub["name"])

	def test_06_idempotent_replay_causal_debt_notifications_and_desk_helpers(self):
		stack = self.fx._make_full_service_stack(price=120, late_daily=0)
		c1 = stack["c1"]
		premises = c1.premises

		# Desk server endpoints for Service Contract, Contract Service, and Meter Reading
		occ = check_premises_occupancy(premises)
		self.assertTrue(occ["occupied"])
		self.assertEqual(occ["occupying_contract"], c1.name)
		occ_excl = check_premises_occupancy(premises, exclude_contract=c1.name)
		self.assertFalse(occ_excl["occupied"])

		other_cat = frappe.get_doc(
			{
				"doctype": "Service Category",
				"service_name": f"AltCat {self.tag}",
				"is_active": 1,
				"members": [
					{
						"service_type": stack["service_type"].name,
						"billing_basis": "Flat Rate",
					}
				],
			}
		).insert()
		preview = preview_category_change_decisions(c1.name, other_cat.name)
		self.assertIn("members", preview)
		self.assertIn("decisions", preview)

		cs_name = frappe.db.get_value("Contract Service", {"service_contract": c1.name}, "name")
		mr_defaults = get_meter_reading_defaults(cs_name)
		self.assertEqual(mr_defaults["service_contract"], c1.name)

		# Exact 1-per-effect causal notification counting on Debt Ledger Entry
		from qota.billing.doctype.monthly_bill import monthly_bill as mb_mod
		from qota.billing.doctype.service_charge import service_charge as sc_mod
		from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import apply_dle_settlement

		cashier = self.fx._create_user("causal-cashier", ["Collections User", "Collections Manager"])
		frappe.get_doc({"doctype": "Collection User", "user": cashier, "enabled": 1}).insert()
		point = frappe.get_doc(
			{
				"doctype": "Collection Point",
				"point_name": f"CausalPoint {self.tag}",
				"access_mode": "Open Access",
				"enabled": 1,
			}
		).insert()

		mb_notifications = []
		with (
			patch.object(mb_mod, "on_debt_effect", wraps=mb_mod.on_debt_effect) as spy_mb,
			patch.object(sc_mod, "on_debt_effect", wraps=sc_mod.on_debt_effect) as spy_sc,
		):
			mb_doc, dle_name = self.fx._emit_monthly_bill(c1.name, 2026, 1)
			mb_name = mb_doc.name
			mb_notifications.append(spy_mb.call_count)

			# Pay 120.00 (with Treasury disabled -> Collections autonomous!) -> 1 additional on_debt_effect
			frappe.set_user(cashier)
			pr = create_payment_receipt(
				{
					"service_contract": c1.name,
					"collection_point": point.name,
					"payment_date": frappe.utils.today(),
					"mode_of_payment": "Cash",
					"payment_items": [{"debt_ledger_entry": dle_name, "amount": 120}],
				},
				request_id=f"causal-c-{self.tag}",
			)
			sub1 = submit_payment_receipt(
				pr["name"],
				expected_modified=pr["modified"],
				request_id=f"causal-s-{self.tag}",
			)
			# Exact identical replay does NOT re-execute settlement or emit duplicate notifications
			calls_after_submit = spy_mb.call_count
			sub2 = submit_payment_receipt(
				pr["name"],
				expected_modified=pr["modified"],
				request_id=f"causal-s-{self.tag}",
			)
			self.assertEqual(sub2, sub1)
			self.assertEqual(spy_mb.call_count, calls_after_submit)
			self.assertEqual(frappe.db.get_value("Monthly Bill", mb_name, "status"), "Paid")

			# Finalized receipt cannot be deleted (even with force=True) or renamed
			frappe.set_user("Administrator")
			pr_doc = frappe.get_doc("Payment Receipt", pr["name"])
			with self.assertRaises(frappe.ValidationError):
				pr_doc.delete()
			with self.assertRaises(frappe.PermissionError):
				pr_doc.on_trash()
			with self.assertRaises(frappe.PermissionError):
				frappe.rename_doc("Payment Receipt", pr["name"], f"RENAMED-{self.tag}", force=True)

			# Cancel receipt -> restores exact balance (120.00) and Monthly Bill returns to Unpaid;
			# cancelled receipt ALSO remains protected from deletion!
			frappe.set_user(cashier)
			cancel_payment_receipt_with_reason(
				pr["name"],
				cancellation_reason="Verify causal restoration",
				expected_modified=sub1["modified"],
				request_id=f"causal-x-{self.tag}",
			)
			frappe.set_user("Administrator")
			self.assertEqual(frappe.db.get_value("Monthly Bill", mb_name, "status"), "Unpaid")
			self.assertEqual(
				Decimal(str(frappe.db.get_value("Debt Ledger Entry", dle_name, "outstanding_amount"))),
				Decimal("120.00"),
			)
			pr_doc.reload()
			with self.assertRaises(frappe.PermissionError):
				pr_doc.delete()

			# Service Charge causal creation, settlement, remission, and cancellation (causal void)
			base_sc_calls = spy_sc.call_count
			self.assertEqual(base_sc_calls, 3)
			sc_doc = frappe.get_doc(
				{
					"doctype": "Service Charge",
					"service_contract": c1.name,
					"contract_service": cs_name,
					"charge_type": stack["fine_charge_type"].name,
					"posting_date": frappe.utils.today(),
					"description": "Administrative charge",
				}
			).insert()
			sc_doc.submit()
			self.assertEqual(spy_sc.call_count - base_sc_calls, 1)
			sc_dle = frappe.db.get_value(
				"Debt Ledger Entry",
				{"reference_doctype": "Service Charge", "reference_name": sc_doc.name},
				"name",
			)
			apply_dle_settlement(sc_dle, paid_delta=Decimal("50.00"))
			self.assertEqual(spy_sc.call_count - base_sc_calls, 2)
			apply_dle_settlement(sc_dle, paid_delta=Decimal("-50.00"))
			self.assertEqual(spy_sc.call_count - base_sc_calls, 3)
			sc_doc.reload()
			sc_doc.cancel()
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", sc_dle, "docstatus"), 2)
			self.assertEqual(spy_sc.call_count - base_sc_calls, 4)

			# Validate exact 1-per-effect causal notification count across all 7 debt effects (3 MB + 4 SC)
			self.assertEqual(mb_notifications[0], 1)
			self.assertEqual(calls_after_submit, 2)
			self.assertEqual(spy_mb.call_count, 7)
			self.assertEqual(spy_sc.call_count, 7)

	def test_08_all_six_debt_source_families_and_regularization_delegations(self):
		"""Verify causal 1-per-effect notifications, zero cross-writes, and causal void across all 6 source families."""
		stack = self.fx._make_full_service_stack(price=100, late_daily=0)
		c1 = stack["c1"]
		cs_name = frappe.db.get_value("Contract Service", {"service_contract": c1.name}, "name")

		from qota.billing.doctype.connection_bill import connection_bill as cb_mod
		from qota.billing.doctype.monthly_bill import monthly_bill as mb_mod
		from qota.billing.doctype.service_charge import service_charge as sc_mod
		from qota.billing.doctype.service_fine import service_fine as sf_mod
		from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
			apply_dle_settlement,
			make_debt_ledger_entry,
			void_unsettled_debt_for_source,
		)
		from qota.service_management.doctype.service_reconnection import service_reconnection as sr_mod
		from qota.service_management.doctype.service_status_cycle import service_status_cycle as ssc_mod

		# 1. Family 1: Monthly Bill + Billing Regularization (Debt Waiver)
		mb_doc, mb_dle = self.fx._emit_monthly_bill(c1.name, 2026, 1)
		mb_name = mb_doc.name
		waiver = frappe.get_doc(
			{
				"doctype": "Billing Regularization",
				"mode": DEBT_WAIVER,
				"service_contract": c1.name,
				"debt_ledger_entry": mb_dle,
				"waiver_amount": 30,
				"reason": "Approved partial waiver",
				"evidence": "Board resolution #12",
			}
		).insert()
		waiver.prepare_preview()
		waiver.reload()
		waiver.submit()
		self.assertEqual(frappe.db.get_value("Monthly Bill", mb_name, "status"), "Partially Paid")
		self.assertEqual(
			Decimal(str(frappe.db.get_value("Debt Ledger Entry", mb_dle, "outstanding_amount"))),
			Decimal("70.00"),
		)
		waiver.reload()
		waiver.reverse("Reverse partial waiver")
		self.assertEqual(frappe.db.get_value("Monthly Bill", mb_name, "status"), "Unpaid")
		self.assertEqual(
			Decimal(str(frappe.db.get_value("Debt Ledger Entry", mb_dle, "outstanding_amount"))),
			Decimal("100.00"),
		)

		# 2. Family 2: Connection Bill
		conn_type = frappe.db.get_value("Service Charge Type", {"charge_category": "Connection"}, "name")
		frappe.get_doc(
			{
				"doctype": "Service Charge Rate",
				"charge_type": conn_type,
				"scope": "Service Type",
				"service_type": stack["service_type"].name,
				"amount": 90,
				"effective_from": "2025-01-01",
			}
		).insert().submit()
		with patch.object(cb_mod, "on_debt_effect", wraps=cb_mod.on_debt_effect) as spy_cb:
			cb = frappe.get_doc(
				{
					"doctype": "Connection Bill",
					"service_contract": c1.name,
					"contract_service": cs_name,
					"posting_date": "2026-02-01",
				}
			).insert()
			cb.submit()
			self.assertEqual(spy_cb.call_count, 1)
			cb_dle = frappe.db.get_value(
				"Debt Ledger Entry",
				{"reference_doctype": "Connection Bill", "reference_name": cb.name},
				"name",
			)
			apply_dle_settlement(cb_dle, paid_delta=Decimal("90.00"))
			self.assertEqual(spy_cb.call_count, 2)
			self.assertEqual(frappe.db.get_value("Connection Bill", cb.name, "status"), "Paid")
			apply_dle_settlement(cb_dle, paid_delta=Decimal("-90.00"))
			self.assertEqual(spy_cb.call_count, 3)
			self.assertEqual(frappe.db.get_value("Connection Bill", cb.name, "status"), "Unpaid")
			cb.reload()
			cb.cancel()
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", cb_dle, "docstatus"), 2)
			self.assertEqual(
				frappe.db.get_value("Debt Ledger Entry", cb_dle, "reference_name"),
				cb.name,
			)

		# 3. Family 3: Service Charge
		fine_type = stack["fine_charge_type"]
		with patch.object(sc_mod, "on_debt_effect", wraps=sc_mod.on_debt_effect) as spy_sc:
			sch = frappe.get_doc(
				{
					"doctype": "Service Charge",
					"service_contract": c1.name,
					"contract_service": cs_name,
					"charge_type": fine_type.name,
					"posting_date": "2026-02-01",
					"description": "Tampered valve",
				}
			).insert()
			sch.submit()
			self.assertEqual(spy_sc.call_count, 1)
			sch_dle = frappe.db.get_value(
				"Debt Ledger Entry",
				{"reference_doctype": "Service Charge", "reference_name": sch.name},
				"name",
			)
			apply_dle_settlement(sch_dle, paid_delta=Decimal("50.00"))
			self.assertEqual(spy_sc.call_count, 2)
			self.assertEqual(frappe.db.get_value("Service Charge", sch.name, "status"), "Paid")
			apply_dle_settlement(sch_dle, paid_delta=Decimal("-50.00"))
			self.assertEqual(frappe.db.get_value("Service Charge", sch.name, "status"), "Unpaid")
			sch.reload()
			sch.cancel()
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", sch_dle, "docstatus"), 2)

		# 4. Family 4 & 5: Historical Service Fine and Service Reconnection (legacy schemas under in_patch)
		frappe.flags.in_patch = True
		try:
			with patch.object(sf_mod, "on_debt_effect", wraps=sf_mod.on_debt_effect) as spy_sf:
				sf_name = f"SF-HIST-{self.tag}"
				frappe.db.sql(
					"""
					INSERT INTO `tabService Fine` (name, docstatus, service_contract, amount, status, creation, modified)
					VALUES (%s, 1, %s, 25, 'Unpaid', NOW(), NOW())
					""",
					(sf_name, c1.name),
				)
				sf_dle = make_debt_ledger_entry(
					c1.name, "Service Fine", Decimal("25.00"), ref_dt="Service Fine", ref_dn=sf_name
				)
				self.assertEqual(spy_sf.call_count, 1)
				apply_dle_settlement(sf_dle.name, paid_delta=Decimal("25.00"))
				self.assertEqual(spy_sf.call_count, 2)
				self.assertEqual(frappe.db.get_value("Service Fine", sf_name, "status"), "Paid")
				apply_dle_settlement(sf_dle.name, paid_delta=Decimal("-25.00"))
				self.assertEqual(frappe.db.get_value("Service Fine", sf_name, "status"), "Unpaid")
				with self.assertRaises(frappe.ValidationError):
					void_unsettled_debt_for_source("Service Fine", sf_name)
				frappe.db.set_value("Service Fine", sf_name, "docstatus", 2)
				void_unsettled_debt_for_source("Service Fine", sf_name)

			with patch.object(sr_mod, "on_debt_effect", wraps=sr_mod.on_debt_effect) as spy_sr:
				sr_name = f"SR-HIST-{self.tag}"
				frappe.db.sql(
					"""
					INSERT INTO `tabService Reconnection` (name, docstatus, service_contract, reconnection_fee, status, creation, modified)
					VALUES (%s, 1, %s, 30, 'Unpaid', NOW(), NOW())
					""",
					(sr_name, c1.name),
				)
				sr_dle = make_debt_ledger_entry(
					c1.name,
					"Reconnection Fee",
					Decimal("30.00"),
					ref_dt="Service Reconnection",
					ref_dn=sr_name,
				)
				self.assertEqual(spy_sr.call_count, 1)
				apply_dle_settlement(sr_dle.name, paid_delta=Decimal("30.00"))
				self.assertEqual(spy_sr.call_count, 2)
				self.assertEqual(frappe.db.get_value("Service Reconnection", sr_name, "status"), "Paid")
				apply_dle_settlement(sr_dle.name, paid_delta=Decimal("-30.00"))
				self.assertEqual(frappe.db.get_value("Service Reconnection", sr_name, "status"), "Unpaid")
				with self.assertRaises(frappe.ValidationError):
					void_unsettled_debt_for_source("Service Reconnection", sr_name)
				frappe.db.set_value("Service Reconnection", sr_name, "docstatus", 2)
				void_unsettled_debt_for_source("Service Reconnection", sr_name)
		finally:
			frappe.flags.in_patch = False

		# 5. Family 6: Service Status Cycle (reconnection fee obligation + Debt Waiver rejection)
		today_str = frappe.utils.today()
		with patch.object(
			ssc_mod, "on_reconnection_debt_effect", wraps=ssc_mod.on_reconnection_debt_effect
		) as spy_ssc:
			ssc = frappe.get_doc(
				{
					"doctype": "Service Status Cycle",
					"service_contract": c1.name,
					"contract_service": cs_name,
					"suspension_notes": "Customer request",
					"suspension_reason": "Administrative",
					"administrative_reason": self.fx.reason,
					"scheduled_suspension_date": today_str,
				}
			).insert()
			ssc.submit()
			from qota.service_management.doctype.service_status_cycle.service_status_cycle import (
				execute_suspension,
				issue_reconnection_order,
			)

			reconn_type = frappe.db.get_value(
				"Service Charge Type", {"charge_category": "Reconnection"}, "name"
			)
			frappe.get_doc(
				{
					"doctype": "Service Charge Rate",
					"charge_type": reconn_type,
					"scope": "Service Type",
					"service_type": stack["service_type"].name,
					"suspension_reason": "Administrative",
					"administrative_reason": self.fx.reason,
					"amount": 40,
					"effective_from": "2025-01-01",
				}
			).insert().submit()
			execute_suspension(ssc.name, executed_date=today_str)
			issue_reconnection_order(ssc.name, order_date=today_str)
			self.assertEqual(spy_ssc.call_count, 1)
			ssc_dle = frappe.db.get_value(
				"Debt Ledger Entry",
				{"reference_doctype": "Service Status Cycle", "reference_name": ssc.name},
				"name",
			)
			# Reconnection Fee must NOT be eligible for Debt Waiver
			bad_waiver = frappe.get_doc(
				{
					"doctype": "Billing Regularization",
					"mode": DEBT_WAIVER,
					"service_contract": c1.name,
					"debt_ledger_entry": ssc_dle,
					"waiver_amount": 10,
					"reason": "Attempted waiver on reconnection fee",
					"evidence": "Counter-probe",
				}
			).insert()
			bad_waiver.prepare_preview()
			bad_waiver.reload()
			self.assertNotEqual(bad_waiver.items[0].result, "Ready")

			apply_dle_settlement(ssc_dle, paid_delta=Decimal("40.00"))
			self.assertEqual(spy_ssc.call_count, 2)
			self.assertEqual(
				frappe.db.get_value("Service Status Cycle", ssc.name, "reconnection_payment_status"),
				"Paid",
			)


	def test_07_user_permissions_partial_visibility_and_home_projections(self):
		# Verify scoped User Permission hides restricted Bank Account and Service Contract data
		scoped_user = self.fx._create_user(
			"scoped-auditor",
			["Auditor", "Collections User", "Treasury User", "Billing User"],
		)
		b_allowed = frappe.get_doc(
			{
				"doctype": "Bank Account",
				"account_name": f"AllowedBank {self.tag}",
				"bank_name": "BCH",
				"account_number": f"ALW-{self.tag}",
				"enabled": 1,
			}
		).insert()
		b_hidden = frappe.get_doc(
			{
				"doctype": "Bank Account",
				"account_name": f"HiddenBank {self.tag}",
				"bank_name": "BCH",
				"account_number": f"HID-{self.tag}",
				"enabled": 1,
			}
		).insert()
		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": scoped_user,
				"allow": "Bank Account",
				"for_value": b_allowed.name,
			}
		).insert(ignore_permissions=True)

		cycle = self.fx._enable_treasury()
		self._open_bank_balance(b_allowed.name, 400, cutoff_date="2026-01-01")
		self._open_bank_balance(b_hidden.name, 9000, cutoff_date="2026-01-01")

		stack = self.fx._make_full_service_stack(price=250, late_daily=0)
		self.fx._emit_monthly_bill(stack["c1"].name, 2026, 1)
		self.fx._emit_monthly_bill(stack["c2"].name, 2026, 1)
		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": scoped_user,
				"allow": "Service Contract",
				"for_value": stack["c1"].name,
			}
		).insert(ignore_permissions=True)
		frappe.clear_cache(user=scoped_user)

		from qota.treasury.report.common import visible_containers

		frappe.set_user(scoped_user)
		vis = visible_containers()
		self.assertIn(b_allowed.name, vis["Bank Account"])
		self.assertNotIn(b_hidden.name, vis["Bank Account"])

		monitor = get_treasury_monitor()
		self.assertEqual(
			Decimal(str(monitor["metrics"]["available_bank_accounts"])),
			Decimal("400.00"),
		)

		# Scoped contract list must expose only c1 and never leak c2
		visible_contracts = frappe.get_list("Service Contract", pluck="name")
		self.assertIn(stack["c1"].name, visible_contracts)
		self.assertNotIn(stack["c2"].name, visible_contracts)

		# All four Home projections execute cleanly under restricted user permissions without leaking hidden sums
		col_home = get_collections_home()
		self.assertEqual(Decimal(str(col_home["metrics"]["receivable"])), 250)
		self.assertEqual(get_billing_home()["metrics"].get("billed"), 250)
		self.assertEqual(get_service_management_home()["metrics"]["contracts"], 1)
		with self.assertRaises(frappe.PermissionError):
			check_premises_occupancy(stack["c2"].premises)
		cols, rows = execute_cash_session_summary({"enablement_cycle": cycle})
		self.assertTrue(cols)
		self.assertEqual(rows, [])
		frappe.set_user("Administrator")

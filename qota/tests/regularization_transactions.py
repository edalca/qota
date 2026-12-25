"""Exercise invoice adjustments through native documents and independent MariaDB transactions."""
from decimal import Decimal
import unittest

import frappe

from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import get_contract_available_credit_balance
from qota.collections.doctype.payment_receipt.payment_receipt import cancel_payment_receipt_with_reason
from qota.tests import collections_concurrency_database as fixtures


class RegularizationTransactions(unittest.TestCase):
	setUp = fixtures.CollectionsConcurrencyDatabaseTests.setUp
	_make_contract_with_service = fixtures.CollectionsConcurrencyDatabaseTests._make_contract_with_service
	_make_monthly_dle = fixtures.CollectionsConcurrencyDatabaseTests._make_monthly_dle
	_draft_advance = fixtures.CollectionsConcurrencyDatabaseTests._draft_advance
	_deposit_advance = fixtures.CollectionsConcurrencyDatabaseTests._deposit_advance

	@classmethod
	def setUpClass(cls):
		cls.site = frappe.local.site
		if not cls.site or cls.site == "qota.localhost":
			raise RuntimeError("A disposable site is required for committed transactions.")

	def prepare(self, bill, target):
		doc = frappe.get_doc({
			"doctype": "Billing Regularization", "mode": "Billing Adjustment",
			"monthly_bill": bill, "target_amount": target, "recalculate_bill": 0, "independent_due_date": "2026-12-15",
			"reason": "Service price correction", "evidence": "Verified original service record",
		}).insert()
		self.assertEqual(doc.prepare_preview()["ready"], 1)
		doc.reload()
		return doc

	def prepare_mode(self, mode, **source):
		doc = frappe.get_doc({
			"doctype": "Billing Regularization", "mode": mode,
			"reason": "Confirmed billing correction", "evidence": "Original billing evidence",
			**source,
		}).insert()
		preview = doc.prepare_preview()
		doc.reload()
		return doc, preview

	def refinancing(self, contract, debt):
		return frappe.get_doc({
			"doctype": "Debt Refinancing", "service_contract": contract,
			"posting_date": "2026-02-15", "start_payment_date": "2026-03-15",
			"installments": 2, "settled_debts": [{"debt_ledger_entry": debt}],
		}).insert()

	def use_shared_rate(self, model):
		from uuid import uuid4

		party = frappe.db.get_value("Service Contract", model.service_contract, "subscriber")
		premises = frappe.get_doc({
			"doctype": "Premises", "sector": f"Shared-{self.tag}", "block": uuid4().hex[:6],
			"house_number": "1",
		}).insert()
		contract = frappe.get_doc({
			"doctype": "Service Contract", "subscriber": party, "premises": premises.name, "start_date": "2026-01-01",
			"service_category": model.service_category,
		}).insert().submit()
		service = frappe.get_doc("Contract Service", {
			"service_contract": contract.name, "service_type": model.service_type,
		})
		return contract, service

	def assert_serialized(self, first, second):
		frappe.db.commit()
		outcomes = fixtures._run_two_threads_isolated(self.site, first, second)
		frappe.db.rollback()
		self.assertEqual(sorted(status for status, _ in outcomes), ["err", "ok"], outcomes)
		self.assertTrue(all(value.startswith(("ValidationError:", "StaleRefinancingProposalError:"))
			for status, value in outcomes if status == "err"), outcomes)
		return [status for status, _ in outcomes]

	def pay(self, contract, bill, amount):
		return frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": contract, "payment_date": "2026-02-10",
			"mode_of_payment": "Cash", "payment_items": [{"monthly_bill_group": bill, "amount": amount}],
		}).insert().submit()

	def race(self, first, second):
		frappe.db.commit()
		result = fixtures._run_two_threads_isolated(self.site, first, second)
		frappe.db.rollback()
		return sorted(status for status, _ in result)

	def test_competing_authorizations(self):
		contract, _, _ = self._make_contract_with_service(300)
		bill, debt = self._make_monthly_dle(contract.name)
		a, b = [self.prepare(bill, v).name for v in (350, 380)]
		def submit(name):
			return frappe.get_doc("Billing Regularization", name).submit().name
		self.assertEqual(self.race(lambda: submit(a), lambda: submit(b)), ["err", "ok"])
		self.assertEqual(frappe.db.count("Debt Ledger Entry", {
			"service_contract": contract.name, "entry_type": "Regularization Adjustment",
		}), 1)

	def test_payment_racing_with_reduction(self):
		contract, _, _ = self._make_contract_with_service(300)
		bill, debt = self._make_monthly_dle(contract.name)
		op = self.prepare(bill, 210).name
		status = self.race(lambda: frappe.get_doc("Billing Regularization", op).submit().name,
		                   lambda: self.pay(contract.name, bill, 300).name)
		self.assertEqual(status, ["err", "ok"])
		row = frappe.db.get_value("Debt Ledger Entry", debt,
		                          ["paid_amount", "adjustment_credit_amount", "outstanding_amount"], as_dict=True)
		self.assertEqual(sum(Decimal(str(value)) for value in row.values()), 300)
		self.assertEqual(get_contract_available_credit_balance(contract.name), 0)

	def test_regularization_and_refinancing_serialize_without_double_settlement(self):
		contract, _service, _type = self._make_contract_with_service(300)
		bill, debt = self._make_monthly_dle(contract.name)
		correction = self.prepare(bill, 250).name
		agreement = self.refinancing(contract.name, debt).name
		statuses = self.assert_serialized(
			lambda: frappe.get_doc("Billing Regularization", correction).submit().name,
			lambda: frappe.get_doc("Debt Refinancing", agreement).submit().name,
		)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt,
			["outstanding_amount", "adjustment_credit_amount", "refinanced_amount"]),
			(250, 50, 0) if statuses[0] == "ok" else (0, 0, 300))
		self.assertEqual(get_contract_available_credit_balance(contract.name), 0)

	def test_regularization_and_closure_serialize_without_reopening_contract(self):
		from qota.service_management.doctype.contract_service.contract_service import terminate_service
		from qota.service_management.doctype.service_contract.service_contract import close_contract

		contract, service, _type = self._make_contract_with_service(300)
		bill, _debt = self._make_monthly_dle(contract.name)
		self.pay(contract.name, bill, 300)
		terminate_service(service.name, "2026-02-01", "Verified end of service")
		correction = self.prepare(bill, 250).name
		statuses = self.assert_serialized(
			lambda: frappe.get_doc("Billing Regularization", correction).submit().name,
			lambda: close_contract(contract.name, reason="Verified close"),
		)
		closed = statuses[1] == "ok"
		self.assertEqual(frappe.db.get_value("Service Contract", contract.name, "status"), "Closed" if closed else "Active")
		self.assertEqual(get_contract_available_credit_balance(contract.name), 0 if closed else 50)
		if closed:
			operation = frappe.get_doc("Billing Regularization", correction)
			self.assertEqual(operation.prepare_preview()["ready"], 0)
			self.assertEqual(operation.reload().items[0].result, "Closed Contract")

	def test_monthly_issue_and_period_exclusion_cannot_both_commit(self):
		seed, _service, _type = self._make_contract_with_service(100)
		seed_bill, _debt = self._make_monthly_dle(seed.name)
		cycle = frappe.db.get_value("Monthly Bill", seed_bill, "billing_cycle")
		contract, _service, _type = self._make_contract_with_service(100)
		operation, preview = self.prepare_mode("Period Exclusion", service_contract=contract.name, first_billing_cycle=cycle)
		self.assertEqual(preview["ready"], 1)
		statuses = self.assert_serialized(
			lambda: frappe.get_doc("Billing Regularization", operation.name).submit().name,
			lambda: self._make_monthly_dle(contract.name, commit=False),
		)
		self.assertEqual(frappe.db.count("Monthly Bill", {"service_contract": contract.name, "docstatus": 1}),
			int(statuses[1] == "ok"))
		self.assertEqual(frappe.db.get_value("Billing Regularization", operation.name, "docstatus"),
			int(statuses[0] == "ok"))

	def test_range_exclusion_and_reversal_change_all_period_selectors(self):
		from unittest.mock import patch

		from qota.billing.engine import build_contract_bill_payload
		from qota.billing.tasks import run_monthly_billing_cycle
		from qota.billing.utils import get_billing_gaps, get_missing_periods_for_contract

		seed, _service, _type = self._make_contract_with_service(100)
		jan_bill, _ = self._make_monthly_dle(seed.name)
		feb_bill, _ = self._make_monthly_dle(seed.name, "February", "2026-02-01", "2026-02-28", "2026-03-10")
		cycles = [frappe.db.get_value("Monthly Bill", bill, "billing_cycle") for bill in (jan_bill, feb_bill)]
		contract, _service, _type = self._make_contract_with_service(100)
		for cycle in cycles:
			frappe.db.set_value("Billing Cycle", cycle, "status", "Completed")
		def unresolved(getter):
			return [row["billing_cycle"] for row in getter() if row.get("contract", contract.name) == contract.name
				and row["billing_cycle"] in cycles]
		def selector():
			return get_missing_periods_for_contract(contract.name, "2026-01-01", "2026-02-28")
		self.assertEqual(unresolved(selector), cycles)
		self.assertEqual(unresolved(get_billing_gaps), cycles)
		operation, preview = self.prepare_mode("Period Exclusion", service_contract=contract.name,
			first_billing_cycle=cycles[0], last_billing_cycle=cycles[-1])
		self.assertEqual(preview["ready"], 2)
		operation.submit()
		self.assertEqual(unresolved(selector), [])
		self.assertEqual(unresolved(get_billing_gaps), [])
		with self.assertRaisesRegex(frappe.ValidationError, "excludes this period"):
			self._make_monthly_dle(contract.name, commit=False)
		self.assertEqual(build_contract_bill_payload(contract.name, "2026-01-01", "2026-01-31",
			cycles[0], projection_mode=True)["projection_issue"], "PERIOD_EXCLUDED")
		frappe.db.set_single_value("Billing Settings", "auto_billing_enabled", 1)
		for cycle in cycles:
			frappe.db.set_value("Billing Cycle", cycle, "status", "Pending")
		get_all = frappe.get_all
		def scoped_get_all(doctype, **kwargs):
			filters = kwargs.get("filters") or {}
			if doctype == "Billing Cycle" and filters.get("status") == "Pending":
				kwargs["filters"] = {**filters, "name": ["in", cycles]}
			elif doctype == "Service Contract" and filters.get("status"):
				kwargs["filters"] = {**filters, "name": contract.name}
			return get_all(doctype, **kwargs)
		with (
			patch.object(frappe, "get_all", side_effect=scoped_get_all),
			patch.object(frappe.db, "commit"),
			patch("qota.billing.tasks.today", return_value="2026-03-12"),
		):
			run_monthly_billing_cycle()
		self.assertEqual([frappe.db.get_value("Billing Cycle", cycle, "status") for cycle in cycles], ["Completed"] * 2)
		self.assertEqual(frappe.db.count("Monthly Bill", {"service_contract": contract.name, "docstatus": 1}), 0)
		operation.reverse("Board reopened these periods")
		self.assertEqual(unresolved(selector), cycles)
		self.assertEqual(frappe.db.count("Monthly Bill", {"service_contract": contract.name, "docstatus": 1}), 0)
		self._make_monthly_dle(contract.name, commit=False)
		self.assertEqual(unresolved(selector), cycles[1:])

	def test_billing_continuity_respects_contract_user_permission(self):
		from qota.billing.utils import get_billing_gaps

		seed, _, _ = self._make_contract_with_service(100, commit=False)
		bill, _ = self._make_monthly_dle(seed.name, commit=False)
		cycle = frappe.db.get_value("Monthly Bill", bill, "billing_cycle")
		frappe.db.set_value("Billing Cycle", cycle, "status", "Completed")
		allowed, _, _ = self._make_contract_with_service(100, commit=False)
		restricted, _, _ = self._make_contract_with_service(100, commit=False)
		operator = frappe.get_doc({
			"doctype": "User",
			"email": f"billing-continuity-{self.tag}@example.invalid",
			"first_name": "Billing Operator",
			"user_type": "System User",
			"send_welcome_email": 0,
			"roles": [{"role": "Billing User"}],
		}).insert()
		frappe.get_doc({
			"doctype": "User Permission",
			"user": operator.name,
			"allow": "Service Contract",
			"for_value": allowed.name,
			"apply_to_all_doctypes": 1,
		}).insert()

		def contracts_in_cycle():
			return {row["contract"] for row in get_billing_gaps() if row["billing_cycle"] == cycle}

		self.assertTrue({allowed.name, restricted.name}.issubset(contracts_in_cycle()), "Both contracts have a gap")
		frappe.set_user(operator.name)
		try:
			self.assertFalse(
				frappe.has_permission("Service Contract", "read", doc=restricted.name),
				"Native document read is denied for the restricted contract",
			)
			self.assertEqual(contracts_in_cycle(), {allowed.name})
		finally:
			frappe.set_user("Administrator")
			frappe.db.rollback()

	def test_replacement_restores_and_reuses_original_advance_lot(self):
		from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import get_contract_advance_balance

		contract, _service, _type = self._make_contract_with_service(100)
		receipt = self._deposit_advance(contract.name, 100)
		bill, debt = self._make_monthly_dle(contract.name)
		old_move = frappe.db.get_value("Advance Ledger Entry", {"debt_ledger_entry": debt, "entry_kind": "Debit"},
			["name", "source_credit_entry"], as_dict=True)
		self.assertTrue(old_move and old_move.source_credit_entry)
		operation, preview = self.prepare_mode("Bill Replacement", monthly_bill=bill)
		self.assertEqual(preview["ready"], 1, operation.items[0].result_message)
		operation.submit().reload()
		new_bill = frappe.db.get_value("Monthly Bill", {"amended_from": bill, "docstatus": 1}, "name")
		self.assertTrue(new_bill)
		self.assertEqual(frappe.db.get_value("Monthly Bill", bill, "docstatus"), 2)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "docstatus"), 2)
		self.assertEqual(frappe.db.get_value("Advance Ledger Entry", old_move.name, "is_reversed"), 1)
		new_debt = frappe.db.get_value("Debt Ledger Entry", {"reference_doctype": "Monthly Bill", "reference_name": new_bill}, "name")
		self.assertTrue(frappe.db.exists("Advance Ledger Entry", {"debt_ledger_entry": new_debt,
			"entry_kind": "Debit", "source_credit_entry": old_move.source_credit_entry, "is_reversed": 0}))
		self.assertEqual(get_contract_advance_balance(contract.name), 0)
		self.assertEqual(frappe.db.get_value("Payment Receipt", receipt, "docstatus"), 1)

	def test_price_reduction_creates_credit_after_advance_or_credit_settlement(self):
		from qota.service_management.doctype.contract_service.contract_service import suspend_service

		self.reason = frappe.get_doc({
			"doctype": "Suspension Reason", "reason_name": f"Request {self.tag}",
		}).insert().name
		contract, service, _type = self._make_contract_with_service(300, administrative_reason=self.reason)
		self._deposit_advance(contract.name, 300)
		jan_bill, jan_debt = self._make_monthly_dle(contract.name)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", jan_debt, "advance_applied_amount"), 300)
		feb_bill, feb_debt = self._make_monthly_dle(contract.name, "February", "2026-02-01", "2026-02-28", "2026-03-10")
		suspend_service(service.name, "2026-03-01", "Administrative", administrative_reason=self.reason)
		self.prepare(jan_bill, 0).submit()
		self.assertEqual(get_contract_available_credit_balance(contract.name), 300)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", feb_debt, "outstanding_amount"), 300)
		receipt = frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": contract.name, "payment_date": "2026-03-11",
			"mode_of_payment": "Cash", "payment_items": [{"monthly_bill_group": feb_bill, "amount": 300}],
		}).insert().submit().reload()
		self.assertEqual((receipt.available_credit_applied, receipt.net_cash_retained), (300, 0))
		self.prepare(feb_bill, 250).submit()
		self.assertEqual(get_contract_available_credit_balance(contract.name), 50)
		self.assertEqual(frappe.db.get_value("Contract Service", service.name, "status"), "Suspended")
		self.assertEqual(frappe.db.get_value("Service Contract", contract.name, "status"), "Active")

	def test_paid_and_refinanced_bills_block_replacement_and_keep_refinancing_terms(self):
		for refinanced in (False, True):
			with self.subTest(refinanced=refinanced):
				contract, _service, _type = self._make_contract_with_service(300)
				bill, debt = self._make_monthly_dle(contract.name)
				agreement = None
				if refinanced:
					agreement = self.refinancing(contract.name, debt).submit().reload()
					schedule = [(row.amount, row.due_date) for row in agreement.amortization_schedule]
				else:
					self.pay(contract.name, bill, 300)
				operation, preview = self.prepare_mode("Bill Replacement", monthly_bill=bill)
				self.assertEqual(preview["ready"], 0, operation.items[0].result)
				self.prepare(bill, 350).submit()
				self.prepare(bill, 250).submit()
				self.assertEqual(frappe.db.get_value("Monthly Bill", bill, "grand_total"), 300)
				self.assertEqual(get_contract_available_credit_balance(contract.name), 50)
				if agreement:
					self.assertEqual(agreement.reload().status, "Active")
					self.assertEqual([(row.amount, row.due_date) for row in agreement.amortization_schedule], schedule)

	def test_waiver_preserves_price_and_never_creates_credit_for_waived_amount(self):
		from qota.billing.report.billing_regularizations.billing_regularizations import execute as regularizations
		from qota.collections.report.customer_statement.customer_statement import execute as statement

		contract, _service, _type = self._make_contract_with_service(300)
		bill, debt = self._make_monthly_dle(contract.name)
		waiver, preview = self.prepare_mode("Debt Waiver", debt_ledger_entry=debt, waiver_amount=100)
		self.assertEqual(preview["ready"], 1)
		waiver.submit()
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, ["waived_amount", "outstanding_amount"]), (100, 200))
		self.assertEqual(frappe.db.get_value("Monthly Bill", bill, "grand_total"), 300)
		regularization_rows = regularizations({"service_contract": contract.name, "mode": "Debt Waiver"})[1]
		self.assertEqual([(row.regularization, row.waived_amount) for row in regularization_rows], [(waiver.name, 100)])
		linked_rows = [row for row in statement({"service_contract": contract.name})[1] if row.get("reference") == waiver.name]
		self.assertEqual([(row["reference_doctype"], row["credit"]) for row in linked_rows], [("Billing Regularization", 100)])
		operation = self.prepare(bill, 0)
		self.assertEqual((operation.items[0].debt_reduction, operation.items[0].available_credit), (200, 0))
		operation.submit()
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "outstanding_amount"), 0)
		self.assertEqual(get_contract_available_credit_balance(contract.name), 0)

	def test_reductions_preserve_completed_and_restructured_refinancing(self):
		for prior_status in ("Completed", "Restructured"):
			with self.subTest(prior_status=prior_status):
				contract, _service, _type = self._make_contract_with_service(300)
				invoice, original = self._make_monthly_dle(contract.name)
				agreement = self.refinancing(contract.name, original).submit().reload()
				current = None
				if prior_status == "Completed":
					frappe.get_doc({
						"doctype": "Payment Receipt", "service_contract": contract.name, "payment_date": "2026-02-20",
						"mode_of_payment": "Cash", "refinancing_operation_type": "Early Full Settlement",
						"debt_refinancing": agreement.name,
					}).insert().submit()
				else:
					_feb, new_debt = self._make_monthly_dle(contract.name, "February", "2026-02-01", "2026-02-28", "2026-03-10")
					current = frappe.get_doc({
						"doctype": "Debt Refinancing", "service_contract": contract.name, "is_restructuring": 1,
						"posting_date": "2026-03-11", "start_payment_date": "2026-04-15", "installments": 2,
						"previous_refinancing": agreement.name, "settled_debts": [{"debt_ledger_entry": new_debt}],
					}).insert().submit().reload()
					current_schedule = [(row.amount, row.due_date) for row in current.amortization_schedule]
				self.assertEqual(agreement.reload().status, prior_status)
				settled = [(row.amount, row.status) for row in agreement.amortization_schedule]
				self.prepare(invoice, 250).submit()
				self.assertEqual(get_contract_available_credit_balance(contract.name), 50)
				self.assertEqual(agreement.reload().status, prior_status)
				self.assertEqual([(row.amount, row.status) for row in agreement.amortization_schedule], settled)
				if current:
					self.assertEqual(current.reload().status, "Active")
					self.assertEqual([(row.amount, row.due_date) for row in current.amortization_schedule], current_schedule)

	def test_closed_year_accepts_current_adjustment_but_rejects_replacement(self):
		contract, _service, _type = self._make_contract_with_service(300)
		bill, debt = self._make_monthly_dle(contract.name)
		frappe.db.set_value("Billing Year", "2026", "is_closed", 1)
		try:
			operation, preview = self.prepare_mode("Bill Replacement", monthly_bill=bill)
			self.assertEqual(preview["ready"], 0, operation.items[0].result)
			self.prepare(bill, 250).submit()
			self.assertEqual(frappe.db.get_value("Billing Year", "2026", "is_closed"), 1)
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "outstanding_amount"), 250)
		finally:
			frappe.db.set_value("Billing Year", "2026", "is_closed", 0)

	def _pay_and_regularize_card_surcharge(self, card):
		contract, _, _ = self._make_contract_with_service(300, late_surcharge=True)
		bill, _ = self._make_monthly_dle(contract.name)
		bank = frappe.get_doc({
			"doctype": "Bank Account", "account_name": f"Bank {self.tag}", "bank_name": "Bank",
			"account_number": self.tag, "enabled": 1,
		}).insert()
		terminal = frappe.get_doc({
			"doctype": "POS Terminal", "terminal_name": f"Terminal {self.tag}",
			"terminal_identifier": self.tag, "bank_account": bank.name, "enabled": 1,
		}).insert()
		receipt = frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": contract.name, "payment_date": "2026-02-16",
			"mode_of_payment": "Card" if card == 330 else "Cash and Card", "card_amount": card,
			"pos_terminal": terminal.name, "pos_reference": self.tag,
			"payment_items": [{"monthly_bill_group": bill, "amount": 300}],
		}).insert().submit()
		self.assertEqual(receipt.card_amount, card)
		self.prepare(bill, 350).submit()
		if card < 330:
			self.prepare(bill, 250).submit()
		self.prepare(bill, 0).submit()
		return contract.name

	def test_mixed_receipt_reductions_preserve_cash_and_restricted_credit(self):
		from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import (
			AVAILABLE_CREDIT, get_contract_cash_refundable_breakdown,
		)

		contract = self._pay_and_regularize_card_surcharge(130)
		self.assertEqual(get_contract_available_credit_balance(contract), 330)
		self.assertEqual(get_contract_cash_refundable_breakdown(contract)[AVAILABLE_CREDIT], 200)

		def refund(amount):
			return frappe.get_doc({
				"doctype": "Advance Operation", "operation_type": "Refund", "service_contract": contract,
				"amount": amount, "refund_mode": "Cash", "reason": "Cash portion",
				"authorization_reference": f"REFUND-{self.tag}",
			}).insert().submit()

		with self.assertRaisesRegex(frappe.ValidationError, "cash-refundable"):
			refund(201)
		refund(200)
		self.assertEqual(get_contract_available_credit_balance(contract), 130)
		self.assertEqual(get_contract_cash_refundable_breakdown(contract)[AVAILABLE_CREDIT], 0)

	def test_card_surcharge_credit_retains_its_origin(self):
		contract_name = self._pay_and_regularize_card_surcharge(330)
		lots = frappe.db.get_values("Advance Ledger Entry", {"service_contract": contract_name},
			["amount", "cash_refund_prohibited"])
		self.assertEqual(sorted(lots), [(30, 1), (300, 1)])

	def test_paid_surcharge_reduction_creates_credit_and_paid_increment_has_no_new_mora(self):
		from qota.billing.doctype.service_charge.service_charge import project_monthly_bill_late_surcharges

		contract, _service, _type = self._make_contract_with_service(300, late_surcharge=True)
		bill, debt = self._make_monthly_dle(contract.name)
		self.assertEqual(sum(row["amount"] for row in project_monthly_bill_late_surcharges(debt, "2026-02-16")), 30)
		receipt = frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": contract.name, "payment_date": "2026-02-16",
			"mode_of_payment": "Cash", "payment_items": [{"monthly_bill_group": bill, "amount": 300}],
		}).insert().submit().reload()
		self.assertEqual(receipt.net_cash_retained, 330)
		increase = self.prepare(bill, 350).submit().reload()
		self.assertEqual(increase.items[0].adjustment_kind, "Independent Charge")
		self.assertEqual(project_monthly_bill_late_surcharges(debt, "2026-02-20"), [])
		reduction = self.prepare(bill, 0).submit().reload()
		self.assertEqual(reduction.items[0].late_fee_credit, 30)
		self.assertEqual(sorted(frappe.db.get_values(
			"Advance Ledger Entry", {"service_contract": contract.name}, ["amount", "cash_refund_prohibited"],
		)), [(30, 0), (300, 0)])
		self.assertEqual(get_contract_available_credit_balance(contract.name), 330)
		self.assertEqual(frappe.db.get_value("Payment Receipt", receipt.name, "net_cash_retained"), 330)

	def test_reduction_updates_open_mora_and_preserves_operational_cycle_status(self):
		from qota.billing.doctype.service_charge.service_charge import project_monthly_bill_late_surcharges
		from qota.service_management.doctype.service_status_cycle.service_status_cycle import execute_suspension

		contract, service, _type = self._make_contract_with_service(300, late_surcharge=True)
		bill, debt = self._make_monthly_dle(contract.name)

		def scheduled(day):
			return frappe.get_doc({
				"doctype": "Service Status Cycle", "service_contract": contract.name, "contract_service": service.name,
				"suspension_reason": "Arrears", "suspension_order_date": day, "scheduled_suspension_date": day,
			}).insert().submit()

		first = scheduled("2026-04-06")
		reduction = self.prepare(bill, 250).submit()
		self.assertEqual(first.reload().status, "Cancelled")
		self.assertEqual((first.cancellation_trigger_doctype, first.cancellation_trigger_name), ("Billing Regularization", reduction.name))
		live = project_monthly_bill_late_surcharges(debt, "2026-02-16")
		self.assertEqual(sum(row["amount"] for row in live), 30)
		self.assertEqual({part["service_balance"] for row in live for part in row["breakdown"]}, {250})
		reduction.reverse("Authorized reversal of the correction")
		self.assertEqual(first.reload().status, "Cancelled")
		second = scheduled("2026-04-07")
		execute_suspension(second.name, "2026-04-07", evidence="Confirmed operation")
		self.prepare(bill, 250).submit()
		self.assertEqual(second.reload().status, "Suspension Executed")
		self.assertEqual(frappe.db.get_value("Contract Service", service.name, "status"), "Suspended")

	def test_reserved_proposals_detect_reduction_and_new_obligation_without_rewriting_capture(self):
		from qota.collections.doctype.debt_refinancing.debt_refinancing import StaleRefinancingProposalError
		from qota.common.dates import local_today

		from frappe.utils import add_months

		for target in (250, 350):
			with self.subTest(target=target):
				contract, _service, _type = self._make_contract_with_service(300)
				bill, debt = self._make_monthly_dle(contract.name)
				frappe.db.set_single_value("Collections Settings", {
					"require_down_payment": 1, "down_payment_validity_days": 5,
				})
				current = local_today()
				agreement = frappe.get_doc({
					"doctype": "Debt Refinancing", "service_contract": contract.name,
					"posting_date": current, "start_payment_date": add_months(current, 1),
					"installments": 2, "down_payment": 30,
					"settled_debts": [{"debt_ledger_entry": debt}],
				}).insert().submit().reload()
				self.assertEqual(agreement.status, "Pending Down Payment")
				captured = agreement.settled_debts[0].captured_outstanding_amount
				self.prepare(bill, target).submit()
				self.assertEqual(agreement.reload().settled_debts[0].captured_outstanding_amount, captured)
				self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, ["is_reserved", "outstanding_amount"]),
					(1, min(300, target)))
				with self.assertRaises(StaleRefinancingProposalError):
					frappe.get_doc({
						"doctype": "Payment Receipt", "service_contract": contract.name, "payment_date": current,
						"mode_of_payment": "Cash", "refinancing_operation_type": "Down Payment Formalization",
						"debt_refinancing": agreement.name,
					}).insert().submit()
				self.assertEqual(agreement.reload().status, "Pending Down Payment")

	def test_available_credit_can_fund_entire_refinancing_down_payment(self):
		from frappe.utils import add_months
		from qota.common.dates import local_today

		contract, _service, _type = self._make_contract_with_service(300)
		jan_bill, _ = self._make_monthly_dle(contract.name)
		_feb_bill, feb_debt = self._make_monthly_dle(contract.name, "February", "2026-02-01", "2026-02-28", "2026-03-10")
		self.pay(contract.name, jan_bill, 300)
		self.prepare(jan_bill, 270).submit()
		frappe.db.set_single_value("Collections Settings", {"require_down_payment": 1, "down_payment_validity_days": 5})
		current = local_today()
		agreement = frappe.get_doc({
			"doctype": "Debt Refinancing", "service_contract": contract.name,
			"posting_date": current, "start_payment_date": add_months(current, 1), "installments": 2,
			"down_payment": 30, "settled_debts": [{"debt_ledger_entry": feb_debt}],
		}).insert().submit()
		receipt = frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": contract.name, "payment_date": current,
			"mode_of_payment": "Cash", "refinancing_operation_type": "Down Payment Formalization",
			"debt_refinancing": agreement.name,
		}).insert().submit().reload()
		self.assertEqual((receipt.refinancing_credit_applied, receipt.net_cash_retained), (30, 0))
		self.assertEqual(get_contract_available_credit_balance(contract.name), 0)
		self.assertEqual(agreement.reload().status, "Active")
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", feb_debt, ["paid_amount", "refinanced_amount"]), (30, 270))

	def test_change_in_projected_mora_blocks_down_payment_when_original_obligation_is_unchanged(self):
		from frappe.utils import add_months
		from qota.collections.doctype.debt_refinancing.debt_refinancing import StaleRefinancingProposalError
		from qota.common.dates import local_today

		contract, _service, service_type = self._make_contract_with_service(300, late_surcharge=True)
		_bill, debt = self._make_monthly_dle(contract.name)
		frappe.db.set_single_value("Collections Settings", {"require_down_payment": 1, "down_payment_validity_days": 5})
		current = local_today()
		agreement = frappe.get_doc({
			"doctype": "Debt Refinancing", "service_contract": contract.name,
			"posting_date": current, "start_payment_date": add_months(current, 1), "installments": 2,
			"down_payment": 30, "settled_debts": [{"debt_ledger_entry": debt}], "include_late_payment_surcharges": 1,
		}).insert().submit().reload()
		self.assertGreater(agreement.projected_surcharges_total, 0)
		frappe.get_doc({
			"doctype": "Service Charge Rate", "charge_type": service_type.late_payment_charge_type,
			"calculation_mode": "Daily Fixed Amount", "scope": "Service Type", "service_type": service_type.name,
			"effective_from": "2026-02-14", "amount": 6, "is_active": 1,
		}).insert().submit()
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "outstanding_amount"), 300)
		with self.assertRaises(StaleRefinancingProposalError):
			frappe.get_doc({
				"doctype": "Payment Receipt", "service_contract": contract.name, "payment_date": current,
				"mode_of_payment": "Cash", "refinancing_operation_type": "Down Payment Formalization",
				"debt_refinancing": agreement.name,
			}).insert().submit()
		self.assertEqual(agreement.reload().status, "Pending Down Payment")

	def test_credit_and_debt_cent_block_closure_until_settled_by_receipt(self):
		from qota.common.dates import local_today
		from qota.service_management.doctype.service_contract.service_contract import (
			evaluate_contract_closure,
		)
		from qota.service_management.doctype.contract_service.contract_service import terminate_service
		from qota.service_management.doctype.service_contract.service_contract import close_contract

		contract, service, _type = self._make_contract_with_service(300)
		jan_bill, _ = self._make_monthly_dle(contract.name)
		feb_bill, debt = self._make_monthly_dle(contract.name, "February", "2026-02-01", "2026-02-28", "2026-03-10")
		self.pay(contract.name, jan_bill, 300)
		frappe.db.set_single_value("Collections Settings", "allow_partial_payments", 1)

		def pay_feb(amount):
			return frappe.get_doc({
				"doctype": "Payment Receipt", "service_contract": contract.name, "payment_date": "2026-03-11",
				"mode_of_payment": "Cash", "payment_items": [{"monthly_bill_group": feb_bill, "amount": amount}],
			}).insert().submit().reload()

		pay_feb(299.99)
		terminate_service(service.name, "2026-03-01", "Verified end of service")
		self.prepare(jan_bill, 299.99).submit()
		conditions = evaluate_contract_closure(contract.name, local_today())["conditions"]
		self.assertEqual(conditions["obligations"]["status"], "impediment")
		self.assertEqual(conditions["advances"]["status"], "impediment")
		self.assertEqual(get_contract_available_credit_balance(contract.name), Decimal("0.01"))
		with self.assertRaises(frappe.ValidationError):
			close_contract(contract.name, reason="Both cent balances are outstanding")
		receipt = pay_feb(0.01)
		self.assertEqual((receipt.available_credit_applied, receipt.net_cash_retained), (0.01, 0))
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "outstanding_amount"), 0)
		result = close_contract(contract.name, reason="Conditions satisfied after authorized settlement")
		self.assertEqual(result["end_date"], str(local_today()))
		self.assertTrue(all(condition["ok"] for condition in result["evaluation"]["conditions"].values()))

	def test_monthly_advance_cent_blocks_closure_until_authorized_refund(self):
		from qota.common.dates import local_today
		from qota.service_management.doctype.service_contract.service_contract import (
			evaluate_contract_closure,
		)
		from qota.service_management.doctype.contract_service.contract_service import terminate_service
		from qota.service_management.doctype.service_contract.service_contract import close_contract

		contract, service, _type = self._make_contract_with_service(Decimal("0.01"))
		self._deposit_advance(contract.name, 0.01)
		terminate_service(service.name, "2026-01-01", "No service was accrued")
		state = evaluate_contract_closure(contract.name, local_today())
		self.assertEqual(state["conditions"]["advances"]["status"], "impediment")
		self.assertTrue(all(condition["ok"] for name, condition in state["conditions"].items() if name != "advances"))
		with self.assertRaises(frappe.ValidationError):
			close_contract(contract.name, reason="Verified request")
		refund = frappe.get_doc({
			"doctype": "Advance Operation", "operation_type": "Refund", "service_contract": contract.name,
			"source_balance_type": "Monthly Advance", "amount": Decimal("0.01"), "posting_date": local_today(),
			"reason": "Confirmed subscriber refund", "authorization_reference": "Written subscriber consent",
			"treasury_reference": "Verified refund evidence",
		}).insert().submit()
		self.assertEqual(refund.cash_outflow, 0.01)
		self.assertEqual(close_contract(contract.name, reason="Advance returned")["status"], "Closed")

	def test_tariff_batch_isolates_closed_ambiguous_and_failed_contracts_and_retries(self):
		from unittest.mock import patch

		from qota.billing.doctype.billing_regularization import billing_regularization as workflow
		from qota.service_management.doctype.contract_service.contract_service import terminate_service
		from qota.service_management.doctype.service_contract.service_contract import close_contract

		valid, model, _type = self._make_contract_with_service(300)
		ambiguous, _ = self.use_shared_rate(model)
		closed, closed_service = self.use_shared_rate(model)
		technical, _ = self.use_shared_rate(model)
		bills = {contract.name: self._make_monthly_dle(contract.name, commit=False)[0]
			for contract in (valid, ambiguous, closed, technical)}
		frappe.db.set_value("Monthly Bill", bills[ambiguous.name], "billing_details_json", "{}")
		self.pay(closed.name, bills[closed.name], 300)
		terminate_service(closed_service.name, "2026-02-01", "End of verified service")
		close_contract(closed.name, reason="Closed before the tariff decision")
		rate = frappe.get_doc({
			"doctype": "Service Rate", "rate_name": f"Reviewed batch {self.tag}", "rate_scope": "Standard",
			"service_type": model.service_type, "service_category": model.service_category, "billing_basis": "Flat Rate",
			"effective_from": "2026-01-16", "retroactive_confirmed": 1, "flat_rate_price": 362,
		}).insert().submit()
		name = frappe.db.get_value("Billing Regularization", {"service_rate": rate.name}, "name")
		operation = frappe.get_doc("Billing Regularization", name)
		self.assertEqual(operation.prepare_preview(), {"items": 4, "ready": 2})
		post_contract = workflow.execute_contract

		def simulate_failure(document, items):
			result = post_contract(document, items)
			if items[0].service_contract == technical.name:
				raise RuntimeError("Test rollback after posting the authorized item")
			return result

		with patch.object(workflow, "_queue"), patch.object(workflow, "execute_contract", side_effect=simulate_failure):
			operation.reload().submit()
			workflow.execute_regularization(name)
		results = dict((row.service_contract, row.result) for row in operation.reload().items)
		self.assertEqual(results, {valid.name: "Processed", ambiguous.name: "Historical Inconsistency",
			closed.name: "Closed Contract", technical.name: "Technical Error"})
		self.assertEqual(frappe.db.count("Debt Ledger Entry", {"reference_name": name}), 1)
		with patch.object(workflow, "_queue"):
			operation.retry_execution()
		workflow.execute_regularization(name)
		self.assertEqual(frappe.db.count("Debt Ledger Entry", {"reference_name": name}), 2)
		self.assertEqual(frappe.db.get_value("Billing Regularization Item", {"parent": name,
			"service_contract": technical.name}, "result"), "Processed")
		self.assertEqual(frappe.db.get_value("Service Contract", closed.name, "status"), "Closed")

	def test_one_economic_adjustment_carries_joint_increase_and_decrease_across_services(self):
		import json

		from qota.service_management.doctype.contract_service.contract_service import add_contract_service

		contract, first, _type = self._make_contract_with_service(200)
		_other, model, _other_type = self._make_contract_with_service(100)
		frappe.get_doc({
			"doctype": "Service Rate", "rate_name": f"Additional service {self.tag}",
			"rate_scope": "Individual", "service_type": model.service_type, "service_contract": contract.name,
			"billing_basis": "Flat Rate", "effective_from": "2026-01-01", "flat_rate_price": 100,
		}).insert().submit()
		second = add_contract_service(contract.name, model.service_type, "2026-01-01", "Flat Rate")["name"]
		bill, _debt = self._make_monthly_dle(contract.name)
		op, preview = self.prepare_mode("Billing Adjustment", monthly_bill=bill, target_amount=325,
			recalculate_bill=0, corrected_service_amounts=json.dumps({first.name: 250, second: 75}))
		self.assertEqual(preview["ready"], 1)
		details = json.loads(op.items[0].details)
		self.assertEqual({key: Decimal(value) for key, value in details["corrected_service_nets"].items()},
			{first.name: Decimal(250), second: Decimal(75)})
		op.submit()
		charges = frappe.get_all("Debt Ledger Entry", filters={"reference_name": op.name}, pluck="amount")
		self.assertEqual(charges, [25])
		self.assertEqual(frappe.db.get_value("Monthly Bill", bill, "grand_total"), 300)

	def test_successive_adjustments_preserve_receipt_and_reversible_credit(self):
		contract, _, _ = self._make_contract_with_service(300)
		bill, debt = self._make_monthly_dle(contract.name)
		self.prepare(bill, 350).submit()
		frappe.db.set_single_value("Collections Settings", "allow_partial_payments", 1)
		receipt = self.pay(contract.name, bill, 340)
		self.prepare(bill, 380).submit()
		adjustment = self.prepare(bill, 320)
		row = adjustment.items[0]
		self.assertEqual((row.delta, row.debt_reduction, row.available_credit), (-60, 40, 20))
		adjustment.submit()
		self.assertEqual(get_contract_available_credit_balance(contract.name), 20)
		adjustment.reverse("Reviewed reversal")
		self.assertEqual(get_contract_available_credit_balance(contract.name), 0)
		self.assertEqual(frappe.db.get_value("Payment Receipt", receipt.name, "total_to_pay"), 340)

	def test_general_percentage_applies_only_to_discountable_services(self):
		import json

		from qota.billing.doctype.monthly_bill.monthly_bill import get_effective_surcharge_basis
		from qota.service_management.doctype.contract_service.contract_service import add_contract_service

		contract, first, _ = self._make_contract_with_service(100, allow_discounts=True)
		_, model, _ = self._make_contract_with_service(100)
		frappe.get_doc({
			"doctype": "Service Rate", "rate_name": f"Second service {self.tag}",
			"rate_scope": "Individual", "service_type": model.service_type, "service_contract": contract.name,
			"billing_basis": "Flat Rate", "effective_from": "2026-01-01", "flat_rate_price": 100,
		}).insert().submit()
		second = add_contract_service(contract.name, model.service_type, "2026-01-01", "Flat Rate")["name"]
		rule = frappe.get_doc({
			"doctype": "Discount Rule", "discount_name": f"Discount {self.tag}", "condition_type": "Manual Tag",
			"application_scope": "General", "discount_type": "Percentage", "discount_percentage": 20,
			"is_active": 1,
		}).insert()
		frappe.get_doc({
			"doctype": "Benefit Discount", "discount_rule": rule.name, "service_contract": contract.name,
			"effective_date": "2026-01-01",
		}).insert().submit()
		bill, debt = self._make_monthly_dle(contract.name)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "amount"), 180)
		original = {first.name: 80, second: 100}
		self.assertEqual(get_effective_surcharge_basis(bill)["corrected_service_nets"], original)
		corrected = {first.name: 70, second: 100}
		adjustment, _ = self.prepare_mode(
			"Billing Adjustment", monthly_bill=bill, target_amount=170, recalculate_bill=0,
			corrected_service_amounts=json.dumps(corrected),
		)
		adjustment.submit()
		self.assertEqual(get_effective_surcharge_basis(bill)["corrected_service_nets"], corrected)
		adjustment.reverse("Restore the discounted price")
		self.assertEqual(get_effective_surcharge_basis(bill)["corrected_service_nets"], original)

	def test_effective_projection_preserves_per_service_composition_and_identity(self):
		from qota.billing.doctype.monthly_bill.monthly_bill import (
			apply_effective_regularization_projection,
			get_effective_surcharge_basis,
			revert_effective_regularization_projection,
		)

		contract, first, _ = self._make_contract_with_service(80)
		bill, _ = self._make_monthly_dle(contract.name)
		_, alternate, _ = self._make_contract_with_service(120)
		second = frappe.get_doc({
			"doctype": "Contract Service", "name": f"CS-PROJECTION-{self.tag}",
			"service_contract": contract.name, "service_type": alternate.service_type,
			"status": "Pending Activation", "billing_basis": "Flat Rate",
		})
		second.db_insert()

		def amounts():
			nets = get_effective_surcharge_basis(bill)["corrected_service_nets"]
			return tuple(nets.get(doc.name, Decimal(0)) for doc in (first, second))

		def post(item, version, predecessor, nets):
			return apply_effective_regularization_projection(
				bill, regularization_name=f"Test-{item}", item_name=item, executed_at="2026-12-01",
				target_amount=sum(nets), corrected_service_nets=dict(zip((first.name, second.name), nets)),
				expected_version=version, expected_predecessor=predecessor,
			)

		self.assertEqual(amounts(), (80, 0))
		self.assertEqual(post("A", 0, None, (100, 0))["version"], 1)
		self.assertEqual(amounts(), (100, 0))
		with self.assertRaises(frappe.ValidationError):
			post("A", 0, None, (0, 100))
		self.assertEqual(post("B", 1, ["Test-A", "A"], (0, 120))["version"], 2)
		self.assertEqual(amounts(), (0, 120))
		with self.assertRaises(frappe.ValidationError):
			revert_effective_regularization_projection(
				bill, regularization_name="Test-A", item_name="A", expected_entry_version=1,
			)
		revert_effective_regularization_projection(
			bill, regularization_name="Test-B", item_name="B", expected_entry_version=2,
		)
		self.assertEqual(amounts(), (100, 0))
		revert_effective_regularization_projection(
			bill, regularization_name="Test-A", item_name="A", expected_entry_version=1,
		)
		self.assertEqual(amounts(), (80, 0))
		with self.assertRaises(frappe.ValidationError):
			post("B", 4, None, (100, 0))

	def test_desk_submission_preserves_review_with_decimal_amount_and_due_date(self):
		contract, _, _ = self._make_contract_with_service(300)
		bill, _ = self._make_monthly_dle(contract.name)
		self.pay(contract.name, bill, 300)
		draft = self.prepare(bill, 310.05)
		payload = frappe.parse_json(frappe.as_json(draft.as_dict()))
		payload["target_amount"] = 310.05
		payload["independent_due_date"] = "2026-12-15"
		posted = frappe.get_doc(payload).submit()
		self.assertEqual(posted.status, "Executed")
		self.assertEqual(posted.items[0].delta, 10.05)

	def test_regularization_credit_invalidates_old_receipt_and_blocks_source_reversal(self):
		from qota.collections.doctype.payment_receipt.payment_receipt import cancel_payment_receipt_with_reason

		contract, _, _ = self._make_contract_with_service(300)
		first, _ = self._make_monthly_dle(contract.name)
		second, debt = self._make_monthly_dle(contract.name, "February", "2026-02-01", "2026-02-28", "2026-03-10")
		self.pay(contract.name, first, 300)
		receipt = frappe.get_doc({
			"doctype": "Payment Receipt", "service_contract": contract.name, "payment_date": "2026-03-11",
			"mode_of_payment": "Cash", "payment_items": [{"monthly_bill_group": second, "amount": 300}],
		}).insert()
		correction = self.prepare(first, 200).submit()
		self.assertEqual(get_contract_available_credit_balance(contract.name), 100)
		with self.assertRaisesRegex(frappe.ValidationError, "receipt changed"):
			receipt.submit()
		receipt.reload().save().submit().reload()
		self.assertEqual((receipt.available_credit_applied, receipt.net_cash_retained), (100, 200))
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "outstanding_amount"), 0)
		with self.assertRaisesRegex(frappe.ValidationError, "consumed"):
			correction.reverse("Attempt to reverse a spent credit")
		cancel_payment_receipt_with_reason(receipt.name, "Restore credit from this receipt", request_id=frappe.generate_hash(length=24))
		self.assertEqual(get_contract_available_credit_balance(contract.name), 100)
		correction.reload().reverse("Reverse credit after restoring the lot")
		self.assertEqual(get_contract_available_credit_balance(contract.name), 0)

	def test_individual_dles_under_consolidated_mode_keep_dates_and_independent_lifecycle(self):
		from unittest.mock import patch

		from qota.billing.doctype.billing_regularization.billing_regularization import execute_regularization_contract
		from qota.billing.report.billing_and_collections.billing_and_collections import get_data as billing_report
		from qota.collections.doctype.payment_receipt.payment_receipt import get_receipt_context
		from qota.collections.report.aging_report.aging_report import get_data as aging_report
		from qota.service_management.doctype.service_status_cycle.service_status_cycle import evaluate_service_suspension_eligibility

		contract, service, service_type = self._make_contract_with_service(300, late_surcharge=True)
		first, _ = self._make_monthly_dle(contract.name)
		second, _ = self._make_monthly_dle(contract.name, "February", "2026-02-01", "2026-02-28", "2026-03-10")
		third, _ = self._make_monthly_dle(contract.name, "March", "2026-03-01", "2026-03-31", "2026-04-10")
		original_receipt = self.pay(contract.name, first, 300)
		frappe.db.set_single_value("Billing Settings", "regularization_charge_mode", "Consolidated")
		try:
			rate = frappe.get_doc({
				"doctype": "Service Rate", "rate_name": f"Consolidated {self.tag}",
				"rate_scope": "Individual", "service_type": service_type.name,
				"contract_service": service.name, "billing_basis": "Flat Rate",
				"effective_from": "2026-01-01", "flat_rate_price": 350, "retroactive_confirmed": 1,
			}).insert().submit()
			name = frappe.db.get_value("Billing Regularization", {"service_rate": rate.name}, "name")
			change = frappe.get_doc("Billing Regularization", name)
			change.independent_due_date = "2026-12-15"
			change.save()
			self.assertEqual(change.prepare_preview()["ready"], 3)
			with patch("qota.billing.doctype.billing_regularization.billing_regularization._queue"):
				change.reload().submit()
			self.assertEqual(execute_regularization_contract(change.name, contract.name), ["Processed"] * 3)
			self.assertEqual(execute_regularization_contract(change.name, contract.name), ["Processed"] * 3)
			charges = frappe.get_all(
				"Debt Ledger Entry",
				filters={"reference_name": change.name},
				fields=["name", "amount", "outstanding_amount", "due_date", "monthly_bill", "is_independent_charge", "billing_period"],
			)
			self.assertEqual(len(charges), 3)
			by_bill = {row.monthly_bill: row for row in charges}
			self.assertEqual(
				{bill: (str(row.due_date), row.is_independent_charge, row.amount, row.billing_period) for bill, row in by_bill.items()},
				{
					first: ("2026-12-15", 1, 50, "01-2026"),
					second: ("2026-03-10", 0, 50, "02-2026"),
					third: ("2026-04-10", 0, 50, "03-2026"),
				},
			)
			context = get_receipt_context(contract.name, "2026-03-15")
			self.assertEqual(context["regularization_charge_mode"], "Consolidated")
			monthly = {line.get("monthly_bill_group"): line["amount"] for line in context["payment_lines"]}
			self.assertEqual(monthly, {second: 350, third: 350, None: 50})
			reg_line = next(line for line in context["payment_lines"] if line.get("regularization_group") == change.name)
			self.assertEqual(reg_line["amount"], 50)
			self.assertEqual(sum(context["projected_late_surcharges"].values()), 25)

			suspension = evaluate_service_suspension_eligibility(
				service.name, "Arrears", eval_date="2026-03-15", check_schedule_rules=False, economic_only=True,
			)
			self.assertTrue(suspension["eligible"])
			self.assertEqual(suspension["metrics"]["monthly_amount"], 350)
			self.assertIn(by_bill[second].name, [item["debt_ledger_entry"] for item in suspension["captured_obligations"]])
			self.assertNotIn(by_bill[first].name, [item["debt_ledger_entry"] for item in suspension["captured_obligations"]])

			aging = next(row for row in aging_report({"to_date": "2026-03-15"}) if row["contract"] == contract.name)
			self.assertEqual((aging["overdue_total"], aging["not_due"]), (350, 400))
			ledger_report = {row["period"]: row for row in billing_report({"fiscal_year": "2026"})}
			self.assertGreaterEqual(ledger_report["2026-01"]["adjustments"], 50)
			self.assertGreaterEqual(ledger_report["2026-02"]["adjustments"], 50)
			self.assertGreaterEqual(ledger_report["2026-03"]["adjustments"], 50)

			frappe.get_doc({
				"doctype": "Payment Receipt Adjustment", "payment_receipt": original_receipt.name,
				"actual_delivered_amount": original_receipt.net_cash_retained + 325,
				"reason": "Verified overpayment on original receipt",
			}).insert().submit()
			receipt = frappe.get_doc({
				"doctype": "Payment Receipt", "service_contract": contract.name, "payment_date": "2026-03-10",
				"mode_of_payment": "Cash", "payment_items": [{"monthly_bill_group": second, "amount": 350}],
			}).insert().submit()
			self.assertEqual(receipt.total_to_pay, 350)
			self.assertEqual((receipt.available_credit_applied, receipt.net_cash_retained), (325, 25))
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", by_bill[second].name, "outstanding_amount"), 0)
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", by_bill[first].name, "outstanding_amount"), 50)
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", by_bill[third].name, "outstanding_amount"), 50)
			cancel_payment_receipt_with_reason(
				receipt.name, "Verified erroneous selection", request_id=frappe.generate_hash(length=24)
			)
			self.assertEqual(get_contract_available_credit_balance(contract.name), 325)
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", by_bill[second].name, "outstanding_amount"), 50)

			reduction = self.prepare(second, 10)
			self.assertEqual(reduction.items[0].debt_reduction, 340)
			reduction.submit()
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", by_bill[second].name, "adjustment_credit_amount"), 40)
			frappe.get_doc({
				"doctype": "Payment Receipt", "service_contract": contract.name, "payment_date": "2026-03-11",
				"mode_of_payment": "Cash", "payment_items": [{"regularization_group": change.name, "amount": 50}],
			}).insert().submit()
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", by_bill[first].name, "outstanding_amount"), 0)
			reduction.reverse("Review corrected allocation")
			self.assertEqual(
				{bill: frappe.db.get_value("Debt Ledger Entry", row.name, "outstanding_amount") for bill, row in by_bill.items()},
				{first: 0, second: 50, third: 50},
			)
		finally:
			frappe.db.set_single_value("Billing Settings", "regularization_charge_mode", "Per Period")

	def _make_three_paid_metered_months_and_regularization(self, *, late_surcharge=False):
		"""Create 3 paid Metered bills (10, 15, 20 m3) and a retroactive rate adding +100, +150, +200 = 450."""
		from unittest.mock import patch
		from uuid import uuid4

		from qota.billing.doctype.billing_regularization.billing_regularization import execute_regularization_contract
		from qota.service_management.doctype.contract_service.contract_service import activate_service

		seed_contract, _seed_svc, service_type = self._make_contract_with_service(100, late_surcharge=late_surcharge)
		party = frappe.db.get_value("Service Contract", seed_contract.name, "subscriber")
		premises = frappe.get_doc({
			"doctype": "Premises", "sector": f"Met-{self.tag}", "block": uuid4().hex[:6], "house_number": "1",
		}).insert()
		cat_name = frappe.get_doc({
			"doctype": "Service Category", "service_name": f"Metered {self.tag}",
			"members": [{"service_type": service_type.name, "billing_basis": "Metered"}],
		}).insert().name
		frappe.get_doc({
			"doctype": "Service Rate", "rate_name": f"MetBase-{self.tag}", "rate_scope": "Standard",
			"service_type": service_type.name, "service_category": cat_name, "billing_basis": "Metered",
			"effective_from": "2025-12-01", "fixed_charge": 0, "min_consumption": 0,
			"metered_calculation_method": "Progressive Tiered",
			"ranges": [{"from_unit": 0, "to_unit": 0, "price_per_unit": 10}],
		}).insert().submit()
		contract = frappe.get_doc({
			"doctype": "Service Contract", "subscriber": party, "premises": premises.name, "start_date": "2026-01-01",
			"service_category": cat_name,
		}).insert().submit()
		cs = frappe.get_doc("Contract Service", {"service_contract": contract.name, "service_type": service_type.name})
		activate_service(cs.name, "2026-01-01", meter_id=f"MTR-{self.tag}", initial_reading=0)
		cs.reload()

		if not frappe.db.exists("Billing Year", "2026"):
			frappe.get_doc({
				"doctype": "Billing Year", "year_name": "2026",
				"start_date": "2026-01-01", "end_date": "2026-12-31",
			}).insert()
		periods = [
			("January", "2026-01-01", "2026-01-31", "2026-02-10", 10),
			("February", "2026-02-01", "2026-02-28", "2026-03-10", 25),
			("March", "2026-03-01", "2026-03-31", "2026-04-10", 45),
		]
		bills = []
		for month, start, end, due, reading in periods:
			cycle = frappe.db.get_value(
				"Billing Cycle", {"fiscal_year": "2026", "fiscal_month": month, "docstatus": ["!=", 2]}, "name"
			)
			if not cycle:
				cy = frappe.get_doc({
					"doctype": "Billing Cycle", "fiscal_year": "2026", "fiscal_month": month,
					"billing_basis": "All", "start_date": start, "end_date": end, "posting_date": end,
				}).insert()
				cy.db_set("docstatus", 1)
				cycle = cy.name
			reading_dt = frappe.utils.add_days(end, 1)
			frappe.get_doc({
				"doctype": "Meter Reading", "contract_service": cs.name, "billing_cycle": cycle,
				"reading_type": "Periodic", "reading_date": reading_dt, "current_reading": reading,
			}).insert().submit()
			bill_dt = frappe.utils.add_days(end, 6)
			mb = frappe.get_doc({
				"doctype": "Monthly Bill", "service_contract": contract.name, "billing_cycle": cycle,
				"fiscal_year": "2026", "fiscal_month": month, "start_date": start, "end_date": end,
				"posting_date": bill_dt,
			}).insert()
			mb.submit()
			dle = frappe.db.get_value("Debt Ledger Entry", {"reference_doctype": "Monthly Bill", "reference_name": mb.name}, "name")
			frappe.db.set_value("Debt Ledger Entry", dle, "due_date", due)
			self.pay(contract.name, mb.name, mb.grand_total)
			bills.append(mb.name)

		rate = frappe.get_doc({
			"doctype": "Service Rate", "rate_name": f"MetRetro-{self.tag}", "rate_scope": "Standard",
			"service_type": service_type.name, "service_category": cat_name, "billing_basis": "Metered",
			"effective_from": "2026-01-01", "fixed_charge": 0, "min_consumption": 0,
			"metered_calculation_method": "Progressive Tiered", "retroactive_confirmed": 1,
			"ranges": [{"from_unit": 0, "to_unit": 0, "price_per_unit": 20}],
		}).insert().submit()
		reg_name = frappe.db.get_value("Billing Regularization", {"service_rate": rate.name}, "name")
		reg = frappe.get_doc("Billing Regularization", reg_name)
		reg.independent_due_date = "2026-12-15"
		reg.save()
		self.assertEqual(reg.prepare_preview()["ready"], 3)
		with patch("qota.billing.doctype.billing_regularization.billing_regularization._queue"):
			reg.reload().submit()
		self.assertEqual(execute_regularization_contract(reg.name, contract.name), ["Processed"] * 3)
		dles = frappe.get_all(
			"Debt Ledger Entry",
			filters={"reference_name": reg.name, "docstatus": ["!=", 2]},
			fields=["name", "billing_period", "monthly_bill", "amount", "outstanding_amount", "is_independent_charge"],
			order_by="billing_period asc",
		)
		return contract, cs, bills, reg, dles

	def test_consolidated_operational_grouping_fifo_by_origin_period_and_mode_toggle(self):
		from qota.collections.doctype.payment_receipt.payment_receipt import (
			cancel_payment_receipt_with_reason,
			get_receipt_context,
		)

		contract, _cs, bills, reg, dles = self._make_three_paid_metered_months_and_regularization()
		self.assertEqual(
			[(d.billing_period, d.amount, d.is_independent_charge) for d in dles],
			[("01-2026", 100, 1), ("02-2026", 150, 1), ("03-2026", 200, 1)],
		)
		jan_dle, feb_dle, mar_dle = [d.name for d in dles]

		try:
			# 1. Consolidated mode presents one grouped operational line of 450 without touching DLEs
			frappe.db.set_single_value("Billing Settings", "regularization_charge_mode", "Consolidated")
			ctx_cons = get_receipt_context(contract.name, "2026-04-15")
			self.assertEqual(ctx_cons["regularization_charge_mode"], "Consolidated")
			self.assertEqual(len(ctx_cons["payment_lines"]), 1)
			line = ctx_cons["payment_lines"][0]
			self.assertEqual((line["regularization_group"], line["amount"], line["billing_period"]),
				(reg.name, 450, "01-2026 .. 03-2026"))

			# 2. Switching to Per Period shows 3 individual lines with zero DLE mutations
			frappe.db.set_single_value("Billing Settings", "regularization_charge_mode", "Per Period")
			ctx_per = get_receipt_context(contract.name, "2026-04-15")
			self.assertEqual(ctx_per["regularization_charge_mode"], "Per Period")
			self.assertEqual(
				[(r["debt_id"], r["billing_period"], r["amount"], r["regularization_group"]) for r in ctx_per["payment_lines"]],
				[(jan_dle, "01-2026", 100, None), (feb_dle, "02-2026", 150, None), (mar_dle, "03-2026", 200, None)],
			)

			# 3. Chronological order blocks paying March while January/February are unpaid
			with self.assertRaisesRegex(frappe.ValidationError, "Settle older"):
				frappe.get_doc({
					"doctype": "Payment Receipt", "service_contract": contract.name, "payment_date": "2026-04-15",
					"mode_of_payment": "Cash", "payment_items": [{"debt_ledger_entry": mar_dle, "amount": 200}],
				}).insert()

			# 4. Correcting ONLY February independently updates Feb DLE and dynamic Consolidated sum without altering Jan/Mar
			feb_corr = self.prepare(bills[1], 200).submit()  # Feb was 150 orig + 150 adj = 300 -> down to 200 (-100)
			self.assertEqual(
				[frappe.db.get_value("Debt Ledger Entry", n, "outstanding_amount") for n in (jan_dle, feb_dle, mar_dle)],
				[100, 50, 200],
			)
			frappe.db.set_single_value("Billing Settings", "regularization_charge_mode", "Consolidated")
			self.assertEqual(get_receipt_context(contract.name, "2026-04-15")["payment_lines"][0]["amount"], 350)
			feb_corr.reverse("Restore February regularization for payment test")
			self.assertEqual(get_receipt_context(contract.name, "2026-04-15")["payment_lines"][0]["amount"], 450)

			# 5. Partial payment of 220 on Consolidated group distributes strictly Jan (100) -> Feb (120) -> Mar (0)
			frappe.db.set_single_value("Collections Settings", "allow_partial_payments", 1)
			pr = frappe.get_doc({
				"doctype": "Payment Receipt", "service_contract": contract.name, "payment_date": "2026-04-15",
				"mode_of_payment": "Cash", "payment_items": [{"regularization_group": reg.name, "amount": 220}],
			}).insert().submit().reload()
			self.assertEqual(
				[(i.debt_ledger_entry, i.amount, i.regularization_group) for i in pr.payment_items],
				[(jan_dle, 100, reg.name), (feb_dle, 120, reg.name)],
			)
			self.assertEqual(
				[frappe.db.get_value("Debt Ledger Entry", n, ["status", "outstanding_amount"]) for n in (jan_dle, feb_dle, mar_dle)],
				[("Paid", 0), ("Partially Paid", 30), ("Unpaid", 200)],
			)

			# 6. Toggling Per Period / Consolidated after partial payment reflects exact remaining balances
			self.assertEqual(
				(get_receipt_context(contract.name, "2026-04-15")["payment_lines"][0]["amount"],
				 get_receipt_context(contract.name, "2026-04-15")["payment_lines"][0]["billing_period"]),
				(230, "02-2026 .. 03-2026"),
			)
			frappe.db.set_single_value("Billing Settings", "regularization_charge_mode", "Per Period")
			self.assertEqual(
				[(r["debt_id"], r["amount"]) for r in get_receipt_context(contract.name, "2026-04-15")["payment_lines"]],
				[(feb_dle, 30), (mar_dle, 200)],
			)

			# 7. Reversing the receipt restores all 3 individual DLEs cleanly
			cancel_payment_receipt_with_reason(pr.name, "Reversal of grouped partial payment", request_id=frappe.generate_hash(length=24))
			self.assertEqual(
				[frappe.db.get_value("Debt Ledger Entry", n, "outstanding_amount") for n in (jan_dle, feb_dle, mar_dle)],
				[100, 150, 200],
			)
		finally:
			frappe.db.set_single_value("Billing Settings", "regularization_charge_mode", "Per Period")
			frappe.db.set_single_value("Collections Settings", "allow_partial_payments", 0)

	def test_allow_partial_payments_independent_of_available_credit_across_modes_and_surcharges(self):
		from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import record_available_credit
		from qota.collections.doctype.payment_receipt.payment_receipt import (
			cancel_payment_receipt_with_reason,
			get_receipt_context,
		)
		from qota.collections.report.customer_statement.customer_statement import execute as customer_statement

		contract, _cs, _bills, reg, dles = self._make_three_paid_metered_months_and_regularization()
		jan_dle, feb_dle, mar_dle = [d.name for d in dles]
		record_available_credit(
			contract.name, Decimal("180.00"), "Billing Regularization Credit",
			"Billing Regularization", reg.name, reason="Seed available credit for policy matrix",
		)
		frappe.db.set_single_value("Collections Settings", {
			"allow_partial_payments": 0, "available_credit_application": "Automatic",
		})
		frappe.db.set_single_value("Billing Settings", "regularization_charge_mode", "Consolidated")
		try:
			# Case 1: Cash-only partial (Manual 0 credit) rejected when allow_partial_payments == 0
			frappe.db.set_single_value("Collections Settings", "available_credit_application", "Manual")
			with self.assertRaisesRegex(frappe.ValidationError, "Partial payments are disabled"):
				frappe.get_doc({
					"doctype": "Payment Receipt", "service_contract": contract.name, "payment_date": "2026-04-15",
					"mode_of_payment": "Cash", "requested_available_credit": 0,
					"payment_items": [{"regularization_group": reg.name, "amount": 180}],
				}).insert()

			# Case 2: Manual partial credit-only (100 credit, 0 cash) ALLOWED even when allow_partial_payments == 0
			pr_man = frappe.get_doc({
				"doctype": "Payment Receipt", "service_contract": contract.name, "payment_date": "2026-04-15",
				"mode_of_payment": "Cash", "requested_available_credit": 100,
				"payment_items": [{"regularization_group": reg.name, "amount": 100}],
			}).insert().submit().reload()
			self.assertEqual((pr_man.available_credit_applied, pr_man.net_cash_retained), (100, 0))
			cancel_payment_receipt_with_reason(pr_man.name, "Restore credit for automatic matrix", request_id=frappe.generate_hash(length=24))

			# Case 3: Automatic credit-only partial (180 credit, 0 cash) ALLOWED on 450 Consolidated group
			frappe.db.set_single_value("Collections Settings", "available_credit_application", "Automatic")
			pr_cred = frappe.get_doc({
				"doctype": "Payment Receipt", "service_contract": contract.name, "payment_date": "2026-04-15",
				"mode_of_payment": "Cash", "payment_items": [{"regularization_group": reg.name, "amount": 180}],
			}).insert().submit().reload()
			self.assertEqual((pr_cred.available_credit_applied, pr_cred.net_cash_retained), (180, 0))
			self.assertEqual(
				[frappe.db.get_value("Debt Ledger Entry", n, "outstanding_amount") for n in (jan_dle, feb_dle, mar_dle)],
				[0, 70, 200],
			)
			self.assertEqual(get_receipt_context(contract.name, "2026-04-15")["payment_lines"][0]["amount"], 270)
			cancel_payment_receipt_with_reason(pr_cred.name, "Restore credit for cash+partial rejection checks", request_id=frappe.generate_hash(length=24))

			# Case 4: Credit 180 + Cash 50 = 230 < 450 REJECTED when allow_partial_payments == 0
			with self.assertRaisesRegex(frappe.ValidationError, "Partial payments are disabled"):
				frappe.get_doc({
					"doctype": "Payment Receipt", "service_contract": contract.name, "payment_date": "2026-04-15",
					"mode_of_payment": "Cash", "payment_items": [{"regularization_group": reg.name, "amount": 230}],
				}).insert()

			# Case 5: Crucial grouped-unit case — Credit 180 + Cash 70 = 250 (exact Jan 100 + Feb 150, leaving Mar 200) REJECTED in Consolidated mode!
			with self.assertRaisesRegex(frappe.ValidationError, "Partial payments are disabled"):
				frappe.get_doc({
					"doctype": "Payment Receipt", "service_contract": contract.name, "payment_date": "2026-04-15",
					"mode_of_payment": "Cash", "payment_items": [{"regularization_group": reg.name, "amount": 250}],
				}).insert()

			# Case 6: In Per Period mode, Jan (100) + Feb (150) = 250 (180 credit + 70 cash) IS ALLOWED because each period is its own 100% settled unit
			frappe.db.set_single_value("Billing Settings", "regularization_charge_mode", "Per Period")
			pr_per = frappe.get_doc({
				"doctype": "Payment Receipt", "service_contract": contract.name, "payment_date": "2026-04-15",
				"mode_of_payment": "Cash",
				"payment_items": [
					{"debt_ledger_entry": jan_dle, "amount": 100},
					{"debt_ledger_entry": feb_dle, "amount": 150},
				],
			}).insert().submit().reload()
			self.assertEqual((pr_per.available_credit_applied, pr_per.net_cash_retained), (180, 70))
			cancel_payment_receipt_with_reason(pr_per.name, "Restore credit for full Consolidated settlement", request_id=frappe.generate_hash(length=24))

			# Case 7: Full Consolidated settlement (180 credit + 270 cash = 450) ALLOWED
			frappe.db.set_single_value("Billing Settings", "regularization_charge_mode", "Consolidated")
			pr_full = frappe.get_doc({
				"doctype": "Payment Receipt", "service_contract": contract.name, "payment_date": "2026-04-15",
				"mode_of_payment": "Cash", "payment_items": [{"regularization_group": reg.name, "amount": 450}],
			}).insert().submit().reload()
			self.assertEqual((pr_full.available_credit_applied, pr_full.net_cash_retained), (180, 270))
			self.assertEqual(
				[frappe.db.get_value("Debt Ledger Entry", n, "outstanding_amount") for n in (jan_dle, feb_dle, mar_dle)],
				[0, 0, 0],
			)

			# Case 8: Overdue bill (300) + Late Surcharge (30) with 180 Available Credit & allow_partial_payments == 0
			# Plus regression check for Customer Statement running balance reconciliation with materialized surcharges
			c2, _s2, _t2 = self._make_contract_with_service(300, late_surcharge=True)
			bill2, debt2 = self._make_monthly_dle(c2.name)
			record_available_credit(
				c2.name, Decimal("180.00"), "Billing Regularization Credit",
				"Billing Regularization", reg.name, reason="Credit for overdue surcharge test",
			)
			# 160 bill + 30 surcharge = 190 (180 credit + 10 cash) -> REJECTED because 10 cash > 0 with unpaid bill balance
			with self.assertRaisesRegex(frappe.ValidationError, "Partial payments are disabled"):
				frappe.get_doc({
					"doctype": "Payment Receipt", "service_contract": c2.name, "payment_date": "2026-02-16",
					"mode_of_payment": "Cash", "payment_items": [{"monthly_bill_group": bill2, "amount": 160}],
				}).insert()

			# 150 bill + 30 surcharge = 180 (180 credit + 0 cash) -> ALLOWED!
			pr_late = frappe.get_doc({
				"doctype": "Payment Receipt", "service_contract": c2.name, "payment_date": "2026-02-16",
				"mode_of_payment": "Cash", "payment_items": [{"monthly_bill_group": bill2, "amount": 150}],
			}).insert().submit().reload()
			self.assertEqual((pr_late.available_credit_applied, pr_late.surcharge_credit_applied, pr_late.net_cash_retained),
				(180, 30, 0))
			self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt2, "outstanding_amount"), 150)

			# Verify Customer Statement running balance reconciles exactly with Emitted Debt Balance (150.00)
			_cols, stmt_rows, _msg, _chart, stmt_summary = customer_statement({"service_contract": c2.name})
			emitted_summary = next(s["value"] for s in stmt_summary if s["label"] == "Emitted Debt Balance")
			self.assertEqual(emitted_summary, 150.0)
			self.assertEqual(stmt_rows[-1]["balance"], 150.0)
		finally:
			frappe.db.set_single_value("Billing Settings", "regularization_charge_mode", "Per Period")
			frappe.db.set_single_value("Collections Settings", {
				"allow_partial_payments": 0, "available_credit_application": "Automatic",
			})

	def test_refinancing_independent_regularization_dles_and_reversal(self):
		from unittest.mock import patch

		from qota.billing.doctype.billing_regularization.billing_regularization import execute_regularization_contract
		from qota.collections.doctype.debt_refinancing.debt_refinancing import get_eligible_obligations_for_refinancing

		contract, service, service_type = self._make_contract_with_service(300)
		first, _ = self._make_monthly_dle(contract.name)
		second, _ = self._make_monthly_dle(contract.name, "February", "2026-02-01", "2026-02-28", "2026-03-10")
		frappe.db.set_single_value("Billing Settings", "regularization_charge_mode", "Consolidated")
		try:
			rate = frappe.get_doc({
				"doctype": "Service Rate", "rate_name": f"Refinanced individual {self.tag}",
				"rate_scope": "Individual", "service_type": service_type.name,
				"contract_service": service.name, "billing_basis": "Flat Rate",
				"effective_from": "2026-01-01", "flat_rate_price": 350, "retroactive_confirmed": 1,
			}).insert().submit()
			name = frappe.db.get_value("Billing Regularization", {"service_rate": rate.name}, "name")
			change = frappe.get_doc("Billing Regularization", name)
			self.assertEqual(change.prepare_preview()["ready"], 2)
			with patch("qota.billing.doctype.billing_regularization.billing_regularization._queue"):
				change.reload().submit()
			execute_regularization_contract(change.name, contract.name)

			charges = frappe.get_all(
				"Debt Ledger Entry",
				filters={"reference_name": change.name},
				fields=["name", "monthly_bill", "billing_period", "amount"],
				order_by="billing_period asc",
			)
			self.assertEqual(len(charges), 2)
			quote = get_eligible_obligations_for_refinancing(contract.name, evaluation_date="2026-03-15")
			eligible_map = {row.name: row for row in quote["obligations"]}
			self.assertTrue(all(c.name in eligible_map and eligible_map[c.name].outstanding_amount == 50 for c in charges))

			refinancing = frappe.get_doc({
				"doctype": "Debt Refinancing", "service_contract": contract.name, "posting_date": "2026-03-15",
				"start_payment_date": "2026-04-15", "installments": 4, "include_late_payment_surcharges": 0,
				"down_payment": 0, "settled_debts": [{"debt_ledger_entry": c.name} for c in charges],
			}).insert().submit().reload()
			self.assertEqual(refinancing.status, "Active")
			self.assertEqual(
				[frappe.db.get_value("Debt Ledger Entry", c.name, ["outstanding_amount", "refinanced_amount"]) for c in charges],
				[(0, 50), (0, 50)],
			)
			refinancing.cancel()
			self.assertEqual(
				[frappe.db.get_value("Debt Ledger Entry", c.name, ["outstanding_amount", "refinanced_amount"]) for c in charges],
				[(50, 0), (50, 0)],
			)
		finally:
			frappe.db.set_single_value("Billing Settings", "regularization_charge_mode", "Per Period")

	def test_concurrent_retries_post_individual_idempotent_obligations(self):
		from unittest.mock import patch

		from qota.billing.doctype.billing_regularization.billing_regularization import execute_regularization_contract

		contract, service, service_type = self._make_contract_with_service(300)
		self._make_monthly_dle(contract.name)
		self._make_monthly_dle(contract.name, "February", "2026-02-01", "2026-02-28", "2026-03-10")
		frappe.db.set_single_value("Billing Settings", "regularization_charge_mode", "Consolidated")
		try:
			rate = frappe.get_doc({
				"doctype": "Service Rate", "rate_name": f"Concurrent individual {self.tag}",
				"rate_scope": "Individual", "service_type": service_type.name,
				"contract_service": service.name, "billing_basis": "Flat Rate",
				"effective_from": "2026-01-01", "flat_rate_price": 350, "retroactive_confirmed": 1,
			}).insert().submit()
			name = frappe.db.get_value("Billing Regularization", {"service_rate": rate.name}, "name")
			change = frappe.get_doc("Billing Regularization", name)
			self.assertEqual(change.prepare_preview()["ready"], 2)
			with patch("qota.billing.doctype.billing_regularization.billing_regularization._queue"):
				change.reload().submit()

			def execute_again():
				return execute_regularization_contract(name, contract.name)

			self.assertEqual(self.race(execute_again, execute_again), ["ok", "ok"])
			charges = frappe.get_all("Debt Ledger Entry", filters={"reference_name": name}, fields=["name", "amount"])
			self.assertEqual(len(charges), 2)
			self.assertEqual(sorted(c.amount for c in charges), [50, 50])
		finally:
			frappe.db.set_single_value("Billing Settings", "regularization_charge_mode", "Per Period")

	def test_cumulative_retroactive_rates_manual_guard_individual_closure_and_delinquency_notice(self):
		from unittest.mock import patch

		from qota.billing.doctype.billing_regularization.billing_regularization import execute_regularization_contract

		# 1. Cumulative retroactive rates: 300 -> 360 (+60) -> 320 (-40), net = 320, no double-charging
		contract, service, service_type = self._make_contract_with_service(300)
		bill, debt = self._make_monthly_dle(contract.name)
		r1 = frappe.get_doc({
			"doctype": "Service Rate", "rate_name": f"Retro1-{self.tag}", "rate_scope": "Individual",
			"service_type": service_type.name, "contract_service": service.name, "billing_basis": "Flat Rate",
			"effective_from": "2026-01-01", "flat_rate_price": 360, "retroactive_confirmed": 1,
		}).insert().submit()
		op1 = frappe.get_doc("Billing Regularization", frappe.db.get_value("Billing Regularization", {"service_rate": r1.name}, "name"))
		self.assertEqual(op1.prepare_preview()["ready"], 1)
		with patch("qota.billing.doctype.billing_regularization.billing_regularization._queue"):
			op1.reload().submit()
		execute_regularization_contract(op1.name, contract.name)
		op1.db_set("status", "Executed", update_modified=False)
		self.assertEqual(op1.reload().items[0].delta, 60)

		# Second retroactive Individual rate starting later closes r1.effective_to automatically
		r2 = frappe.get_doc({
			"doctype": "Service Rate", "rate_name": f"Retro2-{self.tag}", "rate_scope": "Individual",
			"service_type": service_type.name, "contract_service": service.name, "billing_basis": "Flat Rate",
			"effective_from": "2026-01-16", "flat_rate_price": 280, "retroactive_confirmed": 1,
		}).insert().submit()
		r1.reload()
		self.assertEqual(str(r1.effective_to), "2026-01-15")
		self.assertTrue(r1.ended_by and r1.ended_at and r1.end_reason)

		op2 = frappe.get_doc("Billing Regularization", frappe.db.get_value("Billing Regularization", {"service_rate": r2.name}, "name"))
		self.assertEqual(op2.prepare_preview()["ready"], 1)
		with patch("qota.billing.doctype.billing_regularization.billing_regularization._queue"):
			op2.reload().submit()
		execute_regularization_contract(op2.name, contract.name)
		op2.reload()
		self.assertEqual(op2.items[0].current_amount, 360)
		self.assertLess(op2.items[0].delta, 0)
		# Reversing op1 while op2 is active must be rejected
		with self.assertRaisesRegex(frappe.ValidationError, "subsequent adjustment"):
			op1.reload().reverse("Cannot reverse superseded adjustment")

		# 2. Manual adjustment followed by retroactive Service Rate must exclude contract for manual review
		c_man, s_man, st_man = self._make_contract_with_service(300)
		bill_man, _ = self._make_monthly_dle(c_man.name)
		self.prepare(bill_man, 240).submit()
		r_man = frappe.get_doc({
			"doctype": "Service Rate", "rate_name": f"RetroAfterManual-{self.tag}", "rate_scope": "Individual",
			"service_type": st_man.name, "contract_service": s_man.name, "billing_basis": "Flat Rate",
			"effective_from": "2026-01-01", "flat_rate_price": 350, "retroactive_confirmed": 1,
		}).insert().submit()
		op_man = frappe.get_doc("Billing Regularization", frappe.db.get_value("Billing Regularization", {"service_rate": r_man.name}, "name"))
		preview = op_man.prepare_preview()
		self.assertEqual(preview["ready"], 0)
		self.assertEqual(op_man.reload().items[0].result, "Historical Inconsistency")

		# 3. Delinquency notice print format includes 0.01 balance and reconciles Charged - Settled == Outstanding
		c_notice, _, _ = self._make_contract_with_service(300)
		bill_notice, _debt_notice = self._make_monthly_dle(c_notice.name)
		self.prepare(bill_notice, Decimal("0.01")).submit()
		template = frappe.read_file(frappe.get_app_path("qota", "service_management", "print_format", "delinquency_notice", "delinquency_notice.html"))
		rendered = frappe.render_template(template, {"doc": frappe.get_doc("Service Contract", c_notice.name)})
		self.assertIn("0.01", rendered)
		self.assertIn("299.99", rendered)
		self.assertNotIn("No outstanding debts found.", rendered)

	def test_consolidated_group_payment_racing_with_member_reduction(self):
		contract, _cs, bills, reg, dles = self._make_three_paid_metered_months_and_regularization()
		jan_dle, feb_dle, mar_dle = [d.name for d in dles]
		frappe.db.set_single_value("Billing Settings", "regularization_charge_mode", "Consolidated")
		try:
			reduction = self.prepare(bills[1], 200).name  # Reduces Feb from 300 to 200 (-100 on feb_dle)
			frappe.db.commit()

			def pay_group():
				return frappe.get_doc({
					"doctype": "Payment Receipt", "service_contract": contract.name,
					"payment_date": "2026-04-15", "mode_of_payment": "Cash",
					"payment_items": [{"regularization_group": reg.name, "amount": 450}],
				}).insert().submit().name

			def apply_reduction():
				return frappe.get_doc("Billing Regularization", reduction).submit().name

			statuses = self.assert_serialized(pay_group, apply_reduction)
			rows = [
				frappe.db.get_value(
					"Debt Ledger Entry", n,
					["amount", "paid_amount", "adjustment_credit_amount", "outstanding_amount"],
					as_dict=True,
				)
				for n in (jan_dle, feb_dle, mar_dle)
			]
			for r in rows:
				self.assertEqual(
					Decimal(str(r.paid_amount)) + Decimal(str(r.adjustment_credit_amount)) + Decimal(str(r.outstanding_amount)),
					Decimal(str(r.amount)),
				)
			if statuses[0] == "ok":
				# Consolidated payment won: all 3 DLEs paid (450 total), reduction rejected as stale
				self.assertEqual([r.outstanding_amount for r in rows], [0, 0, 0])
				self.assertEqual([r.paid_amount for r in rows], [100, 150, 200])
				self.assertEqual(get_contract_available_credit_balance(contract.name), 0)
			else:
				# Reduction won: Feb reduced by 100 (remaining 50), group payment of 450 rejected
				self.assertEqual([r.outstanding_amount for r in rows], [100, 50, 200])
				self.assertEqual([r.paid_amount for r in rows], [0, 0, 0])
				self.assertEqual(rows[1].adjustment_credit_amount, 100)
				self.assertEqual(get_contract_available_credit_balance(contract.name), 0)
		finally:
			frappe.db.set_single_value("Billing Settings", "regularization_charge_mode", "Per Period")
			frappe.db.commit()

	def test_customer_statement_requires_service_contract_and_reconciles(self):
		from frappe.desk.query_report import run as run_query_report

		from qota.collections.report.customer_statement.customer_statement import execute as customer_statement

		prev_lang = getattr(frappe.local, "lang", "en")
		try:
			for lang, expected in (
				("en", "Service Contract is required"),
				("es", "El contrato de servicio es obligatorio"),
			):
				frappe.local.lang = lang
				for invalid_filters in (None, {}, {"service_contract": ""}, {"service_contract": "   "}):
					with self.assertRaisesRegex(frappe.ValidationError, expected):
						customer_statement(invalid_filters)
				with self.assertRaisesRegex(frappe.ValidationError, expected):
					run_query_report("Customer Statement", filters={})

			frappe.local.lang = "en"
			contract, _service, _service_type = self._make_contract_with_service(125)
			self._make_monthly_dle(contract.name)
			cols, rows, _msg, _chart, summary = customer_statement({"service_contract": contract.name})
			self.assertTrue(cols)
			self.assertEqual(len(rows), 1)
			self.assertEqual(rows[-1]["balance"], 125.0)
			emitted = next(item["value"] for item in summary if item["label"] == "Emitted Debt Balance")
			self.assertEqual(emitted, 125.0)
		finally:
			frappe.local.lang = prev_lang

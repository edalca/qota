# Copyright (c) 2026, Edwin Carrillo and Contributors
# For license information, please see license.txt

"""Named treasury reporting checks against real submitted Treasury documents."""

import unittest
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import frappe
from frappe.desk.query_report import run as run_report
from frappe.permissions import setup_custom_perms
from frappe.utils import get_system_timezone

from qota.collections.doctype.bank_deposit.bank_deposit import create_bank_deposit, submit_bank_deposit
from qota.tests import treasury_collections_integration_database as collections_fixtures
from qota.tests import treasury_fund_settlement_database as fund_fixtures
from qota.tests import treasury_reconciliation_p08_database as reconciliation_fixtures
from qota.treasury.doctype.cash_session.cash_session import close_session, open_cash_session
from qota.treasury.doctype.treasury_transfer.treasury_transfer import accept_transfer
from qota.treasury.report.collection_point_statement.collection_point_statement import (
	execute as point_statement,
)
from qota.treasury.report.income_and_expenses.income_and_expenses import execute as income_expenses
from qota.treasury.report.monitor import get_treasury_monitor
from qota.treasury.report.pending_fund_advances.pending_fund_advances import execute as pending_advances
from qota.treasury.report.treasury_account_statement.treasury_account_statement import (
	execute as account_statement,
)
from qota.treasury.report.treasury_fund_status.treasury_fund_status import execute as funds
from qota.treasury.report.treasury_reconciliation_status.treasury_reconciliation_status import (
	execute as reconciliation,
)
from qota.treasury.report.treasury_transfer_history.treasury_transfer_history import execute as transfers

_POINT = "Collection Point"
_ACCOUNT = "Treasury Account"
_BANK_ACCOUNT = "Bank Account"
_LEDGER = "Treasury Ledger Entry"
_CYCLE = "Treasury Enablement Cycle"


class TreasuryReportingP08DatabaseTests(unittest.TestCase):
	def setUp(self):
		site = getattr(frappe.local, "site", None) or ""
		if not site or site == "qota.localhost" or not site.endswith(".localhost"):
			raise RuntimeError(
				"Connect explicitly to an isolated disposable site before running Treasury report tests."
			)
		frappe.local.lang = "en"
		self.fixture = reconciliation_fixtures.TreasuryReconciliationP08DatabaseTests()
		self.fixture.setUp()
		self.addCleanup(self.fixture.doCleanups)
		self.today = self.fixture.today
		self.tag = self.fixture.tag

	def _bank_accounts(self):
		origin, destination = self.fixture._account("origin"), self.fixture._account("destination")
		self.fixture._enable()
		self.fixture._opening(_ACCOUNT, origin, 100)
		self.fixture._opening(_ACCOUNT, destination, 25)
		return origin, destination

	def _transfer(self, origin, destination, amount=20):
		return (
			frappe.get_doc(
				{
					"doctype": "Treasury Transfer",
					"origin_type": _ACCOUNT,
					"origin_name": origin,
					"destination_type": _ACCOUNT,
					"destination_name": destination,
					"amount": amount,
					"reference_no": f"Test report transfer {self.tag}",
				}
			)
			.insert()
			.submit()
		)

	def _limit(self, user, doctype, name):
		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": user,
				"allow": doctype,
				"for_value": name,
				"apply_to_all_doctypes": 0,
				"applicable_for": doctype,
			}
		).insert()
		frappe.clear_cache(user=user)

	def _as(self, user):
		frappe.set_user(user)
		frappe.local.lang = "en"

	def _fund_fixture(self):
		fixture = fund_fixtures.TreasuryFundSettlementDatabaseTests()
		fixture.setUp()
		self.addCleanup(fixture.doCleanups)
		return fixture

	def test_treasury_account_statement(self):
		origin, destination = self._bank_accounts()
		transfer = self._transfer(origin, destination, Decimal("20.15"))
		self.assertFalse(account_statement()[1])
		rows = account_statement(
			{"treasury_account": origin, "from_date": self.today, "to_date": self.today}
		)[1]
		self.assertEqual(
			[(row.physical_delta, row.transfer_reserve_delta, row.available_balance_after) for row in rows],
			[(100, 0, 100), (0, Decimal("20.15"), Decimal("79.85"))],
		)
		self.assertEqual(rows[-1].reference_name, transfer.name)
		report = run_report("Treasury Account Statement", {"treasury_account": origin})
		native = report["result"]
		self.assertEqual([row["name"] for row in native], [row.name for row in rows])
		precision = frappe.db.get_value(_CYCLE, self.fixture.cycle, "currency_precision")
		self.assertTrue(all(
			field["precision"] == precision for field in report["columns"] if field["fieldtype"] == "Currency"
		))
		monitor_before = get_treasury_monitor()
		frappe.db.savepoint("treasury_report_global_precision")
		try:
			settings = frappe.get_single("System Settings")
			settings.language = settings.language or "en"
			settings.time_zone = settings.time_zone or get_system_timezone()
			settings.date_format = settings.date_format or "yyyy-mm-dd"
			settings.time_format = settings.time_format or "HH:mm:ss"
			settings.number_format = settings.number_format or "#,###.##"
			settings.currency_precision = "1" if precision != 1 else "3"
			with patch.object(frappe.db, "commit"):
				settings.save()
			self.assertNotEqual(int(frappe.db.get_single_value("System Settings", "currency_precision")), precision)
			changed = run_report("Treasury Account Statement", {
				"treasury_account": origin, "enablement_cycle": self.fixture.cycle,
			})
			self.assertEqual(changed["columns"], report["columns"])
			self.assertEqual(changed["result"][-1]["transfer_reserve_delta"], Decimal("20.15"))
			self.assertEqual(changed["result"][-1]["available_balance_after"], Decimal("79.85"))
			self.assertEqual(get_treasury_monitor(), monitor_before)
		finally:
			frappe.db.rollback(save_point="treasury_report_global_precision")
			frappe.clear_document_cache("System Settings", "System Settings")
		reader = self.fixture._user("Treasury User")
		self._limit(reader, _ACCOUNT, destination)
		self._as(reader)
		with self.assertRaises(frappe.PermissionError):
			account_statement({"treasury_account": origin})

	def test_collection_point_statement(self):
		point = self.fixture._point()
		cashier = self.fixture.operator
		self.fixture._enable()
		self.fixture._opening(_POINT, point, 100)
		self._as(cashier)
		first = open_cash_session(
			point, counted_opening_cash=90, opening_difference_reason="Fixture shortage"
		)
		close_session(first["name"], counted_closing_cash=90)
		self._as("Administrator")
		other = self.fixture._user("Collections User")
		frappe.get_doc({"doctype": "Collection User", "user": other, "enabled": 1}).insert()
		foreign_point = frappe.get_doc({
			"doctype": _POINT, "point_name": f"Foreign reporting {self.tag}",
			"access_mode": "Open Access", "enabled": 1,
		}).insert().name
		self._limit(cashier, _POINT, point)
		self._as(other)
		second = open_cash_session(
			point, counted_opening_cash=95, opening_difference_reason="Fixture surplus"
		)
		self._as(cashier)
		result = run_report(
			"Collection Point Statement",
			{"collection_point": point, "from_date": str(self.today), "to_date": str(self.today)},
		)
		self.assertEqual(
			[(row["name"], row["cash_differences"]) for row in result["result"]], [(first["name"], -10)],
		)
		self.assertNotIn("physical_balance_after", {col["fieldname"] for col in result["columns"]})
		with self.assertRaises(frappe.PermissionError):
			run_report("Collection Point Statement", {"collection_point": foreign_point})
		self._as("Administrator")
		rows = point_statement({"collection_point": point})[1]
		self.assertEqual(
			{row.cash_session for row in rows if row.cash_session}, {first["name"], second["name"]}
		)

	def test_cash_session_summary(self):
		point = self.fixture._point()
		self.fixture._enable()
		self.fixture._opening(_POINT, point, 150)
		self._as(self.fixture.operator)
		session = open_cash_session(
			point, counted_opening_cash=140, opening_difference_reason="Fixture missing cash"
		)
		close_session(session["name"], counted_closing_cash=145, closing_difference_reason="Fixture excess")
		rows = run_report("Cash Session Summary", {"collection_point": point, "status": "Closed"})["result"]
		(row,) = rows
		self.assertEqual(
			(
				row.name,
				row.expected_opening_cash,
				row.counted_opening_cash,
				row.opening_difference,
				row.expected_closing_cash,
				row.counted_closing_cash,
				row.closing_difference,
			),
			(session["name"], 150, 140, -10, 140, 145, 5),
		)
		self.assertEqual((row.cash_collected, row.cash_inflows, row.cash_outflows), (0, 0, 0))

	def test_income_and_expenses(self):
		coll = collections_fixtures.TreasuryCollectionsIntegrationDatabaseTests()
		coll.setUp()
		self.addCleanup(coll.doCleanups)
		point = self.fixture._point()
		bank_account = self.fixture._bank_account("income")
		self.fixture._enable()
		self.fixture._opening(_POINT, point, 0)
		self.fixture._opening(_BANK_ACCOUNT, bank_account, 20)
		stack = coll._make_full_service_stack(price=100, late_daily=0)
		_, debt = coll._emit_monthly_bill(stack["c1"].name, 2026, 1)
		bd = create_bank_deposit(
			bank_account=bank_account,
			deposit_date=str(self.today),
			amount=60,
			reference_no=f"Report-BD-{self.tag}",
			same_day_cutoff_classification="After Cutoff",
			cutoff_determination_note="After opening cutoff",
			request_id=f"rep-bd-create-{self.tag}",
		)
		submit_bank_deposit(
			bd["name"],
			confirm_directly=1,
			same_day_cutoff_classification="After Cutoff",
			cutoff_determination_note="After opening cutoff",
			request_id=f"rep-bd-submit-{self.tag}",
		)
		self._as(self.fixture.operator)
		open_cash_session(point, counted_opening_cash=0)
		frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": stack["c1"].name,
				"payment_date": self.today,
				"mode_of_payment": "Cash and Bank Deposit",
				"bank_deposit": bd["name"],
				"bank_deposit_amount": 60,
				"payment_items": [{"debt_ledger_entry": debt, "amount": 100}],
			}
		).insert().submit()
		self._as("Administrator")
		scope = {
			"collection_point": point,
			"bank_account": bank_account,
			"from_date": self.today,
			"to_date": self.today,
		}
		events = income_expenses(scope)[1]
		self.assertEqual(len(events), 2)
		native = run_report("Income and Expenses", {
			**scope, "from_date": str(self.today), "to_date": str(self.today),
		})["result"]
		self.assertEqual(events, native)
		self.assertEqual({row["container_name"]: row["income"] for row in events}, {bank_account: 60, point: 40})
		self.assertEqual(sum(row["income"] for row in events), 100)
		self.assertTrue(all(row["reference_name"] for row in events))
		other_point = frappe.get_doc({
			"doctype": _POINT, "point_name": f"Restricted income reporting {self.tag}",
			"access_mode": "Open Access", "enabled": 1,
		}).insert().name
		other_bank = frappe.get_doc({
			"doctype": _BANK_ACCOUNT,
			"account_name": f"Restricted bank reporting {self.tag}",
			"bank_name": "Ficohsa",
			"account_number": f"RB-{self.tag}",
			"enabled": 1,
		}).insert().name
		bank_reader = self.fixture._user("Treasury User")
		self._limit(bank_reader, _BANK_ACCOUNT, bank_account)
		self._limit(bank_reader, _POINT, other_point)
		self._as(bank_reader)
		bank_row, = run_report("Income and Expenses", {"bank_account": bank_account})["result"]
		self.assertEqual(bank_row["income"], 60)
		self.assertEqual(bank_row["reference_doctype"], "Bank Deposit")
		self.assertEqual(bank_row["reference_name"], bd["name"])
		self._as("Administrator")
		point_reader = self.fixture._user("Treasury User")
		self._limit(point_reader, _POINT, point)
		self._limit(point_reader, _BANK_ACCOUNT, other_bank)
		self._as(point_reader)
		protected, = run_report("Income and Expenses", {"collection_point": point})["result"]
		self.assertEqual(protected["income"], 40)
		self.assertIsNone(protected["reference_doctype"])
		self.assertIsNone(protected["reference_name"])
		self._as("Administrator")

		# Reuse the same authorized Treasury cycle to verify economic recognition
		# and the physical disbursement as independent facts.
		fund = fund_fixtures.TreasuryFundSettlementDatabaseTests()
		fund.tag = self.tag
		fund.origin = main = fund._account("reporting main")
		self.fixture._opening(_ACCOUNT, main, 40)
		fund.beneficiary = (
			frappe.get_doc(
				{
					"doctype": "Treasury Beneficiary",
					"beneficiary_name": f"Report beneficiary {self.tag}",
					"beneficiary_type": "Individual",
					"enabled": 1,
				}
			)
			.insert()
			.name
		)
		fund.category = (
			frappe.get_doc(
				{
					"doctype": "Expense Category",
					"category_name": f"Reporting expenses {self.tag}",
					"is_active": 1,
				}
			)
			.insert()
			.name
		)
		advance = fund._advance(30)
		expense = fund._expense(advance, 30)
		self.assertFalse(income_expenses({"treasury_account": main})[1])
		fund._settlement(advance, expense).submit()
		(event,) = income_expenses({"treasury_account": main})[1]
		self.assertEqual((event["reference_name"], event["income"], event["expense"]), (expense.name, 0, 30))
		self.assertEqual(funds({"treasury_account": main})[1][0].physical_balance, 10)

	def test_treasury_fund_status(self):
		origin, destination = self._bank_accounts()
		self._transfer(origin, destination, 20)
		(result,) = funds({"treasury_account": origin})[1]
		self.assertEqual(
			(
				result.physical_balance,
				result.transfer_reserved,
				result.effective_reserved,
				result.available_balance,
			),
			(100, 20, 20, 80),
		)
		native, = run_report("Treasury Fund Status", {"treasury_account": origin})["result"]
		self.assertEqual(native["available_balance"], 80)
		visible_entry = frappe.db.get_value(
			_LEDGER, {"container_name": origin, "movement_type": "Opening Balance"}, "name"
		)
		role = (
			frappe.get_doc(
				{
					"doctype": "Role",
					"role_name": f"Treasury partial reporting {self.tag}",
					"desk_access": 1,
				}
			)
			.insert()
			.name
		)
		for doctype in (_ACCOUNT, _CYCLE, _LEDGER):
			setup_custom_perms(doctype)
			frappe.get_doc(
				{
					"doctype": "Custom DocPerm",
					"parent": doctype,
					"role": role,
					"permlevel": 0,
					"read": 1,
					"report": 1,
				}
			).insert()
		frappe.clear_cache()
		reader = self.fixture._user(role)
		self._limit(reader, _ACCOUNT, origin)
		self._limit(reader, _LEDGER, visible_entry)
		self._as(reader)
		self.assertEqual(funds({"treasury_account": origin})[1], [])
		(row,) = account_statement({"treasury_account": origin})[1]
		self.assertEqual(row.name, visible_entry)
		self.assertIsNone(row.physical_balance_after)
		self.assertIsNone(row.available_balance_after)

	def test_pending_fund_advances(self):
		fund = self._fund_fixture()
		advance = fund._advance(70)
		filters = {
			"treasury_account": fund.origin,
			"treasury_beneficiary": fund.beneficiary,
			"overdue_only": 1,
		}
		self.assertFalse(pending_advances(filters)[1])
		with patch(
			"qota.treasury.report.pending_fund_advances.pending_fund_advances.local_today",
			return_value=advance.due_date + timedelta(days=1),
		):
			(row,) = pending_advances(filters)[1]
			native, = run_report("Pending Fund Advances", filters)["result"]
			self.assertEqual(native["name"], advance.name)
		self.assertEqual(
			(row.name, row.amount, row.pending_amount, row.treasury_beneficiary, row.overdue),
			(advance.name, 70, 70, fund.beneficiary, True),
		)
		self.assertFalse(pending_advances({"treasury_account": fund.alternate})[1])

	def test_treasury_reconciliation_status(self):
		point, account = self.fixture._point(), self.fixture._account()
		operator = self.fixture.operator
		self.fixture._enable()
		self.fixture._opening(_POINT, point, 30)
		self.fixture._opening(_ACCOUNT, account, 45)
		shortage, surplus = self.fixture._cash_difference(point, 20, 25)
		writeoff = self.fixture._operation("Write-off", point, [(shortage, 4)]).insert().submit()
		comparisons = [
			self.fixture._account_comparison(account, value).insert().submit() for value in (40, 42)
		]
		scope = {"collection_point": point, "treasury_account": account}
		rows = {row["name"]: row for row in reconciliation(scope)[1]}
		self.assertEqual(rows[shortage]["pending_amount"], 6)
		self.assertEqual(rows[surplus]["pending_amount"], 5)
		self.assertEqual(rows[writeoff.name]["amount"], 4)
		self.assertEqual(rows[comparisons[-1].name]["difference"], -3)
		self.assertNotIn(comparisons[0].name, rows)
		self.assertIn(
			comparisons[0].name,
			{row["name"] for row in reconciliation({**scope, "include_account_history": 1})[1]},
		)
		native = run_report("Treasury Reconciliation Status", scope)["result"]
		self.assertEqual({row["name"] for row in native}, set(rows))
		self._as(operator)
		native = run_report("Treasury Reconciliation Status", {"collection_point": point})["result"]
		self.assertEqual({row["name"] for row in native}, {shortage, surplus})

	def test_treasury_transfer_history(self):
		origin, destination = self._bank_accounts()
		other = self.fixture._account("unrelated")
		transfer = self._transfer(origin, destination, 20)
		(both,) = transfers({"treasury_account": origin})[1]
		native, = run_report("Treasury Transfer History", {"treasury_account": origin})["result"]
		self.assertEqual(native["name"], transfer.name)
		self.assertEqual(
			(both.origin_name, both.destination_name, both.reference_no),
			(origin, destination, transfer.reference_no),
		)
		for allowed, expected in (
			(origin, (origin, None)),
			(destination, (None, destination)),
			(other, None),
		):
			self._as("Administrator")
			user = self.fixture._user("Treasury User")
			self._limit(user, _ACCOUNT, allowed)
			self._as(user)
			filters = {"treasury_account": allowed}
			rows = transfers(filters)[1]
			native_rows = run_report("Treasury Transfer History", filters)["result"]
			self.assertEqual(native_rows, rows)
			if expected is None:
				self.assertFalse(rows)
			else:
				(row,) = rows
				self.assertEqual((row.origin_name, row.destination_name), expected)
				self.assertIsNone(row.name)
				self.assertIsNone(row.reference_no)
				self.assertEqual(row.amount, 20)
				if allowed == origin:
					statement = run_report("Treasury Account Statement", filters)["result"]
					reservation, = [entry for entry in statement if entry["movement_type"] == "Transfer Reservation"]
					self.assertEqual(reservation["transfer_reserve_delta"], 20)
					self.assertIsNone(reservation["name"])
					self.assertIsNone(reservation["reference_name"])
				if allowed == destination:
					accept_transfer(transfer.name, 20)
					received, = transfers({**filters, "status": "Received"})[1]
					self.assertEqual((received.destination_name, received.amount), (destination, 20))

	def test_treasury_monitor(self):
		point = self.fixture._point()
		bank = self.fixture._bank_account("monitor-origin")
		destination = self.fixture._bank_account("monitor-dest")
		self.fixture._enable()
		self.fixture._opening(_BANK_ACCOUNT, bank, 100)
		self.fixture._opening(_BANK_ACCOUNT, destination, 25)
		self.fixture._opening(_POINT, point, 30)
		shortage, surplus = self.fixture._cash_difference(point, 20, 25)
		self.assertTrue(shortage and surplus)
		self._as(self.fixture.operator)
		open_cash_session(point, counted_opening_cash=25)
		self._as("Administrator")
		frappe.get_doc({
			"doctype": "Treasury Transfer",
			"origin_type": _BANK_ACCOUNT,
			"origin_name": bank,
			"destination_type": _BANK_ACCOUNT,
			"destination_name": destination,
			"amount": 6,
			"reference_no": f"Monitor transfer {self.tag}",
		}).insert().submit()
		fund = fund_fixtures.TreasuryFundSettlementDatabaseTests()
		fund.tag = self.tag
		fund.origin = fund._account("monitor cash")
		self.fixture._opening(_ACCOUNT, fund.origin, 100)
		fund.beneficiary = frappe.get_doc({
			"doctype": "Treasury Beneficiary",
			"beneficiary_name": f"Monitor test {self.tag}",
			"beneficiary_type": "Individual",
			"enabled": 1,
		}).insert().name
		advance = fund._advance(13)
		manager = self.fixture._user("Treasury User")
		self._limit(manager, _BANK_ACCOUNT, bank)
		self._limit(manager, _ACCOUNT, fund.origin)
		self._limit(manager, _POINT, point)
		self._as(manager)
		with patch(
			"qota.treasury.report.monitor.local_today", return_value=advance.due_date + timedelta(days=1)
		):
			data = get_treasury_monitor()
		m = data["metrics"]
		self.assertEqual(data["enablement_cycle"], self.fixture.cycle)
		self.assertEqual(Decimal(m["available_collection_points"]), 20)
		self.assertEqual(Decimal(m["available_bank_accounts"]), 94)
		self.assertEqual(Decimal(m["available_main_cash"]), 87)
		self.assertEqual(Decimal(m["total_available"]), 201)
		self.assertEqual(Decimal(m["reserved_for_transfers"]), 6)
		self.assertEqual(Decimal(m["pending_shortages"]), 10)
		self.assertEqual(Decimal(m["pending_surpluses"]), 5)
		self.assertEqual(Decimal(m["pending_advances"]), 13)
		self.assertEqual((m["overdue_advance_count"], Decimal(m["overdue_advances"])), (1, 13))
		self.assertEqual((m["pending_transfers"], m["open_sessions"]), (1, 1))
		self.assertTrue(data["reconciliation_pending"])
		self.assertFalse(data["reconciliation_clear"])
		cash, = data["capacity"]
		self.assertEqual((cash["name"], Decimal(cash["outstanding"])), (fund.origin, 13))
		self.assertNotIn(destination, str(data))

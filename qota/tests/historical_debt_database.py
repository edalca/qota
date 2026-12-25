"""Native billing and collection transitions on an isolated site."""

import re
import unittest
from unittest.mock import patch

import frappe

from qota.billing.utils import close_billing_year, review_billing_year
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import get_receivable_totals
from qota.collections.doctype.debt_refinancing.debt_refinancing import generate_due_installments
from qota.collections.doctype.payment_receipt.payment_receipt import cancel_payment_receipt_with_reason
from qota.common.dates import local_now, local_today
from qota.tests import payments_advances_refinancing_database as fixtures


def _private_proof():
	from io import BytesIO

	from pypdf import PdfWriter

	buf = BytesIO()
	writer = PdfWriter()
	writer.add_blank_page(width=100, height=100)
	writer.add_metadata({"/Title": frappe.generate_hash(length=16)})
	writer.write(buf)
	return frappe.get_doc(
		dict(
			doctype="File",
			file_name=frappe.generate_hash(length=16) + ".pdf",
			is_private=1,
			content=buf.getvalue(),
		)
	).insert()


class HistoricalDebtTests(unittest.TestCase):
	def setUp(self):
		self.fx = fixtures.PaymentsAdvancesRefinancingDatabaseTests()
		self.addCleanup(self.fx.doCleanups)
		self.fx.setUp()

	def contract(self):
		services = [
			self.fx._make_service_type(str(i), allow_suspension_for_refinancing_arrears=int(i == 0))
			for i in range(3)
		]
		category = self.fx._make_category("History", *(s.name for s in services))
		for service, price in zip(services, (135, 60, 5), strict=True):
			self.fx._make_recurring_rate(service.name, category.name, price)
		return self.fx._make_contract(category.name).name

	def draft(self, contract, **values):
		data = dict(
			doctype="Historical Debt Balance",
			service_contract=contract,
			historical_debt_through_date="1999-12-31",
			total_amount=1000,
			justification="Opening debt from an independent paper ledger",
		)
		return frappe.get_doc({**data, **values}).insert()

	def issue(self, contract, **values):
		doc = self.draft(contract, **values)
		doc.submit()
		doc.reload()
		return doc, frappe.get_doc("Debt Ledger Entry", {"historical_source": doc.name})

	def test_global_no_due_date_or_arrears(self):
		contract = self.contract()
		before = get_receivable_totals(local_today())
		doc, debt = self.issue(contract)
		self.assertFalse(debt.due_date or debt.billing_period)
		self.assertEqual(debt.outstanding_amount, 1000)
		after = get_receivable_totals(local_today())
		for key in ("overdue_debt", "current_debt"):
			self.assertEqual(before[key], after[key])
		self.assertEqual(after.historical_debt - before.historical_debt, 1000)
		self.assertEqual(after.receivable, after.current_debt + after.overdue_debt + after.historical_debt)
		with self.assertRaises(frappe.ValidationError):
			self.draft(contract)
		with self.assertRaises(frappe.ValidationError):
			doc.cancel_balance("")

	def test_breakdown_cancellation_and_successor(self):
		contract = self.contract()
		doc, debt = self.issue(
			contract,
			use_breakdown=1,
			items=[dict(concept="Old fine", amount=250), dict(concept="Other", amount=750)],
		)
		self.assertEqual(len(doc.items), 2)
		self.assertEqual(debt.amount, 1000)
		with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
			doc.items[0].db_set("amount", 1)
		doc.cancel_balance("Transcription error")
		self.assertEqual(debt.reload().docstatus, 2)
		with self.assertRaises(frappe.ValidationError):
			self.draft(contract)
		successor, other = self.issue(contract, amended_from=doc.name, total_amount=750)
		self.assertEqual(other.outstanding_amount, 750)
		self.assertEqual(successor.amended_from, doc.name)

	def test_duplicate_reference_and_missing_year(self):
		from qota.billing.doctype.billing_year.billing_year import require_issuable_period

		contract = self.contract()
		with self.assertRaises(frappe.ValidationError):
			require_issuable_period("Missing", "1999-01-01")
		bill, _monthly = self.fx._make_bill(contract, 2026, "January", "2026-01-01", "2026-01-31")
		doc = self.draft(contract, document_reference=bill.name)
		with self.assertRaises(frappe.ValidationError):
			doc.submit()
		self.assertFalse(frappe.db.exists("Debt Ledger Entry", {"historical_source": doc.name}))

	def test_invalid_content(self):
		contract = self.contract()
		for values in (
			dict(total_amount=0),
			dict(total_amount=-1),
			dict(use_breakdown=1),
			dict(items=[dict(concept="Hidden", amount=1000)]),
			dict(use_breakdown=1, items=[dict(concept="Mismatch", amount=1)]),
		):
			with self.assertRaises(frappe.ValidationError):
				self.draft(contract, **values)
		doc = self.draft(contract, justification="")
		with self.assertRaises(frappe.ValidationError):
			doc.submit()

	def test_partial_receipt_and_reversal(self):
		contract = self.contract()
		doc, debt = self.issue(contract)
		self.fx._set_collections_settings(allow_partial_payments=1)
		for amount in (125, 1000):
			receipt = frappe.get_doc(
				dict(
					doctype="Payment Receipt",
					service_contract=contract,
					mode_of_payment="Cash",
					payment_date=local_today(),
					payment_items=[dict(debt_ledger_entry=debt.name, amount=amount)],
				)
			).insert()
			receipt.submit()
			self.assertEqual(debt.reload().outstanding_amount, 1000 - amount)
			with self.assertRaises(frappe.ValidationError):
				doc.cancel_balance("In use")
			with self.assertRaises(frappe.ValidationError):
				self.draft(contract)
			cancel_payment_receipt_with_reason(
				receipt.name, "Correction", request_id=frappe.generate_hash(length=24)
			)
			self.assertEqual(debt.reload().outstanding_amount, 1000)

	def refinance(self, contract, debts):
		ref = frappe.get_doc(
			dict(
				doctype="Debt Refinancing",
				service_contract=contract,
				posting_date="2026-02-01",
				start_payment_date="2026-02-15",
				installments=2,
				down_payment=0,
				interest_modality="No Interest",
				settled_debts=[dict(debt_ledger_entry=d) for d in debts],
			)
		).insert()
		ref.submit()
		generate_due_installments("2026-02-15", ref.name)
		return ref

	def test_contract_installment_and_services(self):
		contract = self.contract()
		_doc, debt = self.issue(contract)
		self.fx._make_bill(contract, 2026, "January", "2026-01-01", "2026-01-31")
		self.refinance(contract, [debt.name])
		self.assertEqual(debt.reload().outstanding_amount, 0)
		bill, monthly = self.fx._make_bill(contract, 2026, "February", "2026-02-01", "2026-02-28")
		from qota.service_management.doctype.service_status_cycle.service_status_cycle import (
			evaluate_service_suspension_eligibility,
		)

		assessments = [
			evaluate_service_suspension_eligibility(
				row.contract_service,
				"Arrears",
				eval_date="2026-03-04",
				check_schedule_rules=False,
				economic_only=True,
			)
			for row in bill.items
			if row.contract_service
		]
		self.assertEqual(sum(r["eligible"] for r in assessments), 1)
		self.assertEqual(bill.consolidated_total, 700)
		self.assertEqual(len(bill.items), 4)
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", monthly, "amount"), 200)
		self.assertEqual(
			frappe.db.get_value("Debt Ledger Entry", bill.items[-1].installment_debt, "amount"), 500
		)

	def test_repricing_preserves_installment_and_partial_payment(self):
		from qota.billing.historical_pricing import calculate_retroactive_bill

		self.fx._set_collections_settings(allow_partial_payments=1)
		contract = self.contract()
		_, debt = self.issue(contract)
		january, _ = self.fx._make_bill(contract, 2026, "January", "2026-01-01", "2026-01-31")
		ref = self.refinance(contract, [debt.name])
		bill, _ = self.fx._make_bill(contract, 2026, "February", "2026-02-01", "2026-02-28")
		bill.reload()
		line = next(row for row in bill.items if row.amount == 135)
		rate = (
			frappe.get_doc(
				dict(
					doctype="Service Rate",
					rate_name=self.fx.tag,
					service_type=line.service_type,
					rate_scope="Standard",
					service_category=line.service_category,
					billing_basis="Flat Rate",
					effective_from="2026-02-01",
					retroactive_confirmed=1,
					flat_rate_price=185,
				)
			)
			.insert()
			.submit()
		)
		self.assertEqual(calculate_retroactive_bill(rate, january.reload())["target_amount"], 200)
		installment = bill.items[-1].installment_debt
		for amount in (0, 150, 350):
			if amount:
				frappe.get_doc(
					dict(
						doctype="Payment Receipt",
						service_contract=contract,
						payment_date=local_today(),
						mode_of_payment="Cash",
						payment_items=[dict(debt_ledger_entry=installment, amount=amount)],
					)
				).insert().submit()

			def evidence():
				return [
					doc.as_dict()
					for doc in (
						bill.reload(),
						ref.reload(),
						frappe.get_doc("Debt Ledger Entry", installment),
					)
				]

			before = evidence()
			result = calculate_retroactive_bill(rate, bill)
			self.assertEqual(result["original_consolidated_total"], 700)
			self.assertEqual(result["target_consolidated_total"], 750)
			self.assertEqual(result["target_amount"] - result["original_amount"], 50)
			self.assertEqual(result["installment_total"], 500)
			self.assertEqual(before, evidence())

	def test_discount_repriced_once_and_mixed_closure(self):
		from qota.billing.historical_pricing import calculate_retroactive_bill

		frappe.db.set_single_value("Billing Settings", "max_discounts_per_connection", 1)
		st = self.fx._make_service_type("Eligible", allow_discounts=1)
		cat = self.fx._make_category("Eligible", st.name)
		self.fx._make_recurring_rate(st.name, cat.name, 200)
		contract = self.fx._make_contract(cat.name).name
		rule = frappe.get_doc(
			dict(
				doctype="Discount Rule",
				discount_name=self.fx.tag,
				is_active=1,
				condition_type="Manual Tag",
				application_scope="Service",
				service_type=st.name,
				service_category=cat.name,
				discount_type="Fixed Amount",
				fixed_amount=40,
			)
		).insert()
		frappe.get_doc(
			dict(
				doctype="Benefit Discount",
				service_contract=contract,
				discount_rule=rule.name,
				effective_date="2026-01-01",
				status="Active",
			)
		).insert().submit()
		year = frappe.get_doc(
			dict(
				doctype="Billing Year",
				year_name=2026,
				start_date="2026-01-01",
				end_date="2026-02-28",
			)
		).insert()
		_, debt = self.issue(contract)
		old, _ = self.fx._make_bill(contract, 2026, "January", "2026-01-01", "2026-01-31")
		self.refinance(contract, [debt.name])
		bill, _ = self.fx._make_bill(contract, 2026, "February", "2026-02-01", "2026-02-28")
		for b in (old, bill):
			frappe.db.set_value("Billing Cycle", b.billing_cycle, "status", "Completed")
		frappe.db.set_value(
			"Monthly Bill",
			old.name,
			dict(
				billing_details_json=None,
				gross_services_total=0,
				service_discounts_total=0,
				net_services_subtotal=0,
				general_eligible_base=0,
			),
		)
		self.assertEqual(old.reload().breakdown_status(), "Unavailable")
		old.before_print()
		self.assertTrue(old.is_print_hide("gross_services_total"))
		self.assertTrue(old.items[0].is_print_hide("gross_amount"))
		self.assertFalse(old.items[0].is_print_hide("amount"))
		self.assertEqual(bill.reload().breakdown_status(), "Complete")
		self.assertEqual(bill.grand_total, 160)
		review = review_billing_year(year.name)
		self.assertFalse(review["summary"]["blockers"], review)
		totals = review["summary"]["totals"]
		self.assertIsNone(totals["gross"])
		self.assertIsNone(totals["discounts"])
		self.assertEqual(totals["net"], 320)
		self.assertEqual(review["summary"]["breakdown"]["known"], {"gross": 200, "discounts": 40})
		rate = (
			frappe.get_doc(
				dict(
					doctype="Service Rate",
					rate_name=self.fx.tag,
					service_type=st.name,
					rate_scope="Standard",
					service_category=cat.name,
					billing_basis="Flat Rate",
					effective_from="2026-02-01",
					retroactive_confirmed=1,
					flat_rate_price=250,
				)
			)
			.insert()
			.submit()
		)
		result = calculate_retroactive_bill(rate, bill)
		self.assertEqual(result["target_consolidated_total"], 710)
		self.assertEqual(result["target_discount"], 40)
		close_billing_year(year.name, review["revision"], 1)
		with self.assertRaises(frappe.ValidationError):
			calculate_retroactive_bill(rate, bill)

	def test_private_support_chain_and_failed_copy(self):
		from pathlib import Path

		contract = self.contract()
		file = _private_proof()
		url = file.file_url
		path = Path(frappe.get_site_path(url.lstrip("/")))
		public = Path(frappe.get_site_path("public", "files", path.name))
		content = path.read_bytes()
		doc, _ = self.issue(contract, supporting_document=url)
		for field, value in (
			("is_private", 0),
			("file_name", "other.pdf"),
			("content_hash", "other"),
			("attached_to_field", None),
			("attached_to_name", None),
			("file_url", "/files/other.pdf"),
			("content", b"replacement"),
		):
			with self.subTest(field=field), self.assertRaises(frappe.ValidationError):
				file.reload().set(field, value)
				file.save()
			self.assertFalse(public.exists())
			self.assertEqual(path.read_bytes(), content)
			self.assertEqual(doc.reload().supporting_document, url)
		with self.assertRaises(frappe.ValidationError):
			file.reload().save_file(content=b"replacement", overwrite=True)
		with self.assertRaises(frappe.ValidationError):
			file.reload().db_set("is_private", 0)
		with self.assertRaises(frappe.ValidationError):
			file.reload().create_attachment_copy("Service Contract", contract)
		doc.cancel_balance("Correction")
		with (
			patch.object(type(file), "after_insert", side_effect=RuntimeError),
			self.assertRaises(RuntimeError),
		):
			self.draft(contract, amended_from=doc.name, supporting_document=url)
		self.assertEqual(frappe.db.count("Historical Debt Balance", {"service_contract": contract}), 1)
		for _ in range(2):
			next_doc, _debt = self.issue(contract, amended_from=doc.name, supporting_document=url)
			self.assertEqual(doc.reload().docstatus, 2)
			self.assertEqual(next_doc.supporting_digest, doc.supporting_digest)
			self.assertEqual(path.read_bytes(), content)
			with self.assertRaises(frappe.ValidationError):
				file.reload().delete()
			doc = next_doc
			doc.cancel_balance("Correction")
		self.assertEqual(frappe.db.count("File", {"file_url": url, "is_private": 1}), 3)
		user = self.fx._make_user(["Auditor"])
		frappe.set_user(user)
		try:
			self.assertTrue(frappe.has_permission("File", "read", doc=file.name))
			with self.assertRaises(frappe.PermissionError):
				self.draft(contract, amended_from=doc.name, supporting_document=url)
		finally:
			frappe.set_user("Administrator")
		without_copy = self.draft(contract, amended_from=doc.name)
		self.assertFalse(without_copy.supporting_document)
		self.assertEqual(path.read_bytes(), content)

	def test_private_support_guards_explicit_file_content(self):
		from base64 import b64encode
		from pathlib import Path

		file = _private_proof()
		path = Path(file.get_full_path())
		content = path.read_bytes()
		doc, _ = self.issue(self.contract(), supporting_document=file.file_url)
		before = frappe.db.get_value("File", file.name, ["file_url", "is_private", "content_hash"])
		for args, kwargs in (
			((content,), {}),
			((), {"content": content}),
			((b64encode(content), True), {}),
			((), {"content": b64encode(content).decode(), "decode": True}),
		):
			with self.subTest(positional=bool(args), encoded=kwargs.get("decode", len(args) > 1)):
				candidate = frappe.new_doc("File", file_name=path.name, is_private=0)
				public_path = Path(candidate.get_full_path())
				with self.assertRaisesRegex(
					frappe.ValidationError, re.escape(frappe._("This file supports a formal historical debt balance."))
				):
					candidate.save_file(*args, **kwargs)
				self.assertFalse(public_path.exists())
				self.assertFalse(candidate.file_url)
				self.assertEqual(path.read_bytes(), content)
				self.assertEqual(frappe.db.get_value("File", file.name, ["file_url", "is_private", "content_hash"]), before)
				self.assertEqual(doc.reload().supporting_document, file.file_url)

	def test_mixed_refinancing(self):
		contract = self.contract()
		_doc, debt = self.issue(contract)
		_bill, monthly = self.fx._make_bill(contract, 2026, "January", "2026-01-01", "2026-01-31")
		ref = self.refinance(contract, [debt.name, monthly])
		self.assertEqual(ref.current_total_debt, 1200)
		self.assertEqual(debt.reload().outstanding_amount, 0)

	def year(self):
		return frappe.get_doc(
			dict(doctype="Billing Year", year_name=2014, start_date="2014-12-01", end_date="2014-12-31")
		).insert()

	def test_review_seal_and_replay(self):
		doc = self.year()
		result = review_billing_year(doc.name)
		seal = close_billing_year(doc.name, result["revision"], 1)
		self.assertEqual(seal["revision"], close_billing_year(doc.name, result["revision"], 1)["revision"])
		doc.reload()
		self.assertTrue(doc.is_closed)
		with self.assertRaises(frappe.ValidationError):
			doc.delete()
		doc.is_closed = 0
		with self.assertRaises(frappe.ValidationError):
			doc.save()

	def test_direct_close_and_rollback(self):
		doc = self.year()
		doc.is_closed = 1
		with self.assertRaises(frappe.PermissionError):
			doc.save()
		review = review_billing_year(doc.name)
		with patch.object(type(doc), "on_update", create=True, side_effect=RuntimeError):
			with self.assertRaises(RuntimeError):
				close_billing_year(doc.name, review["revision"], 1)
		self.assertFalse(doc.reload().is_closed)

	def test_closed_contract_exclusion_requires_absence_of_service(self):
		from qota.tests.regularization_transactions import RegularizationTransactions

		seed = self.contract()
		bill, _debt = self.fx._make_bill(seed, 2026, "January", "2026-01-01", "2026-01-31")
		contract = self.contract()
		frappe.db.set_value("Service Contract", contract, {"status": "Closed", "end_date": "2026-01-31"})

		def prepare():
			return RegularizationTransactions().prepare_mode(
				"Period Exclusion", service_contract=contract, first_billing_cycle=bill.billing_cycle
			)

		rejected, review = prepare()
		self.assertEqual(review["ready"], 0)
		rejected.delete()
		for service in frappe.get_all(
			"Contract Service", filters={"service_contract": contract}, pluck="name"
		):
			frappe.db.set_value(
				"Contract Service History", {"parent": service}, "operational_status", "Suspended"
			)
		exclusion, review = prepare()
		self.assertEqual(review["ready"], 1)
		exclusion.submit()
		self.assertEqual(frappe.db.get_value("Service Contract", contract, "status"), "Closed")
		self.assertFalse(frappe.db.exists("Debt Ledger Entry", {"service_contract": contract}))
		self.assertEqual(prepare()[1]["ready"], 0)

	def test_annual_coverage_with_unpaid_bill(self):
		contract = self.contract()
		year = frappe.get_doc(
			dict(doctype="Billing Year", year_name=2026, start_date="2026-01-01", end_date="2026-01-31")
		).insert()
		self.assertTrue(review_billing_year(year.name)["summary"]["blockers"])
		bill, debt = self.fx._make_bill(contract, 2026, "January", "2026-01-01", "2026-01-31")
		frappe.db.set_value("Billing Cycle", bill.billing_cycle, "status", "Completed")
		review = review_billing_year(year.name)
		self.assertFalse(review["summary"]["blockers"], review)
		close_billing_year(year.name, review["revision"], 1)
		with self.assertRaises(frappe.ValidationError):
			bill.cancel()
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "outstanding_amount"), 200)

	def test_retroactive_history_and_bounded_policy(self):
		from qota.service_management.doctype.contract_service.contract_service import (
			add_contract_service,
			change_service_plan,
			reconnect_service,
			suspend_service,
			terminate_service,
		)
		from qota.service_management.doctype.service_type.service_type import (
			record_controlled_historical_policy_revision,
			record_policy_revision,
		)

		st = self.fx._make_service_type("Span", policy_effective_from="2012-01-01", allow_discounts=1)
		cat = self.fx._make_category("Span", st.name)
		self.fx._make_recurring_rate(st.name, cat.name, 100, effective_from="2012-01-01")
		contract = self.fx._make_contract(cat.name, start_date="2013-12-01")
		cs = self.fx._get_service(contract, st.name)
		year = self.year()
		frappe.db.set_value("Billing Year", year.name, "is_closed", 1)
		effective = "2013-12-15"
		for action in (
			lambda: terminate_service(cs.name, effective, "Termination"),
			lambda: change_service_plan(cs.name, effective, billing_basis="Metered", notes="Plan"),
			lambda: add_contract_service(contract.name, st.name, effective, "Flat Rate"),
			lambda: suspend_service(cs.name, effective, "Arrears"),
			lambda: reconnect_service(cs.name, effective),
			lambda: record_policy_revision(st.name, effective, 0, "Full Charge", change_reason="Change"),
		):
			with self.assertRaisesRegex(frappe.ValidationError, year.name):
				action()
		self.assertEqual(cs.reload().status, "Active")
		record_policy_revision(st.name, "2030-01-01", 0, "Full Charge", change_reason="Future policy")
		st.reload()
		st.service_name += " Updated"
		st.save()
		other = self.fx._make_service_type("Bounded", policy_effective_from="2012-01-01", allow_discounts=1)
		record_policy_revision(
			other.name,
			"2014-01-01",
			1,
			"Full Charge",
			change_reason="Operations",
			min_overdue_monthly_count=3,
		)
		record_controlled_historical_policy_revision(
			other.name,
			effective,
			0,
			"Full Charge",
			change_reason="Ends before closure",
		)
		terminate_service(cs.name, "2015-01-01", "Later termination")

	def test_zero_and_partial_evidence(self):
		import json

		from qota.billing.doctype.monthly_bill.monthly_bill import service_breakdown_status

		values = dict(
			gross_services_total=0,
			service_discounts_total=0,
			net_services_subtotal=0,
			general_eligible_base=0,
			general_pct_discount_amount=0,
			general_fixed_discount_amount=0,
			grand_total=0,
			installment_total=0,
		)
		free = frappe._dict(**values, billing_details_json=json.dumps(values))
		self.assertEqual(service_breakdown_status(free), "Complete")
		free.billing_details_json = None
		self.assertEqual(service_breakdown_status(free), "Unavailable")
		free.installment_total = 500
		self.assertEqual(service_breakdown_status(free, installments_only=True), "Complete")
		free.billing_details_json = '{"gross_services_total": 0}'
		self.assertEqual(service_breakdown_status(free), "Partial")

	def test_legacy_year_does_not_suppress_open_year(self):
		year = self.year()
		frappe.db.set_value("Billing Year", year.name, "is_closed", 1)
		with self.assertRaises(frappe.ValidationError):
			year.reload().delete()
		contract = self.contract()
		self.fx._make_bill(contract, 2026, "January", "2026-01-01", "2026-01-31")
		self.assertGreater(review_billing_year("2026")["summary"]["blockers"], 0)


class HistoricalDebtConcurrency(unittest.TestCase):
	def _track_inserts(self):
		"""Track exact identities written by the fixture and its two MariaDB workers."""
		from contextvars import ContextVar

		from frappe.model.base_document import BaseDocument

		tracking = ContextVar("historical_debt_fixture", default=False)
		insert = BaseDocument.db_insert
		created = []
		settings = frappe.db.sql("SELECT field, value FROM `tabSingles` WHERE doctype='Collections Settings'")

		def tracked_insert(doc, *args, **kwargs):
			if not tracking.get():
				return insert(doc, *args, **kwargs)
			existing = (
				doc.name and kwargs.get("ignore_if_duplicate") and frappe.db.exists(doc.doctype, doc.name)
			)
			result = insert(doc, *args, **kwargs)
			if not existing:
				created.append((doc.doctype, doc.name))
			return result

		def cleanup():
			frappe.db.rollback()
			for doctype, name in reversed(created):
				frappe.db.delete(doctype, {"name": name})
				frappe.clear_document_cache(doctype, name)
			current = dict(
				frappe.db.sql("SELECT field, value FROM `tabSingles` WHERE doctype='Collections Settings'")
			)
			for key in current.keys() - dict(settings).keys():
				frappe.db.delete("Singles", {"doctype": "Collections Settings", "field": key})
			for key, value in settings:
				if key not in current or current[key] != value:
					frappe.db.set_single_value("Collections Settings", key, value, update_modified=False)
			frappe.clear_document_cache("Collections Settings")
			frappe.db.commit()

		def worker(fn):
			def run():
				token = tracking.set(True)
				try:
					return fn()
				finally:
					tracking.reset(token)

			return run

		self.addCleanup(cleanup)
		self.addCleanup(tracking.reset, tracking.set(True))
		self.enterContext(patch.object(BaseDocument, "db_insert", tracked_insert))
		return worker

	def setUp(self):
		from qota.tests import collections_concurrency_database as fixtures

		self.site = frappe.local.site
		if not self.site.startswith("test-"):
			raise RuntimeError("Disposable test site required")
		worker = self._track_inserts()
		self.fx = fixtures.CollectionsConcurrencyDatabaseTests()
		self.fx.setUp()
		self.run_threads = lambda site, a, b: fixtures._run_two_threads_isolated(site, worker(a), worker(b))

	def test_competing_private_amendments(self):
		from pathlib import Path

		contract, _, _ = self.fx._make_contract_with_service()
		file = _private_proof()
		path = Path(frappe.get_site_path(file.file_url.lstrip("/")))
		self.addCleanup(path.unlink, missing_ok=True)
		doc, _ = HistoricalDebtTests().issue(contract.name, supporting_document=file.file_url)
		doc.cancel_balance("Correction")
		frappe.db.commit()

		def replace():
			return (
				HistoricalDebtTests()
				.draft(
					contract.name,
					amended_from=doc.name,
					supporting_document=file.file_url,
				)
				.submit()
				.name
			)

		results = self.run_threads(self.site, replace, replace)
		frappe.db.rollback()
		self.assertEqual(sorted(r[0] for r in results), ["err", "ok"], results)
		self.assertNotIn("Deadlock", str(results))
		self.assertEqual(frappe.db.count("File", {"file_url": file.file_url}), 2)
		self.assertEqual(
			frappe.db.count("Debt Ledger Entry", {"service_contract": contract.name, "docstatus": 0}), 1
		)
		self.assertTrue(path.is_file())

	def test_calendar_lock_serializes_policy_and_service(self):
		from threading import Event

		from qota.billing.doctype.billing_year.billing_year import lock_calendar
		from qota.service_management.doctype.service_type.service_type import record_policy_revision

		fx = fixtures.PaymentsAdvancesRefinancingDatabaseTests()
		fx.tag = self.fx.tag
		st = fx._make_service_type("Unbilled", policy_effective_from="2012-01-01", allow_discounts=1)
		cat = fx._make_category("New", st.name)
		fx._make_recurring_rate(st.name, cat.name, 100, effective_from="2012-01-01")
		year = HistoricalDebtTests().year()
		revision = review_billing_year(year.name)["revision"]
		frappe.db.commit()
		sealed = Event()

		def close():
			lock_calendar(exclusive=True)
			sealed.set()
			return close_billing_year(year.name, revision, 1)["summary"]["digest"]

		def change():
			self.assertTrue(sealed.wait(10))
			with self.assertRaisesRegex(frappe.ValidationError, year.name):
				record_policy_revision(st.name, "2013-01-01", 0, "Full Charge", change_reason="New policy")
			with self.assertRaisesRegex(frappe.ValidationError, year.name):
				fx._make_contract(cat.name, start_date="2013-01-01")
			frappe.db.rollback()

		results = self.run_threads(self.site, close, change)
		self.assertEqual([r[0] for r in results], ["ok", "ok"], results)

	def test_competing_recognitions(self):
		contract, _service, _type = self.fx._make_contract_with_service()

		def recognize():
			return HistoricalDebtTests().draft(contract.name).submit().name

		results = self.run_threads(self.site, recognize, recognize)
		frappe.db.rollback()
		self.assertEqual(sorted(r[0] for r in results), ["err", "ok"], results)
		self.assertIn("ValidationError", str(results))
		self.assertEqual(frappe.db.count("Debt Ledger Entry", {"service_contract": contract.name}), 1)

	def test_concurrent_confirmation_replays_single_seal(self):
		year = frappe.get_doc(
			dict(doctype="Billing Year", year_name=2013, start_date="2013-12-01", end_date="2013-12-31")
		).insert()
		revision = review_billing_year(year.name)["revision"]
		frappe.db.commit()

		def close():
			return close_billing_year(year.name, revision, 1)["summary"]["digest"]

		a, b = self.run_threads(self.site, close, close)
		self.assertEqual(a[0], "ok", a)
		self.assertEqual(a, b)

	def test_cancellation_racing_payment(self):
		contract, _, _ = self.fx._make_contract_with_service()
		doc, debt = HistoricalDebtTests().issue(contract.name)
		frappe.db.commit()

		def pay():
			return (
				frappe.get_doc(
					dict(
						doctype="Payment Receipt",
						service_contract=contract.name,
						mode_of_payment="Cash",
						payment_date=local_today(),
						payment_items=[dict(debt_ledger_entry=debt.name, amount=1000)],
					)
				)
				.insert()
				.submit()
				.name
			)

		def cancel():
			return frappe.get_doc(doc.doctype, doc.name).cancel_balance("Duplicate entry")

		results = self.run_threads(self.site, pay, cancel)
		frappe.db.rollback()
		self.assertEqual(sorted(r[0] for r in results), ["err", "ok"], results)
		self.assertNotIn("Deadlock", str(results))
		doc.reload()
		debt.reload()
		self.assertIn((doc.docstatus, debt.docstatus, debt.paid_amount), [(1, 0, 1000), (2, 2, 0)])

	def test_substitution_racing_new_root(self):
		contract, _, _ = self.fx._make_contract_with_service()
		doc, _debt = HistoricalDebtTests().issue(contract.name)
		doc.cancel_balance("Original amount incorrect")
		frappe.db.commit()

		def replace():
			return HistoricalDebtTests().draft(contract.name, amended_from=doc.name).submit().name

		def duplicate():
			return HistoricalDebtTests().draft(contract.name).submit().name

		a, b = self.run_threads(self.site, replace, duplicate)
		self.assertEqual((a[0], b[0]), ("ok", "err"), (a, b))
		self.assertIn("ValidationError", b[1])

	def test_payment_racing_refinancing(self):
		contract, _, _ = self.fx._make_contract_with_service()
		_doc, debt = HistoricalDebtTests().issue(contract.name)
		frappe.db.commit()

		def pay():
			return (
				frappe.get_doc(
					dict(
						doctype="Payment Receipt",
						service_contract=contract.name,
						payment_date=local_today(),
						mode_of_payment="Cash",
						payment_items=[dict(debt_ledger_entry=debt.name, amount=1000)],
					)
				)
				.insert()
				.submit()
				.name
			)

		def refinance():
			return HistoricalDebtTests().refinance(contract.name, [debt.name]).name

		results = self.run_threads(self.site, pay, refinance)
		frappe.db.rollback()
		self.assertEqual(sorted(r[0] for r in results), ["err", "ok"], results)
		self.assertNotIn("Deadlock", str(results))
		debt.reload()
		self.assertEqual(debt.outstanding_amount, 0)
		self.assertIn((debt.paid_amount, debt.refinanced_amount), [(1000, 0), (0, 1000)])

	def test_confirmation_racing_new_cycle(self):
		year = frappe.get_doc(
			dict(doctype="Billing Year", year_name=2010, start_date="2010-12-01", end_date="2010-12-31")
		).insert()
		revision = review_billing_year(year.name)["revision"]
		frappe.db.commit()

		def close():
			return close_billing_year(year.name, revision, 1)["summary"]["digest"]

		def start_cycle():
			return (
				frappe.get_doc(
					dict(
						doctype="Billing Cycle",
						fiscal_year=year.name,
						fiscal_month="December",
						start_date=year.start_date,
						end_date=year.end_date,
						billing_basis="All",
						posting_date="2011-01-15",
					)
				)
				.insert()
				.name
			)

		results = self.run_threads(self.site, close, start_cycle)
		frappe.db.rollback()
		self.assertEqual(sorted(r[0] for r in results), ["err", "ok"], results)
		self.assertNotIn("Deadlock", str(results))
		self.assertEqual(
			year.reload().is_closed + frappe.db.count("Billing Cycle", {"fiscal_year": year.name}), 1
		)


class HistoricalCollectionTests(unittest.TestCase):
	def test_private_evidence_and_cash_custody(self):
		from qota.tests import treasury_collections_integration_database as treasury

		fixture = treasury.TreasuryCollectionsIntegrationDatabaseTests()
		self.addCleanup(fixture.doCleanups)
		fixture.setUp()
		cashier = fixture._create_user("history", ["Collections User"])
		frappe.get_doc(dict(doctype="Collection User", user=cashier, enabled=1)).insert()
		point = frappe.get_doc(
			dict(doctype="Collection Point", point_name=fixture.tag, access_mode="Open Access", enabled=1)
		).insert()
		cycle = fixture._enable_treasury()
		fixture._open_balance("Collection Point", point.name, 20)
		contract = fixture._make_full_service_stack()["c1"].name
		from io import BytesIO

		from pypdf import PdfWriter

		proof = BytesIO()
		pdf = PdfWriter()
		pdf.add_blank_page(width=100, height=100)
		pdf.write(proof)
		url = fixture._make_private_file("evidence.pdf", proof.getvalue())
		count = frappe.db.count("Treasury Ledger Entry")
		doc, debt = HistoricalDebtTests().issue(contract, supporting_document=url)
		self.assertTrue(doc.supporting_digest)
		self.assertEqual(frappe.db.count("Treasury Ledger Entry"), count)
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc("File", {"file_url": url}).delete()
		frappe.set_user(cashier)
		self.assertFalse(frappe.has_permission(doc.doctype, "cancel", doc=doc))
		treasury.open_cash_session(point.name, counted_opening_cash=20)
		frappe.get_doc(
			dict(
				doctype="Payment Receipt",
				service_contract=contract,
				payment_date=local_now(),
				mode_of_payment="Cash",
				payment_items=[dict(debt_ledger_entry=debt.name, amount=1000)],
			)
		).insert().submit()
		self.assertEqual(
			treasury.get_container_balances("Collection Point", point.name, cycle)["physical_balance"], 1020
		)

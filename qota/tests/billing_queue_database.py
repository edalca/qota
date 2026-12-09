"""Opt-in end-to-end test. Commits fixtures only on a disposable billing site."""

from contextlib import contextmanager
from datetime import timedelta
import subprocess
import sys
import unittest
from unittest.mock import patch

import frappe
from frappe.utils import add_months, getdate, today
from frappe.utils import background_jobs
from rq import Queue, SimpleWorker

from qota.billing import tasks
from qota.billing.utils import generate_bills_for_periods
from qota.service_management.doctype.contract_service.contract_service import activate_service
from qota.tests import consolidated_billing_database as fixtures


@contextmanager
def isolated_queue(site):
	if not site.startswith("billing-queue-review-"):
		raise ValueError("A disposable billing site is required")
	queue = Queue(site, connection=background_jobs.get_redis_conn())
	with patch.object(background_jobs, "get_queue", return_value=queue):
		yield queue


def work(site):
	frappe.init(site=site, sites_path=".")
	frappe.connect()
	with isolated_queue(site) as queue:
		SimpleWorker([queue], connection=queue.connection).work(burst=True, logging_level="WARNING")


class BillingQueueTests(unittest.TestCase):
	def test_scheduled_backlog_and_late_readings(self):
		site = frappe.local.site
		if not site.startswith("billing-queue-review-") or frappe.db.count("Billing Cycle"):
			self.skipTest("Requires an empty disposable billing site")
		frappe.set_user("Administrator")
		fx = fixtures.ConsolidatedBillingDatabaseTests()
		fx.setUp()
		fx.stack.close()
		now = getdate(today())
		# Use two completed cycles whose five-day windows have already closed.
		last_end = now.replace(day=1) - timedelta(days=1)
		if now.day < 6:
			last_end = last_end.replace(day=1) - timedelta(days=1)
		second_start = last_end.replace(day=1)
		first_start = add_months(second_start, -1)
		first_end = second_start - timedelta(days=1)
		for key, value in (("auto_billing_enabled", 1), ("cycle_start_day", 1), ("reading_window_days", 5)):
			frappe.db.set_single_value("Billing Settings", key, value)
		frappe.clear_document_cache("Billing Settings", "Billing Settings")
		year = fx._ensure_billing_year(first_start.year)
		if second_start.year != first_start.year:
			fx._ensure_billing_year(second_start.year)
		cs_by_basis = {}
		for basis in ("Flat Rate", "Metered"):
			st = fx._make_service_type(basis, effective_from=str(first_start))
			cat = fx._make_category(basis, (st, basis))
			fx._make_service_rate(service_type=st, service_category=cat, billing_basis=basis,
			                      effective_from=str(first_start), flat_rate_price=100, fixed_charge=100,
			                      ranges=[{"from_unit":0, "to_unit":0, "price_per_unit":2}] if basis=="Metered" else [])
			contract = fx._make_contract(fx._make_subscriber(), fx._make_premises(), cat, str(first_start))
			service = fx._get_service(contract.name, st)
			if basis == "Metered":
				activate_service(service.name, str(first_start), meter_id="M")
				service.reload()
			cs_by_basis[basis] = service
		first = frappe.get_doc(dict(doctype="Billing Cycle", fiscal_year=year, fiscal_month=first_start.strftime("%B"),
		                            billing_basis="All", start_date=first_start, end_date=first_end, posting_date=now)).insert()
		frappe.db.commit()

		with isolated_queue(site) as queue:
			with patch.object(tasks, "today", return_value=str(first_end + timedelta(days=5))):
				tasks.run_monthly_billing_cycle()
			self.assertEqual(frappe.db.get_value("Billing Cycle", first.name, "docstatus"), 0)
			first.submit()
			self.assertEqual(queue.count, 0)
			frappe.db.rollback()
			self.assertEqual(queue.count, 0)

			def run_scheduled_job():
				job = frappe.enqueue(tasks.run_monthly_billing_cycle, queue="long", enqueue_after_commit=True)
				self.assertIsNone(job)
				self.assertEqual(queue.count, 0)
				frappe.db.commit()
				self.assertEqual(queue.count, 1)
				cmd = [sys.executable, "-c", "import sys; from qota.tests.billing_queue_database import work; work(sys.argv[1])", site]
				result = subprocess.run(cmd, capture_output=True, timeout=120)
				self.assertEqual(result.returncode, 0)
				self.assertEqual(queue.failed_job_registry.count, 0)
				frappe.db.rollback()

			run_scheduled_job()
			cycles = frappe.get_all("Billing Cycle", fields=["name","status","start_date"], order_by="start_date")
			self.assertEqual([c.start_date for c in cycles], [first_start, second_start])
			self.assertEqual([c.status for c in cycles], ["Pending", "Pending"])
			self.assertEqual(frappe.db.count("Monthly Bill", {"docstatus":1}), 2)
			meter = cs_by_basis["Metered"]
			with self.assertRaisesRegex(frappe.ValidationError, "Missing Monthly Bill"):
				frappe.get_doc({
					"doctype": "Monthly Bill",
					"billing_cycle": cycles[1].name,
					"fiscal_year": fx._ensure_billing_year(second_start.year),
					"fiscal_month": second_start.strftime("%B"),
					"start_date": second_start,
					"end_date": last_end,
					"service_contract": meter.service_contract,
					"posting_date": now,
				}).insert()

			response = generate_bills_for_periods(meter.service_contract, [{
				"billing_cycle": cycles[1].name, "year": fx._ensure_billing_year(second_start.year),
				"month": second_start.strftime("%B"), "start_date": str(second_start), "end_date": str(last_end),
			}])
			self.assertIn("Missing Monthly Bill", response)

			def reading(cycle, value, end):
				return frappe.get_doc(dict(doctype="Meter Reading", contract_service=meter.name,
				                           billing_cycle=cycle.name, reading_type="Periodic", current_reading=value,
				                           reading_date=end+timedelta(days=7), exception_reason="Late access")).insert()
			with self.assertRaises(frappe.ValidationError):
				reading(cycles[1], 55, last_end)
			for cycle, value, end, consumption in zip(cycles, (30,55), (first_end,last_end), (30,25)):
				row = reading(cycle, value, end)
				row.submit()
				self.assertEqual((row.is_late_reading,row.consumption), (1,consumption))
			frappe.db.commit()
			run_scheduled_job()
			def snapshot():
				return frappe.get_all("Monthly Bill", filters={"docstatus":1}, fields=["name","grand_total"], order_by="name")
			bills = snapshot()
			meter_cycles = frappe.get_all(
				"Monthly Bill", filters={"service_contract": meter.service_contract, "docstatus": 1},
				order_by="creation asc", pluck="billing_cycle",
			)
			self.assertEqual(meter_cycles, [c.name for c in cycles])
			self.assertEqual(sorted(b.grand_total for b in bills), [100,100,150,160])
			self.assertEqual(frappe.db.count("Billing Cycle", {"status":"Completed"}), 2)
			self.assertEqual(frappe.db.count("Debt Ledger Entry"), 4)
			run_scheduled_job()
			self.assertEqual(snapshot(), bills)
			self.assertEqual(frappe.db.count("Debt Ledger Entry"), 4)

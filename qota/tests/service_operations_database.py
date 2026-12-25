# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Database integration tests for Service Operations and Non-Recurring Charges."""

from contextlib import ExitStack
from datetime import date, timedelta
import unittest
import uuid
from unittest.mock import patch

import frappe
from frappe.model.document import Document
from frappe.utils import add_days, flt, getdate

from qota.collections.doctype.payment_receipt.payment_receipt import cancel_payment_receipt_with_reason
from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import record_advance_credit
from qota.billing.doctype.connection_bill.connection_bill import get_connection_charge_preview
from qota.billing.doctype.service_charge.service_charge import (
	can_create_infraction_suspension,
	get_service_charge_preview,
)
from qota.billing.doctype.service_charge_rate.service_charge_rate import (
	MissingServiceChargeRate,
	resolve_service_charge_rate,
)
from qota.service_management.doctype.service_charge_type.service_charge_type import (
	ensure_native_charge_types,
	get_native_charge_type,
)
from qota.billing.engine import resolve_rate_for_day
from qota.service_management.doctype.service_contract.service_contract import (
	evaluate_contract_closure,
)
from qota.service_management.doctype.contract_service.contract_service import (
	add_contract_service,
	terminate_service,
)
from qota.service_management.doctype.contract_service.contract_service import (
	activate_service,
)
from qota.service_management.doctype.service_status_cycle.service_status_cycle import (
	cancel_scheduled_suspension,
	create_cycles_by_contract,
	evaluate_service_suspension_eligibility,
	execute_reconnection,
	execute_suspension,
	get_eligible_services_for_contract,
	issue_reconnection_order,
	schedule_reconnection,
)
from qota.service_management.doctype.service_type.service_type import (
	get_effective_policy_revision,
	record_policy_revision,
)
from qota.service_management.events import (
	register_domain_event_subscriber,
	unregister_domain_event_subscriber,
)
from qota.service_management.service_policy_weekdays import WEEKDAY_NAMES


def connect_local():
	site = frappe.local.site if getattr(frappe.local, "site", None) else "qota.localhost"
	frappe.init(site=site, sites_path="/home/frappe/frappe-bench/sites")
	frappe.connect()
	frappe.set_user("Administrator")


class ServiceOperationsDatabaseTests(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		self.stack = ExitStack()
		self.stack.enter_context(patch.object(frappe.db, "commit", lambda: None))
		self.addCleanup(self.stack.close)
		self.addCleanup(frappe.db.rollback)
		self.tag = uuid.uuid4().hex[:8]
		self.reason = frappe.get_doc({
			"doctype": "Suspension Reason", "reason_name": f"Request {self.tag}", "enabled": 1,
		}).insert().name
		frappe.db.set_single_value("Billing Settings", "cycle_start_day", 1)
		frappe.db.set_single_value("Billing Settings", "days_until_due", 15)
		frappe.db.set_single_value("Billing Settings", "reading_window_days", 5)
		frappe.db.set_single_value("Billing Settings", "allow_connection_charge_modification", 0)
		frappe.db.set_single_value("Billing Settings", "allow_reconnection_charge_modification", 0)
		frappe.db.set_single_value("Billing Settings", "allow_fine_modification", 0)
		frappe.db.set_single_value("Billing Settings", "allow_surcharge_modification", 0)
		ensure_native_charge_types()
		self.fine_reason = frappe.get_doc({
			"doctype": "Suspension Reason", "reason_name": f"Fine {self.tag}", "requires_unpaid_fine": 1,
		}).insert().name

	def _make_user(self, roles: list[str]) -> str:
		email = f"service-operations-{uuid.uuid4().hex[:6]}@qota.test"
		u = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "Service Operations",
				"last_name": "User",
				"user_type": "System User",
				"send_welcome_email": 0,
				"roles": [{"role": r} for r in roles],
			}
		).insert(ignore_permissions=True)
		return u.name

	def _make_subscriber(self):
		return frappe.get_doc(
			{
				"doctype": "Subscriber",
				"full_name": f"Service Operations Subscriber {self.tag} {uuid.uuid4().hex[:4]}",
				"id_type": "Passport",
				"id_number": uuid.uuid4().hex[:10].upper(),
			}
		).insert(ignore_permissions=True)

	def _make_premises(self):
		return frappe.get_doc(
			{
				"doctype": "Premises",
				"sector": f"Sec-{self.tag}",
				"block": uuid.uuid4().hex[:4],
				"house_number": uuid.uuid4().hex[:4],
			}
		).insert(ignore_permissions=True)

	def _make_contract(self, service_category, subscriber=None, premises=None, start_date="2026-01-01"):
		sub = subscriber or self._make_subscriber()
		prem = premises or self._make_premises()
		c = frappe.get_doc(
			{
				"doctype": "Service Contract",
				"subscriber": sub.name,
				"premises": prem.name,
				"start_date": start_date,
				"service_category": service_category,
			}
		).insert(ignore_permissions=True)
		c.submit()
		return c

	def _make_service_type(self, suffix, **overrides):
		payload = {
			"doctype": "Service Type",
			"service_name": f"ST-{suffix}-{self.tag}",
			"policy_effective_from": "2026-01-01",
			"allowed_billing_modalities": "Both",
			"incomplete_period_policy": "Full Charge",
			"is_suspendable": 1,
			"allow_suspension_for_arrears": 1,
			"allow_suspension_for_refinancing_arrears": 1,
			"allowed_reasons": [{"administrative_reason": name} for name in (self.reason, self.fine_reason)],
			"min_overdue_monthly_count": 2,
			"min_overdue_monthly_amount": 0,
			"min_overdue_refinancing_count": 1,
			"min_overdue_refinancing_amount": 0,
			"grace_period_days": 0,
			"min_suspension_notice_days": 0,
			"allowed_suspension_weekdays": [{"weekday": day} for day in WEEKDAY_NAMES[:5]],
			"allowed_reconnection_weekdays": [{"weekday": day} for day in WEEKDAY_NAMES[:5]],
			"requires_technical_cut": 1,
			"requires_technical_reconnection": 1,
			"allows_fines": 1,
			"requires_connection_charge": 0,
		}
		payload.update(overrides)
		return frappe.get_doc(payload).insert(ignore_permissions=True)

	def _make_category(self, suffix, *service_types, metered=()):
		return frappe.get_doc(
			{
				"doctype": "Service Category",
				"service_name": f"CAT-{suffix}-{self.tag}",
				"members": [
					{"service_type": st, "billing_basis": "Metered" if st in metered else "Flat Rate"}
					for st in service_types
				],
				"is_active": 1,
			}
		).insert(ignore_permissions=True)

	def _make_recurring_rate(self, st_name, cat_name, price=100, basis="Flat Rate", effective_from="2026-01-01"):
		r = frappe.get_doc(
			{
				"doctype": "Service Rate",
				"rate_name": f"Rate-{cat_name}-{price}-{self.tag}",
				"rate_scope": "Standard",
				"service_type": st_name,
				"service_category": cat_name,
				"billing_basis": basis,
				"effective_from": effective_from,
				"flat_rate_price": price if basis == "Flat Rate" else 0,
				"is_active": 1,
			}
		).insert(ignore_permissions=True)
		r.submit()
		return r

	def _get_service(self, contract_name, service_type):
		return frappe.get_doc("Contract Service", {"service_contract": contract_name, "service_type": service_type})

	def _make_charge_type(self, name_suffix, category, allows_infraction=0):
		return frappe.get_doc(
			{
				"doctype": "Service Charge Type",
				"charge_name": f"{name_suffix}-{self.tag}",
				"charge_code": f"{name_suffix.upper()}_{self.tag}",
				"charge_category": category,
				"allows_infraction_suspension": allows_infraction,
				"is_active": 1,
			}
		).insert(ignore_permissions=True)

	def _make_charge_rate(
		self,
		charge_type,
		amount,
		*,
		scope="General",
		service_type=None,
		service_category=None,
		suspension_reason=None,
		administrative_reason=None,
		effective_from="2026-01-01",
	):
		r = frappe.get_doc(
			{
				"doctype": "Service Charge Rate",
				"charge_type": charge_type,
				"scope": scope,
				"service_type": service_type,
				"service_category": service_category,
				"suspension_reason": suspension_reason,
				"administrative_reason": administrative_reason,
				"effective_from": effective_from,
				"amount": amount,
			}
		).insert(ignore_permissions=True)
		r.submit()
		return r

	def _make_cycle_and_bill(self, contract_name, year, month_name, start_date, end_date):
		if not frappe.db.exists("Billing Year", str(year)):
			frappe.get_doc(
				{
					"doctype": "Billing Year",
					"year_name": str(year),
					"start_date": f"{year}-01-01",
					"end_date": f"{year}-12-31",
				}
			).insert(ignore_permissions=True)
		existing_cycle = frappe.db.get_value(
			"Billing Cycle", {"fiscal_year": str(year), "fiscal_month": month_name, "docstatus": ["!=", 2]}, "name"
		)
		if existing_cycle:
			cycle = frappe.get_doc("Billing Cycle", existing_cycle)
		else:
			cycle = frappe.get_doc(
				{
					"doctype": "Billing Cycle",
					"fiscal_year": str(year),
					"fiscal_month": month_name,
					"start_date": start_date,
					"end_date": end_date,
					"billing_basis": "All",
					"reading_window_days_applied": 5,
					"reading_window_start": start_date,
					"reading_window_end": end_date,
					"earliest_billing_date": start_date,
					"posting_date": end_date,
				}
			).insert(ignore_permissions=True)
			cycle.flags.ignore_validate = True
			cycle.docstatus = 1
			cycle.db_update()
		bill_today = str(
			max(
				add_days(getdate(cycle.end_date), 10),
				getdate(cycle.earliest_billing_date or cycle.end_date),
			)
		)
		with (
			patch("qota.billing.doctype.monthly_bill.monthly_bill.today", return_value=bill_today),
			patch("qota.billing.engine.frappe.utils.today", return_value=bill_today),
		):
			mb = frappe.get_doc(
				{
					"doctype": "Monthly Bill",
					"service_contract": contract_name,
					"billing_cycle": cycle.name,
					"fiscal_year": cycle.fiscal_year,
					"fiscal_month": cycle.fiscal_month,
					"start_date": cycle.start_date,
					"end_date": cycle.end_date,
					"posting_date": bill_today,
				}
			).insert(ignore_permissions=True)
			mb.submit()
		return mb

	# ------------------------------------------------------------------
	# 1. Service Charge Type, Service Charge Rate & Modification Toggles
	# ------------------------------------------------------------------

	def test_governance_category_remains_available_to_billing_and_rates(self):
		from frappe.desk.search import search_widget

		st = self._make_service_type("SharedCategory")
		category = self._make_category("SharedCategory", st.name)
		rate = self._make_recurring_rate(st.name, category.name, price=175)
		contract = self._make_contract(category.name)
		service = self._get_service(contract.name, st.name)
		self.assertEqual(category.meta.module, "Service Management")
		self.assertEqual(service.service_category, category.name)
		self.assertEqual(
			resolve_rate_for_day(
				service_type=st.name,
				service_category=category.name,
				contract_service=service.name,
				billing_basis="Flat Rate",
				target_date=date(2026, 4, 6),
			).name,
			rate.name,
		)

		for role, can_write in (("Billing User", False), ("Billing Manager", True)):
			with self.subTest(role=role):
				frappe.set_user(self._make_user([role]))
				try:
					category.check_permission("read")
					self.assertEqual(bool(frappe.has_permission(category.doctype, "write", doc=category)), can_write)
					matches = search_widget(category.doctype, category.name, as_dict=True)
					self.assertIn(category.name, [row.name for row in matches])
				finally:
					frappe.set_user("Administrator")

	def test_structured_weekdays_control_each_transition_and_keep_revision_history(self):
		st = self._make_service_type(
			"WeekdayPolicy",
			allowed_suspension_weekdays=[{"weekday": "Monday"}],
			allowed_reconnection_weekdays=[{"weekday": "Wednesday"}],
			requires_technical_cut=0,
			requires_technical_reconnection=0,
		)
		cat = self._make_category("WeekdayCategory", st.name)
		self._make_recurring_rate(st.name, cat.name)
		contract = self._make_contract(cat.name)
		service = self._get_service(contract.name, st.name)

		def suspend(order_date, scheduled_date):
			cycle = frappe.get_doc(
				{
					"doctype": "Service Status Cycle",
					"service_contract": contract.name,
					"contract_service": service.name,
					"suspension_reason": "Administrative",
					"administrative_reason": self.reason,
					"suspension_notes": "Requested",
					"suspension_order_date": order_date,
					"scheduled_suspension_date": scheduled_date,
				}
			).insert()
			cycle.submit()
			return cycle.name

		with self.assertRaisesRegex(frappe.ValidationError, "weekday not permitted"):
			suspend("2026-04-06", "2026-04-07")

		cycle = suspend("2026-04-06", "2026-04-06")
		with self.assertRaisesRegex(frappe.ValidationError, "weekday not permitted"):
			execute_suspension(cycle, "2026-04-07")
		execute_suspension(cycle, "2026-04-06")
		self._make_charge_rate(get_native_charge_type("Reconnection"), 0, scope="Service Type",
			service_type=st.name, suspension_reason="Administrative", administrative_reason=self.reason)
		issue_reconnection_order(cycle, "2026-04-06")
		with self.assertRaisesRegex(frappe.ValidationError, "weekday not permitted"):
			schedule_reconnection(cycle, "2026-04-07")
		schedule_reconnection(cycle, "2026-04-08")
		with self.assertRaisesRegex(frappe.ValidationError, "weekday not permitted"):
			execute_reconnection(cycle, "2026-04-09")
		execute_reconnection(cycle, "2026-04-08")

		record_policy_revision(
			st.name, "2026-04-13", 0, "Full Charge", change_reason="Remove weekday restrictions",
			allowed_suspension_weekdays=[], allowed_reconnection_weekdays=[],
		)
		historical = get_effective_policy_revision(st.name, "2026-04-08")
		self.assertEqual(historical["allowed_suspension_weekdays"], [{"weekday": "Monday"}])
		self.assertEqual(historical["allowed_reconnection_weekdays"], [{"weekday": "Wednesday"}])
		current = get_effective_policy_revision(st.name, "2026-04-14")
		self.assertEqual(current["allowed_suspension_weekdays"], [])
		self.assertEqual(current["allowed_reconnection_weekdays"], [])

		revision = frappe.get_doc("Service Type Policy Revision", historical.name)
		revision.flags._authorized_policy_revision = True
		revision.set("allowed_suspension_weekdays", [{"weekday": "Sunday"}])
		with self.assertRaisesRegex(frappe.PermissionError, "cannot be removed"):
			revision.save(ignore_permissions=True)

		cycle = suspend("2026-04-13", "2026-04-14")
		execute_suspension(cycle, "2026-04-14")
		issue_reconnection_order(cycle, "2026-04-14")
		schedule_reconnection(cycle, "2026-04-16")
		execute_reconnection(cycle, "2026-04-16")
		self.assertEqual(frappe.db.get_value("Service Status Cycle", cycle, "status"), "Completed")

	def test_01_charge_type_native_invariants_and_rate_hierarchy(self):
		conn_type = get_native_charge_type("Connection")
		reconn_type = get_native_charge_type("Reconnection")

		# Duplicate native concepts blocked
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Service Charge Type",
					"charge_name": f"Dup Conn {self.tag}",
					"charge_code": f"DUPCONN_{self.tag}",
					"charge_category": "Connection",
				}
			).insert()

		# Deactivating or deleting native concepts blocked
		ct_conn = frappe.get_doc("Service Charge Type", conn_type)
		ct_conn.is_active = 0
		with self.assertRaises(frappe.ValidationError):
			ct_conn.save()
		ct_conn.reload()
		with self.assertRaises(frappe.ValidationError):
			ct_conn.delete()

		# allows_infraction_suspension allowed only for Fine
		with self.assertRaises(frappe.ValidationError):
			self._make_charge_type("BadSurcharge", "Surcharge", allows_infraction=1)

		st = self._make_service_type("RateHier")
		cat_a = self._make_category("CatA", st.name)
		cat_b = self._make_category("CatB", st.name)

		# suspension_reason disallowed on Connection / Fine / Surcharge
		fine_type = self._make_charge_type("Fine1", "Fine", allows_infraction=1)
		with self.assertRaises(frappe.ValidationError):
			self._make_charge_rate(fine_type.name, 200, suspension_reason="Arrears")

		# Missing rate raises MissingServiceChargeRate
		surcharge_type = self._make_charge_type("Sur1", "Surcharge")
		with self.assertRaises(MissingServiceChargeRate):
			resolve_service_charge_rate(surcharge_type.name, "2026-03-01", service_type=st.name)

		# Hierarchy: Service Category > Service Type > General
		r_gen = self._make_charge_rate(conn_type, 1000, scope="General", effective_from="2026-01-01")
		r_st = self._make_charge_rate(conn_type, 1200, scope="Service Type", service_type=st.name, effective_from="2026-01-01")
		r_cat = self._make_charge_rate(conn_type, 1500, scope="Service Category", service_type=st.name, service_category=cat_a.name, effective_from="2026-01-01")

		self.assertEqual(resolve_service_charge_rate(conn_type, "2026-02-01", service_type=st.name, service_category=cat_a.name).name, r_cat.name)
		self.assertEqual(resolve_service_charge_rate(conn_type, "2026-02-01", service_type=st.name, service_category=cat_b.name).name, r_st.name)
		st_other = self._make_service_type("OtherRate")
		self.assertEqual(resolve_service_charge_rate(conn_type, "2026-02-01", service_type=st_other.name).name, r_gen.name)

		# Strictly ascending effective_from auto-closes previous rate; 0 is valid amount
		r_cat2 = self._make_charge_rate(
			conn_type, 0, scope="Service Category", service_type=st.name, service_category=cat_a.name, effective_from="2026-06-01"
		)
		r_cat.reload()
		self.assertEqual(str(r_cat.effective_to), "2026-05-31")
		self.assertEqual(r_cat.status, "Superseded")
		self.assertEqual(resolve_service_charge_rate(conn_type, "2026-05-31", service_type=st.name, service_category=cat_a.name).name, r_cat.name)
		self.assertEqual(resolve_service_charge_rate(conn_type, "2026-06-01", service_type=st.name, service_category=cat_a.name).amount, 0.0)

		with self.assertRaises(frappe.ValidationError):
			self._make_charge_rate(
				conn_type, 1800, scope="Service Category", service_type=st.name, service_category=cat_a.name, effective_from="2026-05-01"
			)

		# Reconnection requires suspension_reason; Subscriber Request 0 valid
		self._make_charge_rate(reconn_type, 350, scope="Service Type", service_type=st.name, suspension_reason="Arrears", effective_from="2026-01-01")
		self._make_charge_rate(reconn_type, 0, scope="Service Type", service_type=st.name, suspension_reason="Administrative", administrative_reason=self.reason, effective_from="2026-01-01")
		self.assertEqual(
			resolve_service_charge_rate(reconn_type, "2026-03-01", service_type=st.name, suspension_reason="Administrative", administrative_reason=self.reason).amount,
			0.0,
		)

	def test_02_connection_bill_service_charge_and_independent_mod_flags(self):
		conn_type = get_native_charge_type("Connection")
		self._make_charge_rate(conn_type, 1500, scope="General", effective_from="2026-01-01")
		fine_type = self._make_charge_type("Tamper", "Fine", allows_infraction=1)
		sur_type = self._make_charge_type("AdminFee", "Surcharge")
		self._make_charge_rate(fine_type.name, 500, scope="General", effective_from="2026-01-01")
		self._make_charge_rate(sur_type.name, 75, scope="General", effective_from="2026-01-01")

		st_water = self._make_service_type("WaterConn", requires_connection_charge=1)
		st_trash = self._make_service_type("TrashConn", requires_connection_charge=1)
		category = self._make_category("Connections", st_water.name, st_trash.name)
		self._make_recurring_rate(st_water.name, category.name)
		self._make_recurring_rate(st_trash.name, category.name)
		c = self._make_contract(category.name)
		cs_w = self._get_service(c.name, st_water.name)
		cs_t = self._get_service(c.name, st_trash.name)

		# Direct activation blocked until Connection Bill paid
		with self.assertRaisesRegex(frappe.ValidationError, "connection charge"):
			activate_service(cs_w.name, "2026-01-05")

		# Modification disabled on Connection Bill
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Connection Bill",
					"service_contract": c.name,
					"contract_service": cs_w.name,
					"posting_date": "2026-01-01",
					"amount": 1200,
				}
			).insert()

		# Two Connection Bills on the same contract (FND-18 resolved)
		cb_w = frappe.get_doc(
			{
				"doctype": "Connection Bill",
				"service_contract": c.name,
				"contract_service": cs_w.name,
				"posting_date": "2026-01-01",
			}
		).insert()
		cb_w.submit()
		frappe.db.set_single_value("Billing Settings", "allow_connection_charge_modification", 1)
		cb_t = frappe.get_doc(
			{
				"doctype": "Connection Bill",
				"service_contract": c.name,
				"contract_service": cs_t.name,
				"posting_date": "2026-01-02",
				"amount": 900,
				"modification_reason": "Promotional connection",
			}
		).insert()
		cb_t.submit()
		self.assertEqual((cb_t.default_amount, cb_t.amount, cb_t.is_amount_modified), (1500.0, 900.0, 1))

		# Fine flag vs Surcharge flag independent: enabling Fine doesn't enable Surcharge
		frappe.db.set_single_value("Billing Settings", "allow_fine_modification", 1)
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Service Charge",
					"service_contract": c.name,
					"contract_service": cs_w.name,
					"charge_type": sur_type.name,
					"posting_date": "2026-01-10",
					"amount": 50,
					"modification_reason": "Try bypass",
					"description": "Surcharge mod test",
				}
			).insert()

		# Pay cb_w and activate cs_w
		dle_cb_w = frappe.db.get_value(
			"Debt Ledger Entry", {"reference_doctype": "Connection Bill", "reference_name": cb_w.name}, "name"
		)
		pr = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": c.name,
				"payment_date": "2026-01-05 10:00:00",
				"mode_of_payment": "Cash",
				"payment_items": [
					{"payment_concept": "Connection Fee", "amount": 1500, "debt_ledger_entry": dle_cb_w}
				],
			}
		).insert()
		pr.submit()
		activate_service(cs_w.name, "2026-01-05")
		self.assertEqual(frappe.db.get_value("Contract Service", cs_w.name, "status"), "Active")

		# Cancelling cb_w blocked after activation
		cb_w.reload()
		with self.assertRaises(frappe.ValidationError):
			cb_w.cancel()

		# Two Service Charges in same month succeed (FND-18) & Terminated service blocked
		sc1 = frappe.get_doc(
			{
				"doctype": "Service Charge",
				"service_contract": c.name,
				"contract_service": cs_w.name,
				"charge_type": fine_type.name,
				"posting_date": "2026-01-12",
				"description": "Illegal tap 1",
			}
		).insert()
		sc1.submit()
		sc2 = frappe.get_doc(
			{
				"doctype": "Service Charge",
				"service_contract": c.name,
				"contract_service": cs_w.name,
				"charge_type": sur_type.name,
				"posting_date": "2026-01-13",
				"description": "Admin surcharge 1",
			}
		).insert()
		sc2.submit()
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", {"reference_name": sc2.name}, "entry_type"), "Surcharge")

		btn_check = can_create_infraction_suspension(sc1.name)
		self.assertTrue(btn_check["eligible"])

		terminate_service(cs_w.name, "2026-01-20", "Terminated")
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc(
				{
					"doctype": "Service Charge",
					"service_contract": c.name,
					"contract_service": cs_w.name,
					"charge_type": fine_type.name,
					"posting_date": "2026-01-21",
					"description": "After term",
				}
			).insert()

	# ------------------------------------------------------------------
	# 2. Service Attribution, Monthly vs Refinancing & Create by Contract
	# ------------------------------------------------------------------

	def test_03_independent_arrears_attribution_and_create_by_contract(self):
		st_w = self._make_service_type(
			"Water Arrears",
			min_overdue_monthly_count=2,
			min_overdue_monthly_amount=0,
			min_overdue_refinancing_count=1,
			min_overdue_refinancing_amount=0,
			min_suspension_notice_days=2,
			allowed_suspension_weekdays=[{"weekday": "Monday"}, {"weekday": "Wednesday"}, {"weekday": "Friday"}],
		)
		st_t = self._make_service_type("Trash Arrears", min_overdue_monthly_count=2)
		category = self._make_category("WaterCat", st_w.name)
		self._make_recurring_rate(st_w.name, category.name, 100)
		c = self._make_contract(category.name)
		cs_w = self._get_service(c.name, st_w.name)
		# A catalog addition leaves existing assignments untouched until the dated operation.
		category.append("members", {"service_type": st_t.name, "billing_basis": "Flat Rate"})
		category.save()
		self._make_recurring_rate(st_t.name, category.name, 50)
		add_contract_service(c.name, st_t.name, "2026-03-01")
		cs_t = self._get_service(c.name, st_t.name)

		mb_jan = self._make_cycle_and_bill(c.name, 2026, "January", "2026-01-01", "2026-01-31")
		mb_feb = self._make_cycle_and_bill(c.name, 2026, "February", "2026-02-01", "2026-02-28")
		# Mark due_dates clearly past
		frappe.db.set_value("Debt Ledger Entry", {"reference_name": mb_jan.name}, "due_date", "2026-02-15")
		frappe.db.set_value("Debt Ledger Entry", {"reference_name": mb_feb.name}, "due_date", "2026-03-15")

		# Trash only had 0 bills in Jan/Feb -> NOT eligible; Water IS eligible
		elig_list = get_eligible_services_for_contract(
			c.name, "Arrears", suspension_order_date="2026-04-01", scheduled_suspension_date="2026-04-03"
		)
		by_cs = {r["contract_service"]: r for r in elig_list}
		self.assertTrue(by_cs[cs_w.name]["eligible"])
		self.assertFalse(by_cs[cs_t.name]["eligible"])

		# Notice days & weekday check: 2026-04-01 (Wed) -> 2026-04-02 (Thu) fails notice & weekday
		bad_notice = evaluate_service_suspension_eligibility(
			cs_w.name, "Arrears", eval_date="2026-04-01", scheduled_date="2026-04-02"
		)
		self.assertFalse(bad_notice["eligible"])

		# Ordinary Fine does NOT count into monthly arrears count
		fine_type = self._make_charge_type("NonArrearsFine", "Fine")
		self._make_charge_rate(fine_type.name, 300, scope="General", effective_from="2026-01-01")
		sc_fine = frappe.get_doc(
			{
				"doctype": "Service Charge",
				"service_contract": c.name,
				"contract_service": cs_w.name,
				"charge_type": fine_type.name,
				"posting_date": "2026-03-10",
				"description": "Independent fine",
			}
		).insert()
		sc_fine.submit()

		created = create_cycles_by_contract(
			c.name,
			[cs_w.name],
			"Arrears",
			scheduled_suspension_date="2026-04-03",  # Friday
			suspension_order_date="2026-04-01",
			submit=1,
		)
		self.assertEqual(len(created), 1)
		cycle = frappe.get_doc("Service Status Cycle", created[0])
		captured_types = {ob.entry_type for ob in cycle.captured_obligations}
		self.assertEqual(captured_types, {"Monthly Fee"})
		self.assertEqual(len(cycle.captured_obligations), 2)

	def test_04_automatic_cancellation_never_reactivates_and_double_protection(self):
		st = self._make_service_type(
			"CancelProt",
			min_overdue_monthly_count=2,
			allowed_suspension_weekdays=[{"weekday": day} for day in WEEKDAY_NAMES[:5]],
		)
		cat = self._make_category("CancelCat", st.name)
		self._make_recurring_rate(st.name, cat.name, 100)
		c = self._make_contract(cat.name)
		cs = self._get_service(c.name, st.name)

		mb_jan = self._make_cycle_and_bill(c.name, 2026, "January", "2026-01-01", "2026-01-31")
		mb_feb = self._make_cycle_and_bill(c.name, 2026, "February", "2026-02-01", "2026-02-28")
		frappe.db.set_value("Debt Ledger Entry", {"reference_name": mb_jan.name}, "due_date", "2026-02-15")
		frappe.db.set_value("Debt Ledger Entry", {"reference_name": mb_feb.name}, "due_date", "2026-03-15")

		events = []
		handler = lambda name, payload: events.append((name, payload))
		register_domain_event_subscriber(handler)
		self.addCleanup(unregister_domain_event_subscriber, handler)

		cycle = frappe.get_doc(
			{
				"doctype": "Service Status Cycle",
				"service_contract": c.name,
				"contract_service": cs.name,
				"suspension_reason": "Arrears",
				"suspension_order_date": "2026-04-06",  # Monday
				"scheduled_suspension_date": "2026-04-06",
			}
		).insert()
		cycle.submit()
		dle_jan = frappe.db.get_value(
			"Debt Ledger Entry", {"reference_name": mb_jan.name}, "name"
		)

		# Pay mb_jan -> automatic cancellation of Suspension Scheduled cycle
		pr = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": c.name,
				"payment_date": "2026-04-06 11:00:00",
				"mode_of_payment": "Cash",
				"payment_items": [
					{
						"payment_concept": "Monthly Fee",
						"billing_period": "01-2026",
						"amount": 100,
						"debt_ledger_entry": dle_jan,
					}
				],
			}
		).insert()
		pr.submit()
		cycle.reload()
		self.assertEqual(cycle.status, "Cancelled")
		self.assertEqual(cycle.cancellation_trigger_doctype, "Payment Receipt")
		self.assertEqual(cycle.cancellation_trigger_name, pr.name)
		self.assertEqual(cycle.cancellation_trigger_dle, dle_jan)

		# Cancelling the receipt must NEVER reactivate the Cancelled cycle
		cancel_payment_receipt_with_reason(
			pr.name, "Service operations cancellation check", request_id=frappe.generate_hash(length=24)
		)
		cycle.reload()
		self.assertEqual(cycle.status, "Cancelled")

		# Double protection: schedule a new cycle, change policy to disallow before execution -> rejected
		mb_mar = self._make_cycle_and_bill(c.name, 2026, "March", "2026-03-01", "2026-03-31")
		frappe.db.set_value("Debt Ledger Entry", {"reference_name": mb_mar.name}, "due_date", "2026-04-05")
		cycle2 = frappe.get_doc(
			{
				"doctype": "Service Status Cycle",
				"service_contract": c.name,
				"contract_service": cs.name,
				"suspension_reason": "Arrears",
				"suspension_order_date": "2026-04-10",  # Friday
				"scheduled_suspension_date": "2026-04-10",
			}
		).insert()
		cycle2.submit()

		record_policy_revision(
			st.name,
			"2026-04-11",
			st.allow_discounts,
			st.incomplete_period_policy,
			st.incomplete_period_threshold_days,
			"Raise arrears limit to 5 months",
			min_overdue_monthly_count=5,
		)
		with self.assertRaises(frappe.ValidationError):
			execute_suspension(cycle2.name, "2026-04-13", evidence="Should reject policy mismatch")

		cancel_scheduled_suspension(cycle2.name, "Policy raised above threshold")
		cycle2.reload()
		self.assertEqual(cycle2.status, "Cancelled")

	def test_administrative_fine_is_evidence_not_a_new_charge(self):
		st = self._make_service_type("Safety", allow_suspension_for_arrears=0,
			allow_suspension_for_refinancing_arrears=0, requires_technical_cut=0)
		category = self._make_category("Safety", st.name)
		self._make_recurring_rate(st.name, category.name)
		contract = self._make_contract(category.name)
		service = self._get_service(contract.name, st.name)
		missing = evaluate_service_suspension_eligibility(
			service.name, "Administrative", administrative_reason=self.fine_reason,
			eval_date="2026-07-02", scheduled_date="2026-07-03",
		)
		self.assertFalse(missing["eligible"])
		self.assertIn(self.fine_reason, missing["reason"])
		self.assertNotIn("Infraction", missing["reason"])
		charge_type = self._make_charge_type("Safety", "Fine", allows_infraction=1)
		self._make_charge_rate(charge_type.name, 75)
		fine = frappe.get_doc({
			"doctype": "Service Charge", "service_contract": contract.name,
			"contract_service": service.name, "charge_type": charge_type.name,
			"posting_date": "2026-07-01", "description": "Safety inspection",
		}).insert()
		fine.submit()
		filters = {"service_contract": contract.name}
		debt = frappe.db.get_value("Debt Ledger Entry", filters, "name")
		cycle = frappe.get_doc({
			"doctype": "Service Status Cycle", "service_contract": contract.name,
			"contract_service": service.name, "suspension_reason": "Administrative",
			"administrative_reason": self.fine_reason, "source_service_charge": fine.name,
			"suspension_order_date": "2026-07-02", "scheduled_suspension_date": "2026-07-03",
			"suspension_notes": "Safety inspection",
		}).insert()
		cycle.submit()
		self.assertEqual([row.debt_ledger_entry for row in cycle.captured_obligations], [debt])
		execute_suspension(cycle.name, "2026-07-03")
		self.assertEqual(frappe.get_all("Service Charge", filters=filters, pluck="name"), [fine.name])
		self.assertEqual(frappe.get_all("Debt Ledger Entry", filters=filters, pluck="name"), [debt])
		self.assertEqual(frappe.db.get_value("Debt Ledger Entry", debt, "outstanding_amount"), 75)

	def test_execution_readings_distinguish_zero_from_defaults(self):
		cycle = frappe.new_doc("Service Status Cycle")
		cycle.billing_basis = "Metered"
		cycle.reconnection_start_reading = 0
		self.assertIsNone(cycle.get_execution_readings()["start"])
		cycle.executed_reconnection_date = "2026-07-03"
		for reading in (None, 0, 14, 14.125):
			cycle.reconnection_start_reading = reading
			self.assertEqual(cycle.get_execution_readings()["start"], reading)
		cycle.billing_basis = "Flat Rate"
		self.assertIsNone(cycle.get_execution_readings()["start"])

	def test_standard_service_outputs_reload_after_legacy_module_move(self):
		from qota.setup import sync_legacy_service_outputs

		frappe.db.set_value("Report", "Service Suspensions", {
			"module": "Governance", "ref_doctype": "Service Suspension",
		})
		formats = ("Service Contract", "Delinquency Notice", "Service Suspension Notice", "Service Reconnection Order")
		for name in formats:
			frappe.db.set_value("Print Format", name, "module", "Governance")
		sync_legacy_service_outputs()
		self.assertEqual(
			frappe.db.get_value("Report", "Service Suspensions", ["module", "ref_doctype"]),
			("Service Management", "Service Status Cycle"),
		)
		for name in formats:
			self.assertEqual(frappe.db.get_value("Print Format", name, "module"), "Service Management")

		order = "Service Reconnection Order"
		frappe.db.set_value("Print Format", order, "pdf_generator", "chrome")
		sync_legacy_service_outputs()
		self.assertEqual(frappe.db.get_value("Print Format", order, "pdf_generator"), "wkhtmltopdf")

	def test_05_reconnection_gate_billing_exclusion_chronology_exception_and_termination(self):
		frappe.db.set_single_value("Collections Settings", {
			"available_credit_application": "Automatic",
			"enable_change_calculation": 0,
			"require_down_payment": 0,
		})
		reconn_type = get_native_charge_type("Reconnection")
		st_w = self._make_service_type(
			"WaterGate",
			policy_effective_from="2026-01-01",
			min_overdue_monthly_count=2,
			allowed_suspension_weekdays=[{"weekday": day} for day in WEEKDAY_NAMES[:5]],
			allowed_reconnection_weekdays=[{"weekday": day} for day in WEEKDAY_NAMES[:5]],
		)
		st_t = self._make_service_type("TrashGate", policy_effective_from="2026-01-01", is_suspendable=0)
		category = self._make_category("WaterGateCat", st_w.name, st_t.name, metered=(st_w.name,))
		self._make_recurring_rate(st_t.name, category.name, 50)
		self._make_charge_rate(
			reconn_type,
			350,
			scope="Service Type",
			service_type=st_w.name,
			suspension_reason="Arrears",
			effective_from="2026-01-01",
		)

		mr_rate = frappe.get_doc(
			{
				"doctype": "Service Rate",
				"rate_name": f"Metered-{category.name}-{self.tag}",
				"rate_scope": "Standard",
				"service_type": st_w.name,
				"service_category": category.name,
				"billing_basis": "Metered",
				"effective_from": "2026-01-01",
				"fixed_charge": 200,
				"metered_calculation_method": "Progressive Tiered",
				"ranges": [{"from_unit": 0, "to_unit": 0, "price_per_unit": 5}],
				"is_active": 1,
			}
		).insert(ignore_permissions=True)
		mr_rate.submit()

		c = self._make_contract(category.name)
		cs_w = self._get_service(c.name, st_w.name)
		activate_service(cs_w.name, "2026-01-01", meter_id=f"M-{self.tag}", initial_reading=0, meter_max_reading=1000)
		cs_w.reload()
		cs_t = self._get_service(c.name, st_t.name)

		def _bill_month_with_reading(m_name, s_dt, e_dt, r_val):
			if not frappe.db.exists("Billing Year", "2026"):
				frappe.get_doc(
					{
						"doctype": "Billing Year",
						"year_name": "2026",
						"start_date": "2026-01-01",
						"end_date": "2026-12-31",
					}
				).insert(ignore_permissions=True)
			existing_cyc = frappe.db.get_value(
				"Billing Cycle",
				{"fiscal_year": "2026", "fiscal_month": m_name, "docstatus": ["!=", 2]},
				"name",
			)
			if existing_cyc:
				cyc = frappe.get_doc("Billing Cycle", existing_cyc)
			else:
				cyc = frappe.get_doc(
					{
						"doctype": "Billing Cycle",
						"fiscal_year": "2026",
						"fiscal_month": m_name,
						"start_date": s_dt,
						"end_date": e_dt,
						"billing_basis": "All",
						"reading_window_days_applied": 5,
						"reading_window_start": e_dt,
						"reading_window_end": e_dt,
						"earliest_billing_date": e_dt,
						"posting_date": e_dt,
					}
				).insert(ignore_permissions=True)
				cyc.flags.ignore_validate = True
				cyc.docstatus = 1
				cyc.db_update()
			mr = frappe.get_doc(
				{
					"doctype": "Meter Reading",
					"service_contract": c.name,
					"contract_service": cs_w.name,
					"billing_cycle": cyc.name,
					"reading_type": "Periodic",
					"reading_date": cyc.reading_window_start or add_days(cyc.end_date, 1),
					"current_reading": r_val,
					"exception_reason": "Late reading fixture",
				}
			).insert(ignore_permissions=True)
			mr.submit()
			bill_today = str(
				max(
					add_days(getdate(cyc.end_date), 10),
					getdate(cyc.earliest_billing_date or cyc.end_date),
				)
			)
			with (
				patch("qota.billing.doctype.monthly_bill.monthly_bill.today", return_value=bill_today),
				patch("qota.billing.engine.frappe.utils.today", return_value=bill_today),
			):
				mb = frappe.get_doc(
					{
						"doctype": "Monthly Bill",
						"service_contract": c.name,
						"billing_cycle": cyc.name,
						"fiscal_year": cyc.fiscal_year,
						"fiscal_month": cyc.fiscal_month,
						"start_date": cyc.start_date,
						"end_date": cyc.end_date,
						"posting_date": bill_today,
					}
				).insert(ignore_permissions=True)
				mb.submit()
			return mb

		_bill_month_with_reading("January", "2026-01-01", "2026-01-31", 10)
		_bill_month_with_reading("February", "2026-02-01", "2026-02-28", 20)

		dle_jan, dle_feb = frappe.get_all(
			"Debt Ledger Entry",
			filters={"service_contract": c.name, "entry_type": "Monthly Fee"},
			order_by="due_date asc",
			pluck="name",
		)
		frappe.db.set_value("Debt Ledger Entry", dle_jan, "due_date", "2026-02-01")
		frappe.db.set_value("Debt Ledger Entry", dle_feb, "due_date", "2026-02-28")

		# Schedule & execute suspension on 2026-03-02 (Monday) -> creates Suspension Cut reading
		cycle = frappe.get_doc(
			{
				"doctype": "Service Status Cycle",
				"service_contract": c.name,
				"contract_service": cs_w.name,
				"suspension_reason": "Arrears",
				"suspension_order_date": "2026-03-02",
				"scheduled_suspension_date": "2026-03-02",
			}
		).insert()
		cycle.submit()
		execute_suspension(cycle.name, "2026-03-02", evidence="Valve shut at curb", closing_reading=25)
		cycle.reload()
		self.assertEqual(cycle.status, "Suspension Executed")
		self.assertIsNotNone(cycle.suspension_meter_reading)
		self.assertEqual(frappe.db.get_value("Service Contract", c.name, "status"), "Active")
		self.assertEqual(frappe.db.get_value("Contract Service", cs_w.name, "status"), "Suspended")

		# March bill (active only Mar 1) and April bill (suspended whole month -> ONLY Trash billed 50.00!)
		mb_mar = _bill_month_with_reading("March", "2026-03-01", "2026-03-31", 25)
		dle_mar = frappe.db.get_value("Debt Ledger Entry", {"reference_name": mb_mar.name}, "name")
		mb_apr = self._make_cycle_and_bill(c.name, 2026, "April", "2026-04-01", "2026-04-30")
		self.assertEqual(mb_apr.grand_total, 50.0)
		dle_apr = frappe.db.get_value("Debt Ledger Entry", {"reference_name": mb_apr.name}, "name")

		# Chronological exception for active services: pay Mar & Apr bills (active services) even with Jan/Feb captured in executed suspension!
		pr_post = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": c.name,
				"payment_date": "2026-05-04 10:00:00",
				"mode_of_payment": "Cash",
				"payment_items": [
					{
						"payment_concept": "Monthly Fee",
						"billing_period": "03-2026",
						"amount": flt(mb_mar.grand_total),
						"debt_ledger_entry": dle_mar,
					},
					{
						"payment_concept": "Monthly Fee",
						"billing_period": "04-2026",
						"amount": 50,
						"debt_ledger_entry": dle_apr,
					},
				],
			}
		).insert()
		pr_post.submit()

		# Cannot issue reconnection while captured Jan/Feb debts remain unpaid
		with self.assertRaises(frappe.ValidationError):
			issue_reconnection_order(cycle.name, order_date="2026-05-04")

		# Settle captured Jan & Feb debts via Debt Refinancing! (Reconnection Fee hasn't been created yet anyway)
		ref = frappe.get_doc(
			{
				"doctype": "Debt Refinancing",
				"service_contract": c.name,
				"posting_date": "2026-05-04",
				"down_payment": 0,
				"installments": 2,
				"start_payment_date": "2026-06-01",
				"settled_debts": [
					{"debt_ledger_entry": dle_jan},
					{"debt_ledger_entry": dle_feb},
				],
			}
		).insert()
		ref.submit()

		# Now issue reconnection order -> generates Reconnection Fee 350!
		issue_reconnection_order(cycle.name, order_date="2026-05-04")
		cycle.reload()
		self.assertEqual(cycle.status, "Pending Reconnection Payment")
		self.assertEqual(cycle.reconnection_final_amount, 350.0)
		self.assertEqual(cycle.reconnection_payment_status, "Unpaid")
		self.assertIsNotNone(cycle.reconnection_dle)

		from frappe.desk.query_report import run

		report = run("Service Suspensions", filters={"status": cycle.status, "premises": c.premises})
		row = next(row for row in report["result"] if row["cycle"] == cycle.name)
		self.assertEqual(row["contract_service"], cs_w.name)
		self.assertEqual(row["outstanding"], 350.0)
		self.assertEqual(frappe.db.get_value("Report", "Service Suspensions", "ref_doctype"), "Service Status Cycle")

		# Debt Refinancing CANNOT absorb Reconnection Fee (emitted refinancable balance is 0, unissued pool holds financed debt)
		from qota.collections.doctype.debt_refinancing.debt_refinancing import get_contract_balance
		ref.reload()
		self.assertEqual(flt(get_contract_balance(c.name)), 0.0)
		self.assertEqual(flt(ref.unissued_principal), flt(ref.new_financed_debt))

		frappe.get_doc({
			"doctype": "Payment Receipt Adjustment", "payment_receipt": pr_post.name,
			"posting_date": "2026-05-04", "actual_delivered_amount": pr_post.net_cash_retained + 350,
			"evidence_reference": "Verified subscriber payment", "reason": "Verified overpayment",
		}).insert().submit()
		self.assertEqual(cycle.reload().status, "Pending Reconnection Payment")

		# Settle the reconnection charge with available credit before completing reconnection.
		pr_reconn = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": c.name,
				"payment_date": "2026-05-04 11:00:00",
				"mode_of_payment": "Cash",
				"payment_items": [
					{
						"payment_concept": "Reconnection Fee",
						"amount": 350,
						"debt_ledger_entry": cycle.reconnection_dle,
					}
				],
			}
		).insert()
		pr_reconn.submit()
		self.assertEqual((pr_reconn.available_credit_applied, pr_reconn.net_cash_retained), (350, 0))
		self.assertEqual(cycle.reload().status, "Pending Reconnection Payment")

		schedule_reconnection(cycle.name, scheduled_date="2026-05-04")
		execute_reconnection(cycle.name, executed_date="2026-05-04", evidence="Reconnected at curb", initial_reading=25)
		cycle.reload()
		cs_w.reload()
		self.assertEqual(cycle.status, "Completed")
		self.assertEqual(cs_w.status, "Active")
		self.assertIsNotNone(cycle.reconnection_meter_reading)

		# Start second independent cycle (Subscriber Request -> 0 fee) and test Closed by Termination
		cycle_req = frappe.get_doc(
			{
				"doctype": "Service Status Cycle",
				"service_contract": c.name,
				"contract_service": cs_w.name,
				"suspension_reason": "Administrative",
				"administrative_reason": self.reason,
				"suspension_notes": "Requested",
				"suspension_order_date": "2026-05-05",
				"scheduled_suspension_date": "2026-05-05",
			}
		).insert()
		cycle_req.submit()
		execute_suspension(cycle_req.name, "2026-05-05", evidence="Requested closure", closing_reading=25)

		# Settle remaining refinancing (Early Full Settlement for unissued principal) and terminate suspended cs_w -> Closed by Termination
		pr_settle_ref = frappe.get_doc(
			{
				"doctype": "Payment Receipt",
				"service_contract": c.name,
				"payment_date": "2026-05-05 12:00:00",
				"mode_of_payment": "Cash",
				"refinancing_operation_type": "Early Full Settlement",
				"debt_refinancing": ref.name,
			}
		).insert()
		pr_settle_ref.submit()

		terminate_service(cs_w.name, "2026-05-08", "Subscriber requested permanent close")
		cycle_req.reload()
		self.assertEqual(cycle_req.status, "Closed by Termination")
		self.assertEqual(cycle_req.closure_reference_name, cs_w.name)

	def test_shared_bill_and_refinanced_service_attribution(self):
		from qota.service_management.report.delinquent_subscribers.delinquent_subscribers import get_data

		types = [
			self._make_service_type(label, min_overdue_monthly_count=1,
				min_overdue_monthly_amount=130, grace_period_days=2).name
			for label in ("First", "Second", "Later")
		]
		category = self._make_category("Shared", *types[:2])
		for service_type in types[:2]:
			self._make_recurring_rate(service_type, category.name, 75)
		c = self._make_contract(category.name)
		category.append("members", {"service_type": types[2], "billing_basis": "Flat Rate"})
		category.save()
		self._make_recurring_rate(types[2], category.name, 75)
		add_contract_service(c.name, types[2], "2026-02-01")
		services = [self._get_service(c.name, service_type).name for service_type in types]

		def receipt(amount):
			return frappe.get_doc({"doctype": "Payment Receipt", "service_contract": c.name,
				"payment_date": "2026-03-02", "mode_of_payment": "Cash",
				"payment_items": [{"payment_concept": "Monthly Fee", "billing_period": "01-2026",
					"amount": amount}]}).insert().submit()

		historical = frappe.get_doc({
			"doctype": "Payment Receipt", "name": f"LEGACY-DEPOSIT-{self.tag}",
			"service_contract": c.name, "payment_date": "2026-01-01", "mode_of_payment": "Cash",
			"docstatus": 1, "status": "Paid", "total_to_pay": 10, "net_cash_retained": 10,
		})
		Document.db_insert(historical)
		record_advance_credit(c.name, 10, "Receipt Deposit", "Payment Receipt", historical.name)
		bill = self._make_cycle_and_bill(c.name, 2026, "January", "2026-01-01", "2026-01-31")
		dle = frappe.get_doc("Debt Ledger Entry", {"reference_name": bill.name})
		self.assertEqual((dle.amount, dle.advance_applied_amount, dle.outstanding_amount), (150, 10, 140))
		# Reproduce the historical coexistence of unused matching credit and a live debt.
		other = frappe.get_doc({"doctype": "Payment Receipt", "service_contract": c.name,
			"payment_date": "2026-03-02", "mode_of_payment": "Cash", "payment_items": [
				{"payment_concept":"Monthly Fee", "billing_period":"01-2026", "amount":140}]}).insert()
		frappe.db.set_value("Payment Receipt", other.name, "docstatus", 1)
		frappe.db.set_value("Payment Receipt Item", other.payment_items[0].name,
			{"balance":140, "debt_ledger_entry":None, "docstatus":1})
		def eligible(service, day):
			return evaluate_service_suspension_eligibility(service, "Arrears", eval_date=day,
				check_schedule_rules=False, economic_only=True)
		self.assertFalse(eligible(services[0], add_days(dle.due_date, 2))["eligible"])
		self.assertEqual(eligible(services[0], add_days(dle.due_date, 3))["metrics"]["monthly_amount"], 140)
		self.assertFalse(eligible(services[2], "2026-03-02")["eligible"])
		with patch("qota.service_management.report.delinquent_subscribers.delinquent_subscribers.today", return_value="2026-03-02"):
			row, = get_data({"premises": c.premises})
		self.assertEqual((row["total_outstanding"], row["advance_balance"]), (140, 140))
		self.assertNotIn("net_outstanding", row)
		cycles = create_cycles_by_contract(c.name, services[:2], "Arrears", "2026-03-02", "2026-03-02")
		def snapshot():
			return frappe.get_all("Service Status Cycle Obligation", filters={"parent":["in",cycles]},
				fields=["name","parent","debt_ledger_entry","captured_amount","captured_outstanding_amount"], order_by="name")
		capture = snapshot()
		self.assertEqual([(r.debt_ledger_entry,r.captured_amount,r.captured_outstanding_amount) for r in capture],
			[(dle.name,150,140)] * 2)
		self.assertEqual(frappe.db.get_value("Service Status Cycle", cycles[0],
			["captured_currency","captured_currency_precision"]), ("HNL",2))
		def states():
			return [frappe.db.get_value("Service Status Cycle", name,"status") for name in cycles]
		frappe.db.savepoint("before_payment")
		cs_cfg = frappe.get_single("Collections Settings")
		cs_cfg.allow_partial_payments = 1
		cs_cfg.save(ignore_permissions=True)
		pr = receipt(1)
		self.assertEqual(states(), ["Cancelled"] * 2)
		cancel_payment_receipt_with_reason(
			pr.name, "Shared bill cancellation check", request_id=frappe.generate_hash(length=24)
		)
		self.assertEqual(states(), ["Cancelled"] * 2)
		frappe.db.rollback(save_point="before_payment")
		self.assertEqual(states(), ["Suspension Scheduled"] * 2)
		frappe.db.savepoint("before_refinancing")
		cs_cfg = frappe.get_single("Collections Settings")
		cs_cfg.installment_due_days = 0
		cs_cfg.save(ignore_permissions=True)
		ref = frappe.get_doc({"doctype":"Debt Refinancing","service_contract":c.name,
			"posting_date":"2026-03-02","down_payment":0,"installments":2,
			"start_payment_date":"2026-03-02",
			"settled_debts":[{"debt_ledger_entry":dle.name}]}).insert().submit()
		from qota.collections.doctype.debt_refinancing.debt_refinancing import generate_due_installments
		generate_due_installments(as_of_date="2026-03-02", refinancing_name=ref.name)
		self.assertEqual(states(), ["Cancelled"] * 2)
		self.assertEqual(snapshot(), capture)
		for service in services[:2]:
			ev = eligible(service, "2026-03-05")
			self.assertTrue(ev["eligible"])
			self.assertEqual([ob["entry_type"] for ob in ev["captured_obligations"]], ["Refinancing Installment"])
		# The later service did not contribute principal, but its own policy covers overdue installments.
		self.assertTrue(eligible(services[2], "2026-03-05")["eligible"])
		frappe.db.rollback(save_point="before_refinancing")
		self.assertEqual((states(),snapshot()), (["Suspension Scheduled"] * 2,capture))

	def test_06_rbac_endpoints(self):
		# RBAC checks
		auditor = self._make_user(["Auditor"])
		st = self._make_service_type("RbacST")
		cat = self._make_category("RbacCat", st.name)
		self._make_recurring_rate(st.name, cat.name)
		c = self._make_contract(service_category=cat.name)
		service = frappe.db.get_value("Contract Service", {"service_contract": c.name, "service_type": st.name})
		self.assertTrue(service)
		conn_type = get_native_charge_type("Connection")
		self._make_charge_rate(conn_type, 500, scope="General", effective_from="2026-01-01")

		frappe.set_user(auditor)
		with self.assertRaises(frappe.PermissionError):
			create_cycles_by_contract(c.name, [service], "Administrative", "2026-04-06", administrative_reason=self.reason, suspension_notes="Requested")
		with self.assertRaises(frappe.PermissionError):
			get_connection_charge_preview(service)
		with self.assertRaises(frappe.PermissionError):
			get_service_charge_preview(service, conn_type)


def run_local_tests():
	connect_local()
	try:
		suite = unittest.defaultTestLoader.loadTestsFromTestCase(ServiceOperationsDatabaseTests)
		return unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()
	finally:
		frappe.db.rollback()
		frappe.destroy()


if __name__ == "__main__":
	raise SystemExit(0 if run_local_tests() else 1)


class TestSuspensionHistory(unittest.TestCase):
	"""Exercise report projections without saving any operational documents."""

	def test_history_filters_cancellations_and_visible_balances(self):
		from qota.service_management.doctype.service_status_cycle import service_status_cycle as owner
		from qota.service_management.report.service_suspensions import service_suspensions as report

		def visible_cycles(doctype, fields, conditions, **kwargs):
			self.assertEqual(doctype, "Service Status Cycle")
			self.assertEqual(conditions["service_type"], "Type")
			self.assertEqual(conditions["premises"], "Site")
			rows = [
				("draft", 0, "Draft"),
				("scheduled", 1, "Suspension Scheduled"),
				("executed", 1, "Suspension Executed"),
				("withdrawn", 1, "Cancelled"),
				("void", 2, "Suspension Executed"),
			]
			docstatus = conditions["docstatus"]
			allowed = docstatus[1] if isinstance(docstatus, list) else [docstatus]
			return [
				frappe._dict(name=name, status=status, docstatus=state, premises="Site",
					reconnection_final_amount=12, reconnection_dle=name)
				for name, state, status in rows
				if state in allowed and status == conditions.get("status", status)
			]

		def balances(groups):
			self.assertFalse({"withdrawn", "void", "draft"}.intersection(groups))
			return {name: {"shared": 30} for name in groups}

		with (
			patch.object(owner, "read_rows", side_effect=visible_cycles),
			patch.object(owner, "can_read_fields", return_value=True),
			patch.object(owner, "get_cycle_captured_obligation_names_batch", return_value={}),
			patch.object(owner, "get_visible_obligation_balances", side_effect=balances),
			patch.object(report, "read_rows", return_value=[]),
		):
			for status, expected, totals in (
				("All", {"scheduled", "executed", "withdrawn", "void"}, [1, 1, 0, 0, 2, 30]),
				("Cancelled", {"withdrawn", "void"}, [0, 0, 0, 0, 2, 0]),
				("Suspension Executed", {"executed"}, [0, 1, 0, 0, 0, 30]),
				("Draft", set(), []),
			):
				with self.subTest(status=status):
					_, data, _, _, summary = report.execute(
						{"status": status, "service_type": "Type", "premises": "Site"}
					)
					self.assertEqual({row["cycle"] for row in data}, expected)
					self.assertEqual([item["value"] for item in summary], totals)
					for row in data:
						self.assertEqual(row["sector"], "-")
						if row["cycle"] in {"withdrawn", "void"}:
							self.assertTrue(row["cancelled"])
							self.assertEqual(row["status_key"], "Cancelled")
							self.assertEqual(row["outstanding"], 0)
							self.assertEqual(row["reconnection_final_amount"], 0)

	def test_only_visible_adjustments_contribute_to_captured_debt(self):
		from decimal import Decimal

		from qota.collections.doctype.debt_ledger_entry import debt_ledger_entry as ledger

		fee = frappe._dict(name="fee", entry_type="Monthly Fee", reference_doctype="Monthly Bill",
			reference_name="bill", outstanding_amount=10)
		adjustment = frappe._dict(name="adjustment", outstanding_amount=4)
		hidden = frappe._dict(name="restricted", outstanding_amount=7)
		with (
			patch.object(ledger, "can_read_fields", return_value=True),
			patch.object(ledger, "get_currency_quantum", return_value=(Decimal("0.01"), 2)),
			patch.object(frappe, "get_list", side_effect=[[fee], [adjustment]]) as visible,
			patch.object(ledger, "get_monthly_bill_obligations_batch",
				return_value={"bill": [fee, adjustment, hidden]}),
		):
			result = ledger.get_visible_obligation_balances({"a": ["fee"], "b": ["fee", "private"]})
			self.assertEqual(visible.call_count, 2)
			self.assertEqual(result["a"], {"fee": 10, "adjustment": 4})
			self.assertEqual(result["a"], result["b"])

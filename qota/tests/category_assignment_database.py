"""MariaDB checks for contractual composition, activation and historical pricing."""

from datetime import date, timedelta
from decimal import Decimal
import unittest
from uuid import uuid4

import frappe
from frappe.utils import getdate, today

from qota.billing.engine import build_contract_bill_payload
from qota.service_management.doctype.contract_service.contract_service import activate_service
from qota.service_management.doctype.service_category.service_category import category_service_type_query
from qota.service_management.doctype.service_charge_type.service_charge_type import get_native_charge_type
from qota.service_management.doctype.contract_service.contract_service import (
	add_contract_service,
	bulk_category_service,
	change_contract_category,
	terminate_service,
)


class CategoryAssignmentTests(unittest.TestCase):
	def setUp(self):
		self.tag = uuid4().hex[:10]
		self.now = getdate(today())
		self.start = self.now - timedelta(days=60)
		self.change = self.now - timedelta(days=30)
		frappe.set_user("Administrator")

	def tearDown(self):
		frappe.db.rollback()
		frappe.set_user("Administrator")

	def service_type(self, label, **values):
		return frappe.get_doc({
			"doctype": "Service Type", "service_name": f"{label} {self.tag}",
			"policy_effective_from": self.start, "incomplete_period_policy": "Proportional", "allow_discounts": 1, **values,
		}).insert().name

	def category(self, label, *types):
		return frappe.get_doc({
			"doctype": "Service Category", "service_name": f"{label} {self.tag}",
			"members": [
				{"service_type": item[0], "billing_basis": item[1]} if isinstance(item, tuple)
				else {"service_type": item, "billing_basis": "Flat Rate"}
				for item in types
			],
		}).insert()

	def rate(self, service_type, category=None, *, amount=100, contract=None, effective=None, basis="Flat Rate"):
		rate = frappe.get_doc({
			"doctype": "Service Rate", "rate_scope": "Individual" if contract else "Standard",
			"rate_name": f"Rate {uuid4().hex[:12]}", "service_type": service_type,
			"service_category": category, "service_contract": contract, "billing_basis": basis,
			"effective_from": effective or self.start, "flat_rate_price": amount,
		}).insert()
		rate.submit()
		return rate

	def contract(self, category, *, submit=True):
		num = int(uuid4().hex[:5], 16)
		subscriber = frappe.get_doc({
			"doctype": "Subscriber", "full_name": f"Subscriber {self.tag} {num}", "id_type": "Passport",
			"id_number": f"P{self.tag}{num}", "subscriber_type": "Natural Person", "birth_date": date(1980, 1, 1),
			"gender": "Male", "primary_phone_region": "HN", "primary_phone": "99998888",
		}).insert()
		premises = frappe.get_doc({
			"doctype": "Premises", "sector": str(num), "block": "1", "house_number": "1",
			"address_reference": "Category assignment fixture",
		}).insert()
		contract = frappe.get_doc({
			"doctype": "Service Contract", "subscriber": subscriber.name, "premises": premises.name,
			"service_category": category, "start_date": self.start,
		}).insert()
		if submit:
			contract.submit()
		return contract

	def services(self, contract):
		return {
			row.service_type: row
			for row in frappe.get_all(
				"Contract Service", filters={"service_contract": contract, "status": ["!=", "Terminated"]},
				fields=["name", "service_type", "status", "service_category", "requires_individual_rate"],
			)
		}

	def test_submitted_contract_requires_lifecycle_operations_for_status_and_end_date(self):
		service_type = self.service_type("Lifecycle")
		category = self.category("Lifecycle", service_type)
		self.rate(service_type, category.name)
		contract = self.contract(category.name)
		original_services = self.services(contract.name)
		for field, value, message in (
			("status", "Closed", "status cannot be modified directly"),
			("end_date", self.now, "only be set through authorized contract closure"),
		):
			with self.subTest(field=field):
				contract.set(field, value)
				with self.assertRaisesRegex(frappe.ValidationError, message):
					contract.save()
				contract.reload()
				self.assertEqual((contract.status, contract.end_date), ("Active", None))
				self.assertEqual(self.services(contract.name), original_services)

	def test_submission_activates_independently_and_rolls_back_missing_rate(self):
		ready = self.service_type("Ready")
		connection = self.service_type("Connection", requires_connection_charge=1)
		meter = self.service_type("Meter", allowed_billing_modalities="Both")
		missing = self.service_type("Missing")
		with self.assertRaises(frappe.ValidationError):
			self.category("Duplicate", ready, ready)
		category = self.category("Composition", ready, connection, (meter, "Metered"), missing)
		self.rate(ready, category.name)
		contract = self.contract(category.name, submit=False)
		frappe.db.savepoint("failed_contract")
		with self.assertRaisesRegex(frappe.ValidationError, "Missing"):
			contract.submit()
		frappe.db.rollback(save_point="failed_contract")
		contract = frappe.get_doc("Service Contract", contract.name)
		self.assertEqual(contract.docstatus, 0)
		self.assertEqual(self.services(contract.name), {})
		self.rate(missing, category.name)
		contract.submit()
		services = self.services(contract.name)
		self.assertEqual({key: row.status for key, row in services.items()}, {
			ready: "Active", connection: "Pending Activation", meter: "Pending Activation", missing: "Active",
		})
		with self.assertRaisesRegex(frappe.ValidationError, "Connection Bill"):
			activate_service(services[connection].name, str(self.start))
		with self.assertRaisesRegex(frappe.ValidationError, "rate"):
			activate_service(services[meter].name, str(self.start), meter_id="TEST-METER-" + self.tag)
		with self.assertRaises(frappe.ValidationError):
			add_contract_service(contract.name, ready, str(self.now))
		self.assertEqual(self.services(contract.name), services)

		self.rate(connection, category.name)
		frappe.get_doc({
			"doctype": "Service Charge Rate", "charge_type": get_native_charge_type("Connection"),
			"scope": "Service Category", "service_category": category.name, "service_type": connection,
			"effective_from": self.start, "amount": 0,
		}).insert().submit()
		bill = frappe.get_doc({
			"doctype": "Connection Bill", "service_contract": contract.name,
			"contract_service": services[connection].name, "posting_date": self.start,
		}).insert()
		bill.submit()
		self.assertEqual(bill.status, "Paid")
		activate_service(services[connection].name, str(self.start))
		self.rate(meter, category.name, basis="Metered")
		frappe.db.set_single_value("Billing Settings", "reading_window_days", 5)
		activate_service(services[meter].name, str(self.start), meter_id="TEST-METER-" + self.tag)
		self.assertEqual({row.status for row in self.services(contract.name).values()}, {"Active"})

	def test_category_changes_keep_identity_and_historical_rates(self):
		common, retired, dropped, new, extra = (
			self.service_type(label) for label in ("Common", "Retired", "Dropped", "New", "Extra")
		)
		old = self.category("Old category", common, retired, dropped)
		target = self.category("New category", common, new)
		old_rate = self.rate(common, old.name)
		self.rate(retired, old.name)
		self.rate(dropped, old.name)
		self.rate(common, target.name, amount=120)
		self.rate(new, target.name, amount=30)
		contract = self.contract(old.name)
		rule = frappe.get_doc({
			"doctype": "Discount Rule", "discount_name": f"Benefit {self.tag}", "condition_type": "Manual Tag",
			"application_scope": "Service", "service_category": old.name, "service_type": common,
			"discount_type": "Fixed Amount", "fixed_amount": 10,
		}).insert()
		frappe.get_doc({
			"doctype": "Benefit Discount", "discount_rule": rule.name, "service_contract": contract.name,
			"effective_date": self.start,
		}).insert().submit()
		before = self.services(contract.name)
		with self.assertRaisesRegex(frappe.ValidationError, "individual"):
			add_contract_service(contract.name, extra, str(self.change), "Flat Rate")
		self.rate(extra, contract=contract.name, amount=17)
		added = add_contract_service(contract.name, extra, str(self.change), "Flat Rate")
		self.rate(retired, contract=contract.name, amount=40, effective=self.change)
		name_to_keep = before[retired].name
		name_to_drop = before[dropped].name
		change_contract_category(
			contract.name, target.name, str(self.change), "Test category change",
			{name_to_keep: {"action": "Keep"}, name_to_drop: {"action": "Terminate"}},
		)
		after = self.services(contract.name)
		self.assertEqual(after[common].name, before[common].name)
		self.assertEqual(after[retired].name, name_to_keep)
		self.assertEqual(after[extra].name, added["name"])
		self.assertEqual(after[retired].requires_individual_rate, 1)
		self.assertEqual(after[new].status, "Active")
		self.assertEqual(frappe.db.get_value("Contract Service", name_to_drop, "status"), "Terminated")
		self.assertEqual(frappe.db.get_value("Service Rate", old_rate.name, "flat_rate_price"), 100)
		contract.reload()
		self.assertEqual(contract.service_category, target.name)
		before_bill = build_contract_bill_payload(
			contract.name, self.start, self.change - timedelta(days=1), projection_mode=True,
		)
		after_bill = build_contract_bill_payload(contract.name, self.change, self.now, projection_mode=True)
		self.assertEqual({line["service_category"] for line in before_bill["items"]}, {old.name})
		self.assertEqual({line["service_category"] for line in after_bill["items"]}, {target.name})
		self.assertEqual({line["rate_scope"] for line in after_bill["items"]}, {"Standard", "Individual"})
		self.assertEqual(before_bill["service_discounts_total"], 10)
		self.assertEqual(after_bill["service_discounts_total"], 0)
		mixed = build_contract_bill_payload(
			contract.name, self.change - timedelta(days=5), self.change + timedelta(days=4),
			projection_mode=True,
		)
		slices = [line for line in mixed["items"] if line["contract_service"] == before[common].name]
		self.assertEqual(len(slices), 2)
		self.assertEqual(sum(Decimal(str(line["gross_amount"])) for line in slices), Decimal("110.00"))
		log = frappe.db.get_value("Service Contract Log", {
			"service_contract": contract.name, "change_type": "Category Change",
		}, ["previous_category", "new_category", "operation_date"])
		self.assertEqual(log, (old.name, target.name, self.change))

	def test_catalog_edit_and_selected_bulk_use_individual_operations(self):
		base, added = self.service_type("Base"), self.service_type("Added")
		category = self.category("Bulk category", base)
		rate = self.rate(base, category.name)
		a, b, c = (self.contract(category.name) for _ in range(3))
		with self.assertRaises(frappe.ValidationError):
			self.rate(added, category.name)
		rate.flat_rate_price = 999
		with self.assertRaises(frappe.ValidationError):
			rate.save()
		category.append("members", {"service_type": added, "billing_basis": "Flat Rate"})
		category.save()
		self.rate(added, category.name, amount=19)
		self.rate(added, category.name, amount=23, effective=self.now)
		self.assertEqual(len(category_service_type_query(
			"Service Type", "", "name", 0, 20, {"service_category": category.name},
		)), 2)
		self.assertTrue(all(added not in self.services(contract.name) for contract in (a, b, c)))
		preview = bulk_category_service(category.name, added, "Add", str(self.now), [a.name, b.name])
		self.assertEqual({row["status"] for row in preview}, {"Active"})
		self.assertNotIn(added, self.services(a.name))
		bulk_category_service(category.name, added, "Add", str(self.now), [a.name, b.name], preview=False)
		self.assertIn(added, self.services(a.name))
		self.assertNotIn(added, self.services(c.name))
		category.remove(category.members[1])
		category.save()
		self.assertIn(added, self.services(b.name))
		with self.assertRaises(frappe.ValidationError):
			self.rate(added, category.name, effective=self.now + timedelta(days=1))
		terminate_service(self.services(a.name)[added].name, str(self.now), "Individual termination")
		preview = bulk_category_service(category.name, added, "Terminate", str(self.now),
			service_contracts=[b.name], reason="Bulk termination")
		self.assertEqual(preview[0]["status"], "Terminated")
		self.assertIn(added, self.services(b.name))
		bulk_category_service(category.name, added, "Terminate", str(self.now),
			service_contracts=[b.name], reason="Bulk termination", preview=False)
		self.assertNotIn(added, self.services(b.name))

	def test_permissions_and_contract_state_gate_bulk_and_individual_changes(self):
		base, extra = self.service_type("Base"), self.service_type("Extra")
		category = self.category("Restricted", base)
		self.rate(base, category.name)
		contract = self.contract(category.name)
		draft = self.contract(category.name, submit=False)
		category.append("members", {"service_type": extra, "billing_basis": "Flat Rate"})
		category.save()
		self.rate(extra, category.name)
		with self.assertRaisesRegex(frappe.ValidationError, "Active"):
			add_contract_service(draft.name, extra, str(self.now))
		user = frappe.get_doc({
			"doctype": "User", "email": f"category-{self.tag}@example.test", "first_name": "Category auditor",
			"send_welcome_email": 0, "roles": [{"role": "Auditor"}],
		}).insert()
		frappe.set_user(user.name)
		try:
			with self.assertRaises(frappe.PermissionError):
				add_contract_service(contract.name, extra, str(self.now))
			preview = bulk_category_service(category.name, extra, "Add", str(self.now), [contract.name])
			self.assertIn("error", preview[0])
			with self.assertRaises(frappe.PermissionError):
				bulk_category_service(category.name, extra, "Add", str(self.now), [contract.name], preview=False)
		finally:
			frappe.set_user("Administrator")
		self.assertNotIn(extra, self.services(contract.name))

"""Convert legacy connection charges, fines, and suspension/reconnection orders."""

from collections import defaultdict
from decimal import Decimal

import frappe
from frappe.utils import cint, flt, getdate

from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.common.money import to_decimal
from qota.patches.v16_11_0_legacy_history import insert_history, pending, require, stable_id
from qota.patches.v16_11_0_migrate_contracts_to_contract_services import (
	earliest_historical_date,
	service_catalog,
	source_settings,
)
from qota.service_management.doctype.contract_service.contract_service import category_on_date
from qota.service_management.doctype.service_charge_type.service_charge_type import (
	ensure_native_charge_types,
	get_native_charge_type,
)
from qota.service_management.doctype.service_type_policy_revision.service_type_policy_revision import get_effective_policy_revision


def _ensure_initial_charge_types_and_rates() -> dict:
	native = ensure_native_charge_types()
	conn_type = native.get("Connection") or get_native_charge_type("Connection")
	reconn_type = native.get("Reconnection") or get_native_charge_type("Reconnection")

	fine_type = frappe.db.get_value(
		"Service Charge Type",
		{"charge_category": "Fine"},
		"name",
	)
	if not fine_type:
		ft_doc = frappe.get_doc(
			{
				"doctype": "Service Charge Type",
				"charge_name": "Service Fine",
				"charge_code": "SERVICE_FINE",
				"charge_category": "Fine",
				"allows_infraction_suspension": 1,
				"is_active": 1,
				"description": "Migrated historical Service Fine concept.",
			}
		)
		ft_doc.insert(ignore_permissions=True)
		fine_type = ft_doc.name

	settings = source_settings()
	default_conn = max(0.0, flt(settings.get("default_connection_fee")))
	default_reconn = settings.get("reconnection_fee_item")
	if default_reconn not in (None, ""):
		default_reconn = Decimal(str(default_reconn))
		require(default_reconn.is_finite() and default_reconn >= 0, "Invalid historical reconnection fee.")
	seed_date = earliest_historical_date()

	if not frappe.db.exists("Service Charge Rate", {"charge_type": conn_type, "docstatus": 1}):
		r = frappe.get_doc(
			{
				"doctype": "Service Charge Rate",
				"charge_type": conn_type,
				"scope": "General",
				"effective_from": seed_date,
				"amount": default_conn,
				"notes": "Seeded from Billing Settings default_connection_fee.",
			}
		)
		r.insert(ignore_permissions=True)
		r.submit()

	# The published fee was contractual. Only the primary service inherits
	# the observed setting. No earlier fee history is implied by this snapshot.
	for kind, reason in {"Arrears": None, **settings.get("legacy_reasons", {})}.items():
		free = kind == "Subscriber Request"
		if not free and default_reconn in (None, ""):
			continue
		rate = frappe.get_doc({
			"doctype": "Service Charge Rate",
			"charge_type": reconn_type,
			"scope": "Service Type",
			"service_type": settings["primary_service_type"],
			"suspension_reason": "Administrative" if reason else "Arrears",
			"administrative_reason": reason,
			"effective_from": seed_date if free else getdate(settings["receipt_cutoff"]),
			"amount": 0 if free else default_reconn,
			"notes": "Published subscriber request exemption." if free else "Observed Billing Settings fee.",
		})
		rate.insert()
		rate.submit()

	return {"Connection": conn_type, "Reconnection": reconn_type, "Fine": fine_type}


def _debt(doctype, name, contract, amount, entry_type, docstatus, quantum, target=None):
	references = [(doctype, name)]
	if target:
		references.append(target)
	debts = frappe.db.sql(
		"""
		SELECT name, service_contract, amount, status, entry_type
		FROM `tabDebt Ledger Entry`
		WHERE (reference_doctype, reference_name) IN %s AND docstatus <> 2
		""",
		(tuple(references),),
		as_dict=True,
	)
	amount_dec = to_decimal(amount, quantum)
	if cint(docstatus) != 1 or amount_dec == Decimal("0").quantize(quantum):
		require(not debts, f"Unexpected active obligation for {doctype} {name}.")
		return None
	require(
		len(debts) == 1
		and debts[0].service_contract == contract
		and to_decimal(debts[0].amount, quantum) == amount_dec
		and debts[0].entry_type == entry_type,
		f"Unverified obligation for {doctype} {name}.",
	)
	return debts[0]


def _repoint(debt, old_type, old_name, new_type, new_name):
	if not debt:
		return
	frappe.db.set_value(
		"Debt Ledger Entry",
		debt.name,
		{"reference_doctype": new_type, "reference_name": new_name},
		update_modified=False,
	)
	for name in frappe.get_all(
		"Refinancing Settled Debt",
		filters={
			"debt_ledger_entry": debt.name,
			"reference_doctype": old_type,
			"reference_name": old_name,
		},
		pluck="name",
	):
		frappe.db.set_value(
			"Refinancing Settled Debt",
			name,
			{"reference_doctype": new_type, "reference_name": new_name},
			update_modified=False,
		)


def _charge_status(docstatus: int, amount_dec: Decimal, debt, quantum: Decimal) -> str:
	if debt:
		return debt.status
	if cint(docstatus) == 2:
		return "Cancelled"
	if cint(docstatus) == 1 and amount_dec == Decimal("0").quantize(quantum):
		return "Paid"
	return "Draft"


def execute():
	if not pending():
		return
	settings = source_settings()
	water_label = (settings.get("water_service_label") or "").strip()
	catalog = service_catalog()
	water = settings.get("primary_service_type") or (catalog.get(water_label) if water_label else None)
	if not water:
		return

	quantum, precision = get_currency_quantum()
	types = _ensure_initial_charge_types_and_rates()
	plan = {
		r.service_contract: r
		for r in frappe.get_all(
			"Contract Service",
			filters={"service_type": water},
			fields=["name", "service_contract", "service_type", "service_category", "billing_basis"],
		)
	}
	contracts = {
		r.name: r
		for r in frappe.get_all(
			"Service Contract",
			fields=["name", "docstatus", "status", "subscriber", "full_name", "premises", "service_category", "end_date"],
		)
	}

	if frappe.db.has_table("Connection Bill"):
		for row in frappe.db.sql(
			"SELECT name, service_contract, posting_date, amount, docstatus FROM `tabConnection Bill`",
			as_dict=True,
		):
			service = plan.get(row.service_contract)
			if cint(row.docstatus) == 1:
				require(service, f"Unverified Contract Service for Connection Bill {row.name}.")
			debt = _debt(
				"Connection Bill",
				row.name,
				row.service_contract,
				row.amount,
				"Connection Fee",
				row.docstatus,
				quantum,
			)
			contract = contracts.get(row.service_contract)
			updates = {
				"service_type": water,
				"charge_type": types["Connection"],
				"default_amount": row.amount,
				"status": _charge_status(row.docstatus, to_decimal(row.amount, quantum), debt, quantum),
			}
			if service:
				updates["contract_service"] = service.name
				updates["service_category"] = (
					category_on_date(service.name, row.posting_date)
					if row.posting_date
					else service.service_category
				)
			elif contract and contract.service_category:
				updates["service_category"] = contract.service_category
			frappe.db.set_value("Connection Bill", row.name, updates, update_modified=False)

	fines = {}
	if frappe.db.has_table("Service Fine"):
		reason_col = "reason" if frappe.db.has_column("Service Fine", "reason") else "NULL"
		for row in frappe.db.sql(
			f"""
			SELECT name, service_contract, posting_date, amount, description, {reason_col} AS reason,
			       docstatus, creation, modified, owner, modified_by, subscriber, full_name, premises,
			       amended_from
			FROM `tabService Fine`
			""",
			as_dict=True,
		):
			name = stable_id("SCH", row.name)
			fines[row.name] = name
			service = plan.get(row.service_contract)
			if cint(row.docstatus) == 1:
				require(service, f"Unverified Contract Service for Service Fine {row.name}.")
			debt = _debt(
				"Service Fine",
				row.name,
				row.service_contract,
				row.amount,
				"Service Fine",
				row.docstatus,
				quantum,
				("Service Charge", name),
			)
			contract = contracts.get(row.service_contract)
			require(
				not frappe.db.exists("Service Charge", name), "Historical Service Charge identity collision."
			)
			service_cat = (
				category_on_date(service.name, row.posting_date)
				if service and row.posting_date
				else (
					service.service_category if service else (contract.service_category if contract else None)
				)
			)
			insert_history(
				"Service Charge",
				name,
				{
					"service_contract": row.service_contract,
					"subscriber": row.subscriber,
					"full_name": row.full_name,
					"premises": row.premises,
					"contract_service": service.name if service else None,
					"service_type": water,
					"service_category": service_cat,
					"charge_type": types["Fine"],
					"charge_category": "Fine",
					"posting_date": row.posting_date,
					"amount": row.amount,
					"default_amount": row.amount,
					"docstatus": row.docstatus,
					"status": _charge_status(row.docstatus, to_decimal(row.amount, quantum), debt, quantum),
					"description": row.description or row.reason,
					"trigger_doctype": "Service Fine",
					"trigger_name": row.name,
					"amended_from": stable_id("SCH", row.amended_from) if row.amended_from else None,
				},
				row,
			)
			_repoint(debt, "Service Fine", row.name, "Service Charge", name)

	if not frappe.db.has_table("Service Suspension"):
		return

	# Only outstanding interruptions need an individual operational continuation.
	# Completed transitions already live in each participating service's history.
	continuations = defaultdict(list)
	for component in frappe.db.sql(
		"""SELECT s.name, s.service_type, s.service_contract, s.billing_basis, h.reference_name,
		          h.service_category, h.effective_from
		   FROM `tabContract Service` s JOIN `tabContract Service History` h ON h.parent = s.name
		   WHERE s.service_type != %s AND s.status = 'Suspended' AND h.is_accredited = 1
		     AND h.reference_doctype = 'Service Suspension' AND h.effective_to IS NULL
		   ORDER BY s.name""",
		(water,), as_dict=True,
	):
		continuations[component.reference_name].append(component)

	pairs = defaultdict(list)
	if frappe.db.has_table("Service Reconnection"):
		order_date = (
			"reconnection_date"
			if frappe.db.has_column("Service Reconnection", "reconnection_date")
			else "NULL"
		)
		for row in frappe.db.sql(
			f"""
			SELECT name, service_contract, service_suspension, docstatus, status, reconnection_fee,
			       execution_date, {order_date} AS reconnection_date, remarks, initial_reading,
			       creation, owner, modified, modified_by
			FROM `tabService Reconnection`
			WHERE docstatus = 1
			ORDER BY creation, name
			""",
			as_dict=True,
		):
			require(
				row.service_suspension, f"Submitted Service Reconnection {row.name} has no source suspension."
			)
			pairs[row.service_suspension].append(row)

	fine_ref = "service_fine" if frappe.db.has_column("Service Suspension", "service_fine") else "NULL"
	for row in frappe.db.sql(
		f"""
		SELECT name, service_contract, docstatus, status, suspension_type, posting_date, effective_date,
		       executed_date, final_reading, {fine_ref} AS service_fine, remarks,
		       creation, modified, owner, modified_by
		FROM `tabService Suspension`
		ORDER BY creation, name
		""",
		as_dict=True,
	):
		children = pairs.pop(row.name, [])
		require(len(children) <= 1, f"Multiple submitted Service Reconnections reference {row.name}.")
		sr = children[0] if children else None
		require(
			not sr or sr.service_contract == row.service_contract,
			f"Cross-contract reconnection detected for Service Suspension {row.name}.",
		)
		service = plan.get(row.service_contract)
		if cint(row.docstatus) == 1:
			require(service, f"Unverified Contract Service for Service Suspension {row.name}.")
		contract = contracts.get(row.service_contract)
		require(
			contract, f"Missing Service Contract {row.service_contract} for Service Suspension {row.name}."
		)

		name = stable_id("SSC", row.name)
		debt = (
			_debt(
				"Service Reconnection",
				sr.name,
				sr.service_contract,
				sr.reconnection_fee,
				"Reconnection Fee",
				sr.docstatus,
				quantum,
				("Service Status Cycle", name),
			)
			if sr
			else None
		)
		reason = {"By Fine": "Infraction"}.get(row.suspension_type, row.suspension_type)
		require(
			reason in ("Arrears", "Subscriber Request", "Infraction"),
			f"Unknown suspension reason '{row.suspension_type}' on {row.name}.",
		)

		administrative_reason = settings.get("legacy_reasons", {}).get(reason)
		require(reason == "Arrears" or administrative_reason, "Missing administrative reason mapping.")
		require(not row.service_fine or reason == "Infraction", "Contradictory historical suspension fine.")
		if reason == "Infraction":
			require(row.service_fine and fines.get(row.service_fine), "Missing historical suspension fine.")
		if cint(row.docstatus) == 2:
			status = "Cancelled"
		elif cint(row.docstatus) == 0:
			status = "Draft"
		elif sr and sr.status == "Executed":
			status = "Completed"
		elif contract.status == "Closed":
			status = "Closed by Termination"
		elif sr:
			status = {
				"Executed": "Completed",
				"Scheduled": "Pending Reconnection Payment",
				"Paid": "Pending Reconnection Payment",
				"Unpaid": "Pending Reconnection Payment",
			}.get(sr.status)
		else:
			status = {
				"Executed": "Suspension Executed",
				"Scheduled": "Suspension Scheduled",
				"Draft": "Suspension Scheduled",
			}.get(row.status)
		require(status, f"Unsupported suspension lifecycle on {row.name}.")

		ref_date = getdate(row.effective_date or row.posting_date or row.creation)
		audit = get_effective_policy_revision(water, ref_date)
		service_cat = category_on_date(service.name, ref_date) if service else contract.service_category
		fields = {
			"source_legacy_suspension": row.name,
			"source_legacy_reconnection": sr.name if sr else None,
			"service_contract": row.service_contract,
			"subscriber": contract.subscriber,
			"premises": contract.premises,
			"full_name": contract.full_name,
			"contract_service": service.name if service else None,
			"service_type": water,
			"service_category": service_cat,
			"billing_basis": service.billing_basis if service else "Flat Rate",
			"policy_revision": audit["name"],
			"suspension_reason": "Administrative" if administrative_reason else "Arrears",
			"administrative_reason": administrative_reason,
			"status": status,
			"docstatus": row.docstatus,
			"suspension_order_date": row.posting_date,
			"scheduled_suspension_date": row.effective_date or row.executed_date,
			"executed_suspension_date": row.executed_date,
			"suspension_closing_reading": row.final_reading,
			"suspension_notes": row.remarks,
			"source_service_charge": fines.get(row.service_fine),
			"requires_technical_cut": 1,
			"requires_technical_reconnection": 1,
			"captured_currency": settings.get("default_currency"),
			"captured_currency_precision": precision,
		}
		if status == "Closed by Termination":
			fields.update(closure_reference_doctype="Service Contract", closure_reference_name=contract.name)
			if contract.end_date and row.executed_date and contract.end_date >= row.executed_date:
				# The source documents the date only, not a time or operator.
				fields.update(terminated_at=contract.end_date, termination_reason="Contract end date (date only).")
			else:
				fields.update(termination_reason="Historical termination date not established.")
		if sr:
			fee_dec = to_decimal(sr.reconnection_fee, quantum)
			if not fee_dec and status == "Pending Reconnection Payment":
				fields["status"] = "Reconnection Requested"
			fields.update(
				reconnection_order_date=sr.reconnection_date or getdate(sr.creation),
				reconnection_order_at=sr.creation,
				valuation_currency=settings.get("default_currency"),
				valuation_precision=precision,
				reconnection_order_by=sr.owner,
				executed_reconnection_date=sr.execution_date if sr.status == "Executed" else None,
				reconnection_start_reading=sr.initial_reading,
				reconnection_evidence=sr.remarks,
				reconnection_charge_applies=int(fee_dec > Decimal("0")),
				reconnection_charge_type=types["Reconnection"] if fee_dec > Decimal("0") else None,
				reconnection_default_amount=sr.reconnection_fee,
				reconnection_final_amount=sr.reconnection_fee,
				reconnection_payment_status=debt.status if debt else "Not Applicable",
				reconnection_dle=debt.name if debt else None,
			)
		require(
			not frappe.db.exists("Service Status Cycle", name),
			"Historical Service Status Cycle identity collision.",
		)
		insert_history("Service Status Cycle", name, fields, row)
		for component in continuations.pop(row.name, []):
			require(
				component.service_contract == row.service_contract and row.status == "Executed"
				and row.docstatus == 1 and row.executed_date and status in (
					"Suspension Executed", "Pending Reconnection Payment"
				),
				f"Inconsistent open interruption for {component.name}.",
			)
			continuation = stable_id("SSC", row.name, component.name)
			policy = get_effective_policy_revision(component.service_type, component.effective_from)
			require(not frappe.db.exists("Service Status Cycle", continuation),
				"Historical service continuation identity collision.")
			insert_history(
				"Service Status Cycle", continuation,
				{
					"source_legacy_suspension": row.name,
					"service_contract": row.service_contract,
					"subscriber": contract.subscriber,
					"premises": contract.premises,
					"full_name": contract.full_name,
					"contract_service": component.name,
					"service_type": component.service_type,
					"service_category": component.service_category,
					"billing_basis": component.billing_basis,
					"policy_revision": policy["name"],
					"suspension_reason": "Administrative" if administrative_reason else "Arrears",
					"administrative_reason": administrative_reason,
					"status": "Suspension Executed",
					"docstatus": 1,
					"suspension_order_date": row.posting_date,
					"scheduled_suspension_date": row.effective_date or row.executed_date,
					"executed_suspension_date": row.executed_date,
					"suspension_notes": row.remarks,
					"requires_technical_cut": 0,
					"requires_technical_reconnection": 0,
					"captured_currency": settings.get("default_currency"),
					"captured_currency_precision": precision,
				}, row,
			)
		if debt:
			_repoint(debt, "Service Reconnection", sr.name, "Service Status Cycle", name)

	require(not continuations, "Missing source of a historical service interruption.")
	require(not pairs, "A submitted Service Reconnection references a missing historical suspension.")

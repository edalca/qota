# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Reprice submitted evidence through the ordinary billing calculation."""

import json
from collections import defaultdict
from decimal import Decimal
from types import SimpleNamespace

import frappe
from frappe import _
from frappe.utils import cint, getdate, get_datetime

from qota.billing.engine import _compute_service_subsegments, compute_discount_totals, resolve_rate_for_day
from qota.billing.periods import BillingIssueError, iter_dates
from qota.common.money import get_currency_quantum, reconcile_largest_remainder, to_decimal


def _fail(bill, reason):
	raise BillingIssueError(
		"INSUFFICIENT_HISTORICAL_EVIDENCE", _("Insufficient Historical Billing Evidence"),
		_("Monthly Bill {0}: {1}").format(bill.name, reason),
	)


def _audit(bill):
	try:
		data = json.loads(bill.billing_details_json or "null")
	except (TypeError, ValueError):
		data = None
	if not isinstance(data, dict) or not isinstance(data.get("selected_rules"), list):
		_fail(bill, _("The historical discount selection is missing."))
	return data


def get_historical_discount_rules(bill) -> list[dict]:
	"""Keep the exact selection and parameters originally awarded to this contract."""
	if isinstance(bill, str):
		bill = frappe.get_doc("Monthly Bill", bill)
	rules = []
	for selection in _audit(bill)["selected_rules"]:
		if not isinstance(selection, dict) or not selection.get("name"):
			_fail(bill, _("A historical discount rule is not identifiable."))
		if all(field in selection for field in ("discount_percentage", "fixed_amount", "service_type", "service_category")):
			rules.append(selection)
			continue
		# Older invoices saved the awarded rule name without its economic parameters.
		rule = frappe.db.get_value("Discount Rule", selection["name"], [
			"name", "discount_name", "application_scope", "discount_type", "service_type", "service_category",
			"discount_percentage", "fixed_amount", "modified",
		], as_dict=True)
		if (
			not rule or not rule.modified or not bill.creation or get_datetime(rule.modified) > get_datetime(bill.creation)
			or rule.application_scope != selection.get("application_scope")
			or rule.discount_type != selection.get("discount_type")
		):
			_fail(bill, _("Historical parameters for discount rule {0} cannot be established.").format(selection["name"]))
		rule.pop("modified", None)
		rules.append(rule)
	return rules


def _matches_rate(rate, item, day, service_contract) -> bool:
	if rate.service_type != item.service_type or rate.billing_basis != item.billing_basis:
		return False
	if day < getdate(rate.effective_from) or (rate.effective_to and day > getdate(rate.effective_to)):
		return False
	if rate.rate_scope == "Individual":
		return (rate.contract_service == item.contract_service if rate.contract_service
			else rate.service_contract == service_contract)
	return rate.service_category == item.service_category and item.rate_scope != "Individual"


def _applicable_rates(bill, source):
	"""Carry forward rates already posted on this invoice when a later operation reprices it."""
	if not frappe.db.exists("DocType", "Billing Regularization"):
		return [source]
	manual_override = frappe.db.sql(
		"""
		SELECT regularization.name
		FROM `tabBilling Regularization Item` item
		JOIN `tabBilling Regularization` regularization ON regularization.name = item.parent
		WHERE item.monthly_bill = %s AND item.result = 'Processed'
		  AND item.docstatus = 1 AND regularization.docstatus = 1
		  AND regularization.mode = 'Billing Adjustment'
		  AND item.delta != 0 AND COALESCE(item.replacement_bill, '') = ''
		  AND COALESCE(regularization.service_rate, '') = ''
		LIMIT 1
		""",
		(bill.name,),
	)
	if manual_override:
		_fail(
			bill,
			_("A previous manual economic adjustment ({0}) requires manual review before applying a retroactive rate.").format(
				manual_override[0][0]
			),
		)
	rows = frappe.db.sql(
		"""
		SELECT DISTINCT regularization.service_rate
		FROM `tabBilling Regularization Item` item
		JOIN `tabBilling Regularization` regularization ON regularization.name = item.parent
		WHERE item.monthly_bill = %s AND item.result = 'Processed' AND regularization.docstatus = 1
		  AND regularization.mode = 'Billing Adjustment' AND COALESCE(regularization.service_rate, '') != ''
		  AND regularization.service_rate != %s
		""",
		(bill.name, source.name),
	)
	return [frappe.get_doc("Service Rate", name) for (name,) in rows] + [source]


def _price_snapshot(bill, rate, quantum):
	start, end = getdate(bill.start_date), getdate(bill.end_date)
	cycle = frappe.db.get_value("Billing Cycle", bill.billing_cycle, [
		"start_date", "end_date", "is_transition_cycle", "previous_cycle_start_day",
	], as_dict=True) if bill.billing_cycle else None
	if bill.billing_cycle and (not cycle or (getdate(cycle.start_date), getdate(cycle.end_date)) != (start, end)):
		_fail(bill, _("The original Billing Cycle and its dates cannot be established."))
	if not bill.items:
		_fail(bill, _("The original service segments are missing."))
	if not cycle and any(item.get("charge_mode") == "Transition" for item in bill.items):
		_fail(bill, _("The transition billing cycle needed to reprice this invoice is missing."))
	audit = _audit(bill)
	approved_rates = _applicable_rates(bill, rate)
	by_service = defaultdict(list)
	for item in bill.items:
		if not all(item.get(field) for field in (
			"contract_service", "service_type", "service_category", "billing_basis", "service_rate", "policy_revision",
			"segment_start", "segment_end", "active_days",
		)):
			_fail(bill, _("The original service segment or policy is incomplete."))
		by_service[item.contract_service].append(item)

	baseline_lines = []
	target_lines = []
	for service, items in sorted(by_service.items()):
		active = {}
		original = {}
		target = {}
		meter_quantities = set()
		for item in items:
			seg_start, seg_end = getdate(item.segment_start), getdate(item.segment_end)
			if not start <= seg_start <= seg_end <= end or (seg_end - seg_start).days + 1 != cint(item.active_days):
				_fail(bill, _("The original active-day evidence conflicts with the service segment."))
			stored_rate = frappe.get_doc("Service Rate", item.service_rate)
			policy = frappe.get_doc("Service Type Policy Revision", item.policy_revision)
			if (
				stored_rate.docstatus != 1 or policy.service_type != item.service_type
				or stored_rate.service_type != item.service_type or stored_rate.billing_basis != item.billing_basis
				or (stored_rate.rate_scope == "Standard" and stored_rate.service_category != item.service_category)
				or (stored_rate.rate_scope == "Individual" and (
					stored_rate.contract_service != service if stored_rate.contract_service
					else stored_rate.service_contract != bill.service_contract
				))
				or getdate(stored_rate.effective_from) > seg_start
				or cint(policy.allow_discounts) != cint(item.allow_discounts)
			):
				_fail(bill, _("The original rate or policy conflicts with its service segment."))
			if item.billing_basis == "Metered":
				meter_quantities.add(Decimal(str(item.consumption_m3 or 0)))
			for day in iter_dates(seg_start, seg_end):
				if day in active:
					_fail(bill, _("Original service segments overlap."))
				active[day] = {"date": day, "billing_basis": item.billing_basis,
					"service_category": item.service_category}
				original[day] = {"policy": policy.as_dict(), "rate": stored_rate.as_dict()}
				target[day] = original[day]
				candidates = [candidate for candidate in approved_rates if _matches_rate(candidate, item, day, bill.service_contract)]
				if candidates:
					candidate = max(candidates, key=lambda proposed: (
						proposed.rate_scope == "Individual", getdate(proposed.effective_from), proposed.name,
					))
					effective_rate = resolve_rate_for_day(
						service_type=item.service_type, service_category=item.service_category,
						contract_service=service, service_contract=bill.service_contract, billing_basis=item.billing_basis, target_date=day,
					)
					if effective_rate["name"] == candidate.name:
						target[day] = {**original[day], "rate": effective_rate}
					elif effective_rate["name"] not in {approved.name for approved in approved_rates}:
						# A rate that has not been posted cannot remove an earlier posted rate.
						prior = [approved for approved in candidates if approved.name != rate.name]
						if prior and candidate in prior:
							target[day] = {**original[day], "rate": candidate.as_dict()}

		reading_names = audit.get("meter_readings_by_service", {}).get(service, [])
		consumption = Decimal(0)
		if meter_quantities:
			if len(meter_quantities) != 1 or not reading_names or len(set(reading_names)) != len(reading_names):
				_fail(bill, _("The original meter readings or consumption are incomplete."))
			readings = frappe.get_all("Meter Reading", filters={
				"name": ["in", reading_names], "docstatus": 1, "contract_service": service,
			}, fields=["name", "consumption"])
			consumption = sum((Decimal(str(row.consumption or 0)) for row in readings), Decimal(0))
			if len(readings) != len(reading_names) or consumption != next(iter(meter_quantities)):
				_fail(bill, _("Original meter readings do not substantiate the billed consumption."))
		arguments = {
			"cs_doc": SimpleNamespace(name=service, service_type=items[0].service_type),
			"active_days": [active[day] for day in sorted(active)], "cycle_name": bill.billing_cycle,
			"cycle_start": start, "cycle_end": end, "is_transition_cycle": bool(cycle and cint(cycle.is_transition_cycle)),
			"previous_cycle_start_day": cycle.previous_cycle_start_day if cycle else None, "quantum": quantum,
			"meter_evidence": (consumption, reading_names),
		}
		baseline_lines.extend(_compute_service_subsegments(**arguments, historical_pricing=original))
		target_lines.extend(_compute_service_subsegments(**arguments, historical_pricing=target))
	return baseline_lines, target_lines


def calculate_retroactive_bill(rate, bill) -> dict:
	if isinstance(rate, str):
		rate = frappe.get_doc("Service Rate", rate)
	if isinstance(bill, str):
		bill = frappe.get_doc("Monthly Bill", bill)
	if rate.docstatus != 1 or bill.docstatus != 1:
		_fail(bill, _("Both the source rate and the original Monthly Bill must be submitted."))
	quantum, _precision = get_currency_quantum()
	rules = get_historical_discount_rules(bill)
	baseline_lines, target_lines = _price_snapshot(bill, rate, quantum)
	baseline = compute_discount_totals(baseline_lines, rules, quantum)
	for field in ("grand_total", "gross_services_total", "service_discounts_total", "general_pct_discount_amount",
		"general_fixed_discount_amount"):
		if to_decimal(baseline[field], quantum) != to_decimal(bill.get(field), quantum):
			_fail(bill, _("Historical pricing evidence does not reconcile to the original Monthly Bill."))
	target = compute_discount_totals(target_lines, rules, quantum)
	services = {}
	for source, label in ((baseline, "original"), (target, "target")):
		for item in source["items"]:
			service = services.setdefault(item["contract_service"], {
				"contract_service": item["contract_service"], "service_type": item["service_type"],
				"original_gross": Decimal(0), "target_gross": Decimal(0),
				"original_net": Decimal(0), "target_net": Decimal(0),
				"original_rates": set(), "target_rates": set(),
			})
			service[f"{label}_gross"] += to_decimal(item["gross_amount"], quantum)
			service[f"{label}_net"] += to_decimal(item["amount"], quantum)
			service[f"{label}_rates"].add(item["service_rate"])
	original_nets = reconcile_largest_remainder(to_decimal(baseline["grand_total"], quantum),
		{key: line["original_net"] for key, line in services.items()}, quantum)
	corrected_nets = reconcile_largest_remainder(to_decimal(target["grand_total"], quantum),
		{key: line["target_net"] for key, line in services.items()}, quantum)
	return {
		"original_amount": baseline["grand_total"], "target_amount": target["grand_total"],
		"original_gross": baseline["gross_services_total"], "target_gross": target["gross_services_total"],
		"original_discount": baseline["total_discount_applied"], "target_discount": target["total_discount_applied"],
		"original_service_nets": {key: str(value) for key, value in original_nets.items()},
		"corrected_service_nets": {key: str(value) for key, value in corrected_nets.items()},
		"services": [
			{key: sorted(value) if isinstance(value, set) else str(value) if isinstance(value, Decimal) else value
				for key, value in service.items()}
			for service in services.values()
		],
		"target_items": target["items"],
		"discount_rules": target["selected_rules"],
		"service_nets_after_general_discounts": True,
	}

# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Reprice submitted evidence through the ordinary billing calculation by delegating business rules to DocType owners."""

from collections import defaultdict
from decimal import Decimal
from types import SimpleNamespace

import frappe
from frappe import _
from frappe.utils import cint, getdate

from qota.billing.doctype.billing_cycle.billing_cycle import get_verified_historical_cycle
from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.billing.doctype.billing_year.billing_year import validate_open_service_interval
from qota.billing.doctype.discount_rule.discount_rule import (
	compute_discount_totals,
	resolve_historical_awarded_rule,
)
from qota.billing.doctype.meter_reading.meter_reading import verify_historical_billed_consumption
from qota.billing.doctype.monthly_bill.monthly_bill import (
	get_billing_audit_snapshot,
	project_service_nets,
	service_items,
)
from qota.billing.doctype.service_rate.service_rate import (
	ServiceRateResolutionError,
	get_verified_segment_rate,
	price_service_subsegments,
	resolve_rate_for_day,
	select_retroactive_day_rate,
)
from qota.billing.periods import BillingIssueError, iter_dates
from qota.common.money import to_decimal
from qota.service_management.doctype.service_type_policy_revision.service_type_policy_revision import (
	get_verified_segment_policy_revision,
)


def _fail(bill, reason):
	raise BillingIssueError(
		"INSUFFICIENT_HISTORICAL_EVIDENCE",
		_("Insufficient Historical Billing Evidence"),
		_("Monthly Bill {0}: {1}").format(bill.name, reason),
	)


def _audit(bill):
	data = get_billing_audit_snapshot(bill)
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
		rule = resolve_historical_awarded_rule(selection, bill.get("creation"))
		if rule is None:
			_fail(
				bill,
				_("Historical parameters for discount rule {0} cannot be established.").format(
					selection["name"]
				),
			)
		rules.append(rule)
	return rules


def _price_snapshot(bill, rate, quantum, *, approved_rates=None):
	start, end = getdate(bill.start_date), getdate(bill.end_date)
	segments = service_items(bill.items)
	if not segments:
		_fail(bill, _("The original service segments are missing."))
	requires_transition = any(item.get("charge_mode") == "Transition" for item in segments)
	cycle, cycle_err = get_verified_historical_cycle(
		bill.billing_cycle,
		start,
		end,
		requires_transition=requires_transition,
	)
	if cycle_err == "missing_cycle_dates":
		_fail(bill, _("The original Billing Cycle and its dates cannot be established."))
	if cycle_err == "missing_transition_cycle":
		_fail(bill, _("The transition billing cycle needed to reprice this invoice is missing."))

	audit = _audit(bill)
	effective_rates = list(approved_rates) if approved_rates is not None else [rate]
	by_service = defaultdict(list)
	for item in segments:
		if not all(
			item.get(field)
			for field in (
				"contract_service",
				"service_type",
				"service_category",
				"billing_basis",
				"service_rate",
				"policy_revision",
				"segment_start",
				"segment_end",
				"active_days",
			)
		):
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
			stored_rate = get_verified_segment_rate(
				item.service_rate,
				service_type=item.service_type,
				billing_basis=item.billing_basis,
				service_category=item.service_category,
				contract_service=service,
				service_contract=bill.get("service_contract"),
				segment_start=seg_start,
			)
			policy = get_verified_segment_policy_revision(
				item.policy_revision,
				service_type=item.service_type,
				allow_discounts=cint(item.allow_discounts),
			)
			if stored_rate is None or policy is None:
				_fail(bill, _("The original rate or policy conflicts with its service segment."))
			if item.billing_basis == "Metered":
				meter_quantities.add(Decimal(str(item.consumption_m3 or 0)))
			for day in iter_dates(seg_start, seg_end):
				if day in active:
					_fail(bill, _("Original service segments overlap."))
				active[day] = {
					"date": day,
					"billing_basis": item.billing_basis,
					"service_category": item.service_category,
				}
				original[day] = {"policy": policy.as_dict(), "rate": stored_rate.as_dict()}
				target[day] = original[day]
				try:
					selected_rate = select_retroactive_day_rate(
						effective_rates,
						rate,
						item=item,
						contract_service=service,
						service_contract=bill.get("service_contract"),
						target_date=day,
						rate_resolver=resolve_rate_for_day,
					)
				except ServiceRateResolutionError as exc:
					raise BillingIssueError(
						exc.code, exc.reason, exc.details, contract_service=exc.contract_service
					) from exc
				if selected_rate is not None:
					target[day] = {**original[day], "rate": selected_rate}

		reading_names = audit.get("meter_readings_by_service", {}).get(service, [])
		consumption = Decimal(0)
		if meter_quantities:
			if len(meter_quantities) != 1 or not reading_names or len(set(reading_names)) != len(reading_names):
				_fail(bill, _("The original meter readings or consumption are incomplete."))
			ok, consumption = verify_historical_billed_consumption(
				service,
				reading_names,
				next(iter(meter_quantities)),
			)
			if not ok:
				_fail(bill, _("Original meter readings do not substantiate the billed consumption."))
		arguments = {
			"cs_doc": SimpleNamespace(
				name=service,
				service_type=items[0].service_type,
				service_contract=bill.get("service_contract"),
			),
			"active_days": [active[day] for day in sorted(active)],
			"cycle_start": start,
			"cycle_end": end,
			"is_transition_cycle": bool(cycle and cint(cycle.is_transition_cycle)),
			"previous_cycle_start_day": cycle.previous_cycle_start_day if cycle else None,
			"quantum": quantum,
			"total_m3": consumption,
			"reading_names": reading_names,
		}
		try:
			baseline_lines.extend(price_service_subsegments(**arguments, historical_pricing=original))
			target_lines.extend(price_service_subsegments(**arguments, historical_pricing=target))
		except ServiceRateResolutionError as exc:
			raise BillingIssueError(
				exc.code, exc.reason, exc.details, contract_service=exc.contract_service
			) from exc
	return baseline_lines, target_lines


def calculate_retroactive_bill(rate, bill, *, approved_rates=None) -> dict:
	if isinstance(rate, str):
		rate = frappe.get_doc("Service Rate", rate)
	if isinstance(bill, str):
		bill = frappe.get_doc("Monthly Bill", bill)
	if rate.docstatus != 1 or bill.docstatus != 1:
		_fail(bill, _("Both the source rate and the original Monthly Bill must be submitted."))
	validate_open_service_interval(bill.start_date, bill.end_date)
	quantum, _precision = get_currency_quantum()
	rules = get_historical_discount_rules(bill)
	baseline_lines, target_lines = _price_snapshot(bill, rate, quantum, approved_rates=approved_rates)
	baseline = compute_discount_totals(baseline_lines, rules, quantum)
	for field in (
		"grand_total",
		"gross_services_total",
		"service_discounts_total",
		"general_pct_discount_amount",
		"general_fixed_discount_amount",
	):
		if to_decimal(baseline[field], quantum) != to_decimal(bill.get(field), quantum):
			_fail(bill, _("Historical pricing evidence does not reconcile to the original Monthly Bill."))
	target = compute_discount_totals(target_lines, rules, quantum)
	original_nets = project_service_nets(baseline, quantum)
	corrected_nets = project_service_nets(target, quantum)
	services = {}
	for source, label in ((baseline, "original"), (target, "target")):
		for item in source["items"]:
			service = services.setdefault(
				item["contract_service"],
				{
					"contract_service": item["contract_service"],
					"service_type": item["service_type"],
					"original_gross": Decimal(0),
					"target_gross": Decimal(0),
					"original_net": Decimal(0),
					"target_net": Decimal(0),
					"original_rates": set(),
					"target_rates": set(),
				},
			)
			service[f"{label}_gross"] += to_decimal(item["gross_amount"], quantum)
			service[f"{label}_net"] = (original_nets if label == "original" else corrected_nets)[item["contract_service"]]
			service[f"{label}_rates"].add(item["service_rate"])
	installments = to_decimal(bill.get("installment_total"), quantum)
	return {
		"installment_total": installments,
		"original_consolidated_total": to_decimal(baseline["grand_total"], quantum) + installments,
		"target_consolidated_total": to_decimal(target["grand_total"], quantum) + installments,
		"original_amount": baseline["grand_total"],
		"target_amount": target["grand_total"],
		"original_gross": baseline["gross_services_total"],
		"target_gross": target["gross_services_total"],
		"original_discount": baseline["total_discount_applied"],
		"target_discount": target["total_discount_applied"],
		"original_service_nets": {key: str(value) for key, value in original_nets.items()},
		"corrected_service_nets": {key: str(value) for key, value in corrected_nets.items()},
		"services": [
			{
				key: sorted(value)
				if isinstance(value, set)
				else str(value)
				if isinstance(value, Decimal)
				else value
				for key, value in service.items()
			}
			for service in services.values()
		],
		"target_items": target["items"],
		"discount_rules": target["selected_rules"],
		"service_nets_after_general_discounts": True,
	}

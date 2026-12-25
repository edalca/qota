# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Native authorization, preview preparation, execution, history, and reversal for billing regularizations."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from decimal import Decimal

import frappe
from qota.common.transactions import authorized_execution_plan
from frappe import _
from frappe.query_builder.functions import Count
from frappe.utils import cint, getdate

from qota.billing.doctype.billing_cycle.billing_cycle import (
	get_contiguous_cycle_range,
	get_cycle_transition_metadata,
	lock_billing_cycles,
)
from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.billing.doctype.billing_year.billing_year import (
	get_billing_year_number, lock_calendar, require_issuable_period,
	is_billing_year_closed,
)
from qota.billing.doctype.discount_rule.discount_rule import compute_discount_totals
from qota.billing.doctype.monthly_bill.monthly_bill import (
	MONTH_NAME_TO_NUM,
	apply_effective_regularization_projection,
	find_overlapping_active_bills,
	get_effective_surcharge_basis,
	project_service_nets,
	revert_effective_regularization_projection,
	sync_monthly_bill_payment_status,
)
from qota.billing.doctype.service_charge.service_charge import (
	calculate_paid_surcharge_credit,
	get_source_monthly_bill_for_charge,
	has_submitted_bill_surcharges,
)
from qota.billing.doctype.service_rate.service_rate import get_affected_monthly_bills, get_confirmed_retroactive_rate
from qota.billing.engine import evaluate_contract_gross_lines
from qota.billing.historical_pricing import (
	calculate_retroactive_bill,
	get_historical_discount_rules,
)
from qota.billing.periods import EXCLUDED, BillingIssueError, ContractPeriodEvidence, billing_period
from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import (
	get_verified_automatic_advance_applications,
	record_available_credit,
	reverse_advance_movements_for_reference,
)
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	REGULARIZATION_LEDGER_FIELDS,
	UNWAIVABLE_DEBT_ENTRY_TYPES,
	apply_dle_settlement,
	get_monthly_bill_obligations,
	monthly_adjustment_position,
	allocate_restricted_credit,
	get_operative_monthly_bill,
	get_verified_obligation_ledger_state,
	has_period_obligation,
	has_non_advance_settlement_or_reservation,
	is_obligation_waiver_eligible,
	make_debt_ledger_entry,
	void_unsettled_debt_for_regularization,
)
from qota.common.dates import local_now, local_today
from qota.common.home import can_read_fields, read_rows
from qota.common.money import to_decimal
from qota.common.transactions import (
	DocumentWithProtectedChildren,
	ExecutionSeal,
	block_document_rename,
	isolated_savepoint,
	validate_child_row_provenance,
	verify_mandatory_participants,
)
from qota.service_management.doctype.service_contract.service_contract import (
	get_regularization_contract_header,
	is_open_contract, is_closed_contract,
)


DOCTYPE = "Billing Regularization"
ITEM = "Billing Regularization Item"
BILLING_ADJUSTMENT = "Billing Adjustment"
BILL_REPLACEMENT = "Bill Replacement"
PERIOD_EXCLUSION = "Period Exclusion"
DEBT_WAIVER = "Debt Waiver"
MODES = (PERIOD_EXCLUSION, BILL_REPLACEMENT, BILLING_ADJUSTMENT, DEBT_WAIVER)
RETRYABLE = ("Ready", "Technical Error")
CLOSED_CONTRACT = "Closed Contract"
HISTORICAL_INCONSISTENCY = "Historical Inconsistency"
STALE_PREVIEW = "Stale Preview"
NO_DIFFERENCE = "No Economic Difference"
PROCESSED = "Processed"
ZERO = Decimal("0")
UNWAIVABLE = UNWAIVABLE_DEBT_ENTRY_TYPES
LEDGER_FIELDS = REGULARIZATION_LEDGER_FIELDS
_REGULARIZATION_DEPENDENCY_PARTICIPANTS: tuple[str, ...] = (
	"Service Status Cycle",
	"Debt Refinancing",
	"Payment Receipt",
)

REQUEST_FIELDS = (
	"mode", "service_contract", "service_rate", "monthly_bill", "first_billing_cycle", "last_billing_cycle",
	"debt_ledger_entry", "waiver_amount", "recalculate_bill", "target_amount", "corrected_service_amounts",
	"independent_due_date", "reason", "evidence",
)


class RegularizationReviewRequired(Exception):
	pass


def _review(message):
	raise RegularizationReviewRequired(message)


def as_json(value):
	return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":"))


def fingerprint(value):
	return hashlib.sha256(as_json(value).encode()).hexdigest()


def _details(row):
	return json.loads(row.get("details") or "{}")


def get_effective_bill_adjustments(monthly_bill, *, for_update=False):
	"""Read accounted billing adjustments for a Monthly Bill in execution order."""
	return frappe.db.sql(
		"""
		SELECT i.*, i.parent AS regularization, r.service_rate AS regularization_service_rate
		FROM `tabBilling Regularization Item` i
		JOIN `tabBilling Regularization` r ON r.name = i.parent
		WHERE i.monthly_bill = %s AND i.parenttype = 'Billing Regularization'
		  AND i.docstatus = 1 AND r.docstatus = 1 AND i.result = 'Processed'
		  AND COALESCE(i.replacement_bill, '') = ''
		ORDER BY i.executed_at, i.parent, i.name
		""" + (" FOR UPDATE" if for_update else ""),
		(monthly_bill,),
		as_dict=True,
	)


def get_source_contract(operation):
	"""Resolve and validate the single-contract scope supplied by a native document."""
	valid_source = {
		PERIOD_EXCLUSION: ("first_billing_cycle", "last_billing_cycle"),
		BILL_REPLACEMENT: ("monthly_bill",),
		BILLING_ADJUSTMENT: ("monthly_bill", "service_rate"),
		DEBT_WAIVER: ("debt_ledger_entry",),
	}
	if operation.mode not in valid_source:
		frappe.throw(_("Select a valid regularization mode."))
	unrelated = {"first_billing_cycle", "last_billing_cycle", "monthly_bill", "service_rate", "debt_ledger_entry"}
	if any(operation.get(field) for field in unrelated.difference(valid_source[operation.mode])):
		frappe.throw(_("Clear source fields that do not belong to the selected regularization mode."))
	if operation.service_rate:
		if operation.monthly_bill or operation.service_contract:
			frappe.throw(_("A tariff regularization uses the contracts and invoices affected by the source rate."))
		return None
	if operation.monthly_bill or operation.debt_ledger_entry:
		doctype, name = (
			("Monthly Bill", operation.monthly_bill)
			if operation.monthly_bill else ("Debt Ledger Entry", operation.debt_ledger_entry)
		)
		frappe.has_permission(doctype, "read", name, throw=True)
		contract = frappe.db.get_value(doctype, name, "service_contract")
		if not contract or (operation.service_contract and operation.service_contract != contract):
			frappe.throw(_("The source document must belong to the selected service contract."))
		return contract
	return operation.service_contract


def _contract(name, *, lock=False):
	return get_regularization_contract_header(name, for_update=lock)


def _period(year, fiscal_month):
	number = get_billing_year_number(year)
	month = MONTH_NAME_TO_NUM.get(fiscal_month)
	return f"{month:02d}-{int(number):04d}" if month and number else None


def get_historical_repriced_service_rates(bill, source_rate) -> list:
	"""Owner query returning previously applied retroactive Service Rates on `bill`, plus `source_rate`."""
	manual_override = frappe.db.sql(
		"""
		SELECT regularization.name
		FROM `tabBilling Regularization Item` item
		JOIN `tabBilling Regularization` regularization ON regularization.name = item.parent
		WHERE item.monthly_bill = %s AND item.result = 'Processed'
		  AND item.docstatus = 1 AND regularization.docstatus = 1
		  AND regularization.mode = 'Billing Adjustment'
		  AND COALESCE(item.replacement_bill, '') = ''
		  AND COALESCE(regularization.service_rate, '') = ''
		LIMIT 1
		""",
		(bill.name,),
	)
	if manual_override:
		raise BillingIssueError(
			"INSUFFICIENT_HISTORICAL_EVIDENCE",
			_("Insufficient Historical Billing Evidence"),
			_("Monthly Bill {0}: {1}").format(
				bill.name,
				_(
					"A previous manual economic adjustment ({0}) requires manual review before applying a retroactive rate."
				).format(manual_override[0][0]),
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
		(bill.name, source_rate.name),
	)
	return [frappe.get_doc("Service Rate", name) for (name,) in rows] + [source_rate]


def _evaluate_regularization_dependencies(
	owner,
	*,
	check_mode: str,
	debt_names,
	monthly_bill: str | None = None,
	lock: bool = False,
) -> list[dict]:
	if not lock:
		from qota.collections.doctype.debt_refinancing.debt_refinancing import regularization_blocker as refinancing
		from qota.collections.doctype.payment_receipt.payment_receipt import regularization_blocker as payments
		from qota.service_management.doctype.service_status_cycle.service_status_cycle import regularization_blocker as operations

		return [
			{"message": msg} for check in (operations, refinancing, payments)
			if (msg := check(debt_names, monthly_bill, check_mode=check_mode))
		]
	seal = ExecutionSeal(
		doctype=DOCTYPE,
		name=monthly_bill or DOCTYPE,
		action=f"regularization_dependencies:{check_mode}",
		version=check_mode,
	)
	owner.run_method(
		"validate_regularization_dependencies",
		seal=seal,
		check_mode=check_mode,
		debt_names=tuple(debt_names or ()),
		monthly_bill=monthly_bill,
		lock=lock,
	)
	_ok, blockers = verify_mandatory_participants(seal, _REGULARIZATION_DEPENDENCY_PARTICIPANTS)
	return blockers


def _period_row(contract, cycle):
	return {
		"service_contract": contract.name, "subscriber": contract.subscriber,
		"billing_year": cycle.fiscal_year, "billing_cycle": cycle.name,
		"fiscal_month": cycle.fiscal_month, "billing_period": _period(cycle.fiscal_year, cycle.fiscal_month),
	}


def _bill_row(contract, bill):
	return {
		"service_contract": contract.name, "subscriber": bill.subscriber or contract.subscriber,
		"monthly_bill": bill.name, "billing_year": bill.fiscal_year, "billing_cycle": bill.billing_cycle,
		"fiscal_month": bill.fiscal_month, "billing_period": _period(bill.fiscal_year, bill.fiscal_month),
	}


def affected_sources(operation, *, lock=False):
	if operation.service_rate:
		rate = get_confirmed_retroactive_rate(operation.service_rate, lock=lock)
		groups = defaultdict(list)
		for row in get_affected_monthly_bills(rate):
			if frappe.has_permission("Service Contract", "read", row["service_contract"]):
				groups[row["service_contract"]].append(row["name"])
		return dict(groups)
	if not operation.service_contract:
		frappe.throw(_("A service contract or confirmed retroactive tariff is required."))
	frappe.has_permission("Service Contract", "read", operation.service_contract, throw=True)
	if operation.mode == PERIOD_EXCLUSION:
		if not operation.first_billing_cycle:
			frappe.throw(_("Select the first Billing Cycle to exclude."))
		return {
			operation.service_contract: get_contiguous_cycle_range(
				operation.first_billing_cycle,
				operation.last_billing_cycle,
				for_update=lock,
			)
		}
	source = operation.debt_ledger_entry if operation.mode == DEBT_WAIVER else operation.monthly_bill
	if not source:
		frappe.throw(_("Select the source document for this regularization."))
	return {operation.service_contract: [source]}


def _overlapping_invoice(contract, cycle, *, lock):
	return find_overlapping_active_bills(
		contract.name, cycle.name, cycle.start_date, cycle.end_date, for_update=lock
	)


def _existing_exclusion(contract, cycle, *, lock):
	exclusions = frappe.db.sql(
		"""
		SELECT regularization.name, item.billing_cycle, item.billing_year AS fiscal_year, item.fiscal_month
		FROM `tabBilling Regularization Item` item
		INNER JOIN `tabBilling Regularization` regularization ON regularization.name = item.parent
		WHERE item.service_contract = %s AND regularization.docstatus = 1
		  AND regularization.mode = 'Period Exclusion'
		  AND item.result = 'Processed'
		""" + (" FOR UPDATE" if lock else ""),
		(contract.name,),
		as_dict=True,
	)
	period = billing_period(
		cycle.start_date, cycle.end_date, cycle=cycle.name, year=cycle.fiscal_year, month=cycle.fiscal_month,
	)
	resolution = ContractPeriodEvidence(
		contract.name, lock=lock, bills=[], exclusions=exclusions
	).classify(period, existing_only=True)
	return resolution["regularization"] if resolution["state"] == EXCLUDED else None


def _exclusion(contract, source, *, lock):
	cycle = frappe.get_doc("Billing Cycle", source, for_update=lock)
	row = _period_row(contract, cycle)
	require_issuable_period(cycle.fiscal_year, cycle.start_date)
	if not is_open_contract(contract):
		if (not contract.end_date or cycle.docstatus != 1 or cycle.start_date > contract.end_date
			or contract.docstatus != 1 or not is_closed_contract(contract.name, lock=lock)):
			_review(_("This period is outside the closed contract."))
		evidence = ContractPeriodEvidence(contract.name, lock=lock, bills=[], exclusions=[])
		state = evidence.classify(billing_period(max(contract.start_date, cycle.start_date),
			min(contract.end_date, cycle.end_date), cycle=cycle.name))
		if state["state"] != "Resolved Without Charge" or has_period_obligation(
			contract.name, cycle.name, row["billing_period"], lock=lock
		):
			_review(_("Billable service or unresolved evidence prevents exclusion."))
		row["details"] = {"no_charge": True, "contract_end": str(contract.end_date)}
	if cycle.docstatus == 2 or cycle.end_date < contract.start_date:
		_review(_("Billing Cycle {0} is not an eligible period of this contract.").format(source))
	if existing := _overlapping_invoice(contract, cycle, lock=lock):
		_review(_("Billing Cycle {0} already has an active invoice or draft {1}.").format(source, existing[0]))
	if existing := _existing_exclusion(contract, cycle, lock=lock):
		_review(_("Billing Cycle {0} is already excluded by {1}.").format(source, existing))
	return row


def _ledger_state(debt, quantum):
	ok, state = get_verified_obligation_ledger_state(debt, quantum)
	if not ok:
		_review(_("Obligation {0} has inconsistent settlement evidence.").format(debt.name))
	return state


def _waiver(operation, contract, source, quantum, *, lock):
	debt = frappe.get_doc("Debt Ledger Entry", source, for_update=lock)
	if not is_obligation_waiver_eligible(debt, service_contract=contract.name):
		_review(_("Obligation {0} is not eligible for a waiver.").format(source))
	amount = to_decimal(operation.waiver_amount, quantum)
	if amount <= 0 or amount > to_decimal(debt.outstanding_amount, quantum):
		_review(_("The waiver amount must be positive and cannot exceed the outstanding balance."))
	return {
		"service_contract": contract.name, "subscriber": contract.subscriber, "source_debt": debt.name,
		"monthly_bill": get_operative_monthly_bill(debt), "billing_cycle": debt.billing_cycle,
		"billing_period": debt.billing_period, "waived_amount": amount, "debt_reduction": amount,
		"due_date": debt.due_date,
		"details": {"ledger": _ledger_state(debt, quantum)},
	}


def _historic_bill_inputs(bill):
	try:
		audit = json.loads(bill.billing_details_json or "{}")
	except (TypeError, ValueError):
		_review(_("Monthly Bill {0} has invalid billing evidence.").format(bill.name))
	if not isinstance(audit, dict) or not bill.subscriber:
		_review(_("Monthly Bill {0} does not identify its historical billing evidence.").format(bill.name))
	return audit


def _historical_payload(bill, quantum):
	audit = _historic_bill_inputs(bill)
	rules = get_historical_discount_rules(bill)
	cycle = get_cycle_transition_metadata(bill.billing_cycle)
	lines, days = evaluate_contract_gross_lines(
		frappe.get_doc("Service Contract", bill.service_contract),
		bill.billing_cycle, getdate(bill.start_date), getdate(bill.end_date),
		bool(cycle and cint(cycle.is_transition_cycle)), cycle.previous_cycle_start_day if cycle else None,
		quantum=quantum,
	)
	if not days:
		_review(_("Monthly Bill {0} has no historical billable days. Use an economic adjustment if appropriate.").format(bill.name))
	if not audit.get("items") and to_decimal(bill.grand_total, quantum):
		_review(_("Monthly Bill {0} does not have historical service detail.").format(bill.name))
	payload = compute_discount_totals(lines, rules, quantum)
	payload["historical_discount_rules"] = rules
	return payload


def _desired_bill(operation, bill, quantum):
	if operation.service_rate:
		rate_doc = frappe.get_doc("Service Rate", operation.service_rate)
		approved_rates = get_historical_repriced_service_rates(bill, rate_doc)
		return calculate_retroactive_bill(rate_doc, bill, approved_rates=approved_rates)
	if operation.mode == BILL_REPLACEMENT or operation.recalculate_bill:
		payload = _historical_payload(bill, quantum)
		nets = project_service_nets(payload, quantum)
		gross = to_decimal(payload["gross_services_total"], quantum)
		net = to_decimal(payload["grand_total"], quantum)
		return {
			"target_amount": net, "target_gross": gross, "target_discount": gross - net,
			"corrected_service_nets": nets, "service_nets_after_general_discounts": True,
			"services": payload["items"], "target_items": payload["items"],
			"discount_rules": payload["historical_discount_rules"], "replacement_payload": payload,
		}
	target = to_decimal(operation.target_amount, quantum)
	if target < 0:
		_review(_("The corrected net amount cannot be negative."))
	services = project_service_nets(bill, quantum)
	corrected = operation.get("corrected_service_amounts")
	if corrected:
		try:
			nets = {name: to_decimal(amount, quantum) for name, amount in json.loads(corrected).items()}
		except (ValueError, TypeError, AttributeError, ArithmeticError):
			_review(_("Corrected service amounts must be a JSON object of service names and currency amounts."))
		if set(nets) != set(services) or any(amount < 0 for amount in nets.values()) or sum(nets.values()) != target:
			_review(_("Corrected service amounts must identify historical services and reconcile to the corrected net amount."))
	elif target == 0:
		nets = dict.fromkeys(services, ZERO)
	elif len(services) == 1:
		nets = {next(iter(services)): target}
	else:
		_review(_("Enter corrected amounts for all historical services so the total and surcharge basis can be verified."))
	return {
		"target_amount": target,
		"corrected_service_nets": nets, "service_nets_after_general_discounts": True,
		"services": [{"contract_service": name, "original_amount": amount, "target_amount": nets.get(name)}
		             for name, amount in sorted(services.items())],
	}


def _replacement_dependencies(bill, debts, quantum, *, lock):
	names = [debt.name for debt in debts]
	if is_billing_year_closed(bill.fiscal_year):
		_review(_("Monthly Bill {0} belongs to a closed Billing Year.").format(bill.name))
	if get_effective_bill_adjustments(bill.name, for_update=lock):
		_review(_("Monthly Bill {0} has an active economic adjustment.").format(bill.name))
	if has_non_advance_settlement_or_reservation(debts, quantum):
		_review(_("Monthly Bill {0} has a settlement or reservation that prevents replacement.").format(bill.name))
	blockers = _evaluate_regularization_dependencies(
		bill, check_mode="bill_replacement",
		debt_names=names,
		monthly_bill=bill.name,
		lock=lock,
	)
	if blockers:
		_review(blockers[0]["message"])
	if has_submitted_bill_surcharges(bill.name):
		_review(_("Monthly Bill {0} has materialized surcharge dependencies.").format(bill.name))
	return [_automatic_advances(debt, quantum, lock=lock) for debt in debts]


def _automatic_advances(debt, quantum, *, lock):
	ok, rows = get_verified_automatic_advance_applications(
		debt.name,
		to_decimal(debt.advance_applied_amount, quantum),
		quantum,
		for_update=lock,
	)
	if not ok:
		_review(_("Obligation {0} has advance applications without reversible original lots.").format(debt.name))
	return rows


def allocate_economic_reduction(reduction, balances, eligible_credit, already_credited):
	"""Settle principal first, then credit eligible liquidated value at most once."""
	debt_reductions = []
	remaining = reduction
	for debt, balance in balances:
		applied = min(remaining, balance)
		if applied > 0:
			debt_reductions.append({"debt": debt, "amount": applied})
			remaining -= applied
	credit = min(remaining, max(ZERO, eligible_credit - already_credited))
	return debt_reductions, credit, remaining - credit


def _adjustment(operation, bill, row, desired, debts, effective, quantum, *, lock):
	current = row["original_amount"] + sum((to_decimal(item.delta, quantum) for item in effective), ZERO)
	target = to_decimal(desired["target_amount"], quantum)
	if min(current, target) < 0:
		_review(_("Monthly Bill {0} has an invalid economic revision.").format(bill.name))
	delta = target - current
	details = row["details"]
	basis = get_effective_surcharge_basis(bill.name, for_update=lock)
	desired_nets = {key: to_decimal(value, quantum) for key, value in details["corrected_service_nets"].items()}
	current_nets = basis["corrected_service_nets"]
	composition_changed = any(
		desired_nets.get(key, ZERO) != current_nets.get(key, ZERO)
		for key in desired_nets.keys() | current_nets.keys()
	)
	details["projection_version"] = basis["version"]
	details["projection_predecessor"] = basis["head_identity"]
	row.update(current_amount=current, delta=delta)
	details.update(chain=[item.name for item in effective], reductions=[], credit=ZERO, late_fee_credit=ZERO)
	still_open, original_due, paid = monthly_adjustment_position(debts, bill.name, quantum)
	if delta > 0:
		row["adjustment_kind"] = "Open Monthly Bill" if still_open else "Independent Charge"
		due_date_value = original_due if still_open else operation.independent_due_date
		row["due_date"] = getdate(due_date_value) if due_date_value else None
		if still_open and not row["due_date"]:
			_review(_("Monthly Bill {0} has no original due date.").format(bill.name))
		row["charge_key"] = fingerprint((bill.service_contract, bill.name))
	elif delta < 0:
		refunded = sum((to_decimal(_details(item).get("credit"), quantum) for item in effective), ZERO)
		balances = [
			(debt.name, to_decimal(debt.outstanding_amount, quantum))
			for debt in debts
		]
		reductions, credit, waived = allocate_economic_reduction(-delta, balances, paid, refunded)
		row["debt_reduction"] = sum((allocation["amount"] for allocation in reductions), ZERO)
		row["available_credit"] = credit
		details.update(reductions=reductions, credit=credit, non_creditable_amount=waived)
		prior_credited = sum(
			(to_decimal(_details(item).get("late_fee_credit", 0), quantum) for item in effective), ZERO
		)
		prior_fees = defaultdict(lambda: ZERO)
		prior_restricted_fees = defaultdict(lambda: ZERO)
		prior_principal = defaultdict(lambda: ZERO)
		for item in effective:
			for debt, component in _details(item).get("fee_allocations", {}).items():
				prior_fees[debt] += to_decimal(component["amount"], quantum)
				prior_restricted_fees[debt] += to_decimal(component["restricted"], quantum)
			for debt, amount in _details(item).get("restricted_principal", {}).items():
				prior_principal[debt] += to_decimal(amount, quantum)
		details["fee_allocations"] = {}
		details["restricted_principal"] = allocate_restricted_credit(debts, credit, prior_principal, quantum)
		fee_credit = calculate_paid_surcharge_credit(
			bill.name, details["corrected_service_nets"], prior_credited, quantum,
			allocations=details["fee_allocations"], prior_by_debt=prior_fees,
			prior_restricted=prior_restricted_fees, lock=lock,
		)
		row["late_fee_credit"] = max(ZERO, to_decimal(fee_credit, quantum))
		details["late_fee_credit"] = row["late_fee_credit"]
	elif not composition_changed:
		row["result"] = NO_DIFFERENCE
	return row


def _prepare_bill(operation, contract, source, quantum, *, lock):
	bill = frappe.get_doc("Monthly Bill", source, for_update=lock)
	if bill.docstatus != 1 or bill.service_contract != contract.name:
		_review(_("Monthly Bill {0} is no longer submitted for this contract.").format(source))
	row = _bill_row(contract, bill)
	audit = _historic_bill_inputs(bill)
	debts = get_monthly_bill_obligations(bill.name, for_update=lock)
	original = [debt for debt in debts if debt.entry_type == "Monthly Fee"]
	original_amount = to_decimal(bill.grand_total, quantum)
	if ((original_amount > 0 and len(original) != 1) or (original_amount == 0 and original)
		or (original and (
			to_decimal(original[0].amount, quantum) != original_amount
			or original[0].service_contract != contract.name
			or (original[0].billing_cycle or None) != (bill.billing_cycle or None)
			or original[0].billing_period != row["billing_period"]
		))):
		_review(_("Monthly Bill {0} and its original obligation are inconsistent.").format(bill.name))
	if any(debt.service_contract != contract.name for debt in debts):
		_review(_("Monthly Bill {0} is related to a different contract's obligation.").format(bill.name))
	original_gross = to_decimal(bill.gross_services_total or original_amount, quantum)
	desired = _desired_bill(operation, bill, quantum)
	target = to_decimal(desired["target_amount"], quantum)
	corrected_nets = desired.get("corrected_service_nets", {})
	if not desired.get("service_nets_after_general_discounts") and desired.get("target_items"):
		corrected_nets = project_service_nets({
			"items": desired["target_items"],
			"general_pct_discount_amount": desired.get("general_pct_discount_amount"),
			"general_fixed_discount_amount": desired.get("general_fixed_discount_amount"),
		}, quantum)
	row.update(
		source_debt=original[0].name if original else None, original_gross=original_gross,
		original_amount=original_amount, original_discount=original_gross - original_amount,
		target_amount=target, target_discount=desired.get("target_discount"), target_gross=desired.get("target_gross"),
		details={
			"historical_bill": fingerprint(audit),
			"historical_discount_rules": audit.get("historical_discount_rules") or audit.get("selected_rules"),
			"services": desired.get("services"), "corrected_service_nets": corrected_nets,
			"ledger": {debt.name: _ledger_state(debt, quantum) for debt in debts},
		},
	)
	if operation.mode == BILL_REPLACEMENT:
		row["details"]["advance_applications"] = _replacement_dependencies(bill, debts, quantum, lock=lock)
		row["details"]["replacement_payload"] = desired["replacement_payload"]
		row.update(current_amount=original_amount, delta=target - original_amount)
		return row
	return _adjustment(
		operation, bill, row, desired, debts, get_effective_bill_adjustments(bill.name, for_update=lock), quantum,
		lock=lock,
	)


def prepare_contract(operation, contract_name, sources, *, lock=False):
	"""Return a deterministic plan for a contract, or reviewable exclusion rows for its sources."""
	contract = _contract(contract_name, lock=lock)
	quantum, _precision = get_currency_quantum()
	if not is_open_contract(contract) and not (operation.mode == PERIOD_EXCLUSION and is_closed_contract(contract.name, lock=lock)):
		return _excluded_rows(
			operation, contract_name, sources, CLOSED_CONTRACT,
			_("The service contract is closed, cancelled, or not submitted."),
		)
	plans = []
	try:
		for source in sources:
			if operation.mode == PERIOD_EXCLUSION:
				row = _exclusion(contract, source, lock=lock)
			elif operation.mode == DEBT_WAIVER:
				row = _waiver(operation, contract, source, quantum, lock=lock)
			else:
				row = _prepare_bill(operation, contract, source, quantum, lock=lock)
			row.setdefault("result", "Ready")
			row["details"] = as_json(row.get("details") or {})
			row["fingerprint"] = fingerprint(row)
			plans.append(row)
	except (RegularizationReviewRequired, BillingIssueError, frappe.DoesNotExistError, frappe.ValidationError) as exc:
		if not operation.service_rate and lock:
			frappe.throw(str(exc))
		return _excluded_rows(operation, contract_name, sources, HISTORICAL_INCONSISTENCY, str(exc))
	return plans


def _excluded_rows(operation, contract_name, sources, result, reason):
	rows = []
	for source in sources:
		row = {"service_contract": contract_name, "result": result, "result_message": reason}
		if operation.mode == PERIOD_EXCLUSION:
			row["billing_cycle"] = source
		elif operation.mode == DEBT_WAIVER:
			row["source_debt"] = source
		else:
			row["monthly_bill"] = source
		row["fingerprint"] = fingerprint(row)
		rows.append(row)
	return rows


def sources_for_items(operation, rows):
	field = {
		PERIOD_EXCLUSION: "billing_cycle",
		DEBT_WAIVER: "source_debt",
		BILL_REPLACEMENT: "monthly_bill",
		BILLING_ADJUSTMENT: "monthly_bill",
	}[operation.mode]
	return [row.get(field) for row in rows]


def _trigger(operation):
	return {"doctype": DOCTYPE, "name": operation.name, "actor": operation.authorized_by}


def _apply_reduction(operation, amount, debt, *, waived=False):
	return apply_dle_settlement(
		debt, waived_delta=amount if waived else ZERO, adjustment_delta=ZERO if waived else amount,
		allow_reserved_regularization=True, trigger=_trigger(operation),
	)


def _record_credit(operation, row, amount, movement_type, *, restricted_cap: Decimal | None = None, quantum: Decimal | None = None):
	if not amount:
		return None
	if restricted_cap is not None and restricted_cap > 0 and quantum is not None:
		zero = Decimal("0").quantize(quantum)
		amt_dec = to_decimal(amount, quantum)
		rest_amt = min(amt_dec, to_decimal(restricted_cap, quantum)).quantize(quantum)
		free_amt = (amt_dec - rest_amt).quantize(quantum)
		created = []
		if rest_amt >= quantum:
			created.append(
				record_available_credit(
					row.service_contract, rest_amt, movement_type, DOCTYPE, operation.name,
					origin_item=row.name, reason=operation.reason, cash_refund_prohibited=1,
				).name
			)
		if free_amt >= quantum:
			created.append(
				record_available_credit(
					row.service_contract, free_amt, movement_type, DOCTYPE, operation.name,
					origin_item=row.name, reason=operation.reason, cash_refund_prohibited=0,
				).name
			)
		return created[0] if len(created) == 1 else (created if created else None)
	entry = record_available_credit(
		row.service_contract, amount, movement_type, DOCTYPE, operation.name,
		origin_item=row.name, reason=operation.reason,
	)
	return entry.name


def _post_charge(operation, row, quantum, covered_services: list[str] | None = None):
	if not row.due_date:
		frappe.throw(_("Set a due date for independent regularization charges before authorizing."))
	period_parts = (row.billing_period or "").split("-")
	is_independent = cint(row.adjustment_kind == "Independent Charge")
	return make_debt_ledger_entry(
		row.service_contract, "Regularization Adjustment",
		to_decimal(row.delta, quantum),
		ref_dt=DOCTYPE, ref_dn=operation.name, description=_("Billing Adjustment {0}").format(operation.name),
		fiscal_month=int(period_parts[0]) if len(period_parts) == 2 else None,
		fiscal_year=int(period_parts[1]) if len(period_parts) == 2 else None,
		reference_date=local_today(), due_date=getdate(row.due_date),
		billing_cycle=row.billing_cycle or None,
		monthly_bill=row.monthly_bill,
		is_independent_charge=is_independent,
		regularization_charge_key=row.charge_key,
		covered_services=covered_services,
	).name


def _stamp_item(operation, row, references=None, **values):
	stamp = local_now()
	operation._persist_child_fields(row, {
		"result": PROCESSED, "result_message": None, "executed_at": stamp,
		"execution_references": as_json(references or {}), **values,
	})
	return stamp


def _original_bill_payload(bill):
	audit = _historic_bill_inputs(bill)
	meta = frappe.get_meta("Monthly Bill Item")
	fields = {field.fieldname for field in meta.fields}
	payload = {
		key: bill.get(key) for key in (
			"gross_services_total", "service_discounts_total", "net_services_subtotal", "general_eligible_base",
			"general_pct_discount_amount", "general_fixed_discount_amount", "grand_total",
		)
	}
	payload["items"] = [
		{
			**{field: row.get(field) for field in sorted(fields)},
			"meter_readings": audit.get("meter_readings_by_service", {}).get(row.contract_service, []),
		}
		for row in bill.items if not row.installment_debt
	]
	payload["selected_rules"] = audit.get("selected_rules") or []
	return payload


def _annul_bill(operation, bill, quantum, *, reason):
	debts = get_monthly_bill_obligations(bill.name, for_update=True)
	try:
		_replacement_dependencies(bill, debts, quantum, lock=True)
	except RegularizationReviewRequired as exc:
		frappe.throw(str(exc))
	reversals = []
	for debt in debts:
		if to_decimal(debt.advance_applied_amount, quantum) > 0:
			reversals.extend(reverse_advance_movements_for_reference(
				"Debt Ledger Entry", debt.name, actor_user=frappe.session.user, reason=reason,
			))
			apply_dle_settlement(
				debt.name, advance_delta=-to_decimal(debt.advance_applied_amount, quantum), trigger=_trigger(operation),
			)
		with authorized_execution_plan(operation, issuer=BillingRegularization._execution_issuer, operation="void_obligation", action="void", payload=(debt.name, None)):
			void_unsettled_debt_for_regularization(
				debt.name, owner=operation, regularization_name=operation.name, void_reason=reason,
			)
	bill.ignore_linked_doctypes = (DOCTYPE, ITEM, "Debt Ledger Entry", "Advance Ledger Entry")
	bill.flags.ignore_permissions = True
	bill.flags.from_billing_regularization = True
	bill.cancel()
	return reversals


def _issue_replacement(bill, payload):
	replacement = frappe.get_doc({
		"doctype": "Monthly Bill", "service_contract": bill.service_contract,
		"billing_cycle": bill.billing_cycle, "fiscal_year": bill.fiscal_year, "fiscal_month": bill.fiscal_month,
		"start_date": bill.start_date, "end_date": bill.end_date, "posting_date": local_today(),
		"amended_from": bill.name,
	})
	replacement.flags._precomputed_payload = payload
	replacement.flags.ignore_permissions = True
	replacement.insert(ignore_permissions=True)
	replacement.submit()
	return replacement.name


def _execute_contract(operation, rows):
	"""Post one authorized contract while holding its Service Contract lock."""
	quantum, _precision = get_currency_quantum()
	if operation.mode == PERIOD_EXCLUSION:
		for row in rows:
			_stamp_item(operation, row)
		return
	if operation.mode == DEBT_WAIVER:
		row = rows[0]
		debt = _apply_reduction(operation, to_decimal(row.waived_amount, quantum), row.source_debt, waived=True)
		_stamp_item(operation, row, {"ledger_after": {debt.name: _ledger_state(debt, quantum)}})
		return
	if operation.mode == BILL_REPLACEMENT:
		row = rows[0]
		bill = frappe.get_doc("Monthly Bill", row.monthly_bill, for_update=True)
		reversals = _annul_bill(operation, bill, quantum, reason=operation.reason)
		new_bill = _issue_replacement(bill, _details(row)["replacement_payload"])
		_stamp_item(operation, row, {"advance_reversals": reversals}, replacement_bill=new_bill)
		return

	for row in rows:
		if row.result == NO_DIFFERENCE:
			continue
		details = _details(row)
		corrected_nets = details.get("corrected_service_nets") or {}
		stamp = local_now()
		projection_version = None
		if row.monthly_bill:
			projection = apply_effective_regularization_projection(
				row.monthly_bill,
				regularization_name=operation.name,
				item_name=row.name,
				executed_at=stamp,
				target_amount=row.target_amount,
				corrected_service_nets=corrected_nets,
				expected_version=details["projection_version"],
				expected_predecessor=details["projection_predecessor"],
			)
			projection_version = projection["version"]
		covered_services = sorted(str(k) for k in corrected_nets.keys() if k) or None
		adjustment_debt = _post_charge(operation, row, quantum, covered_services=covered_services) if row.charge_key else None
		after = {}
		for allocation in details.get("reductions", []):
			debt = _apply_reduction(
				operation, to_decimal(allocation["amount"], quantum), allocation["debt"],
			)
			after[debt.name] = _ledger_state(debt, quantum)
		restricted_budget = sum((
			to_decimal(value, quantum) for value in details.get("restricted_principal", {}).values()
		), ZERO)
		avail_credit_amt = to_decimal(row.available_credit, quantum)
		credit = _record_credit(
			operation, row, avail_credit_amt, "Billing Regularization Credit",
			restricted_cap=restricted_budget, quantum=quantum,
		)
		remaining_restricted = sum((
			to_decimal(component["restricted"], quantum)
			for component in details.get("fee_allocations", {}).values()
		), ZERO)
		fee = _record_credit(
			operation, row, to_decimal(row.late_fee_credit, quantum), "Late Fee Credit",
			restricted_cap=remaining_restricted, quantum=quantum,
		)
		_stamp_item(
			operation, row, {
				"ledger_after": after,
				"available_credit": credit, "late_fee_credit": fee,
				"projection_version": projection_version,
			},
			adjustment_debt=adjustment_debt,
		)
	for bill in sorted({row.monthly_bill for row in rows if row.monthly_bill}):
		sync_monthly_bill_payment_status(bill)


def _reverse_operation(operation, rows):
	"""Cancel accounted effects in one transaction after checking subsequent dependencies."""
	quantum, _precision = get_currency_quantum()
	grouped = defaultdict(list)
	references = {}
	for row in rows:
		if row.result == PROCESSED:
			grouped[row.service_contract].append(row)
	for name in sorted(grouped):
		contract = _contract(name, lock=True)
		if not is_open_contract(contract) and operation.mode != PERIOD_EXCLUSION:
			frappe.throw(_("Reversal requires an open service contract ({0}).").format(name))
	for name, items in grouped.items():
		if operation.mode == PERIOD_EXCLUSION:
			references[name] = {"billing_cycles": [row.billing_cycle for row in items]}
			continue
		if operation.mode == BILL_REPLACEMENT:
			row = items[0]
			active = frappe.get_doc("Monthly Bill", row.replacement_bill, for_update=True)
			original = frappe.get_doc("Monthly Bill", row.monthly_bill, for_update=True)
			references[name] = {
				"advance_reversals": _annul_bill(operation, active, quantum, reason=operation.reversal_reason),
				"restored_bill": _issue_replacement(active, _original_bill_payload(original)),
			}
			continue
		group_refs = {}
		ledger_after = {}
		charges = set()
		for row in items:
			if operation.mode == BILLING_ADJUSTMENT:
				history = get_effective_bill_adjustments(row.monthly_bill, for_update=True)
				if any(item.regularization != operation.name and item.executed_at >= row.executed_at for item in history):
					frappe.throw(_("Monthly Bill {0} has a subsequent adjustment that prevents reversal.").format(row.monthly_bill))
			effects = json.loads(row.execution_references or "{}")
			ledger_after.update(effects.get("ledger_after") or {})
			if row.adjustment_debt:
				charges.add(row.adjustment_debt)
		debt_names = set(ledger_after) | charges
		blockers = _evaluate_regularization_dependencies(
			operation, check_mode="reversal",
			debt_names=debt_names,
			lock=True,
		)
		if blockers:
			frappe.throw(blockers[0]["message"])
		for name_, state in sorted(ledger_after.items()):
			debt = frappe.get_doc("Debt Ledger Entry", name_, for_update=True)
			if debt.docstatus == 2 or fingerprint(_ledger_state(debt, quantum)) != fingerprint(state):
				frappe.throw(_("Obligation {0} changed after this regularization.").format(name_))
		for charge in sorted(charges):
			with authorized_execution_plan(operation, issuer=BillingRegularization._execution_issuer, operation="void_obligation", action="void", payload=(charge, None)):
				void_unsettled_debt_for_regularization(
					charge, owner=operation, regularization_name=operation.name, void_reason=operation.reversal_reason,
				)
		for row in reversed(items):
			if row.waived_amount:
				_apply_reduction(
					operation, -to_decimal(row.waived_amount, quantum), row.source_debt, waived=True,
				)
			for allocation in reversed(_details(row).get("reductions", [])):
				_apply_reduction(
					operation, -to_decimal(allocation["amount"], quantum), allocation["debt"],
				)
			projection_version = (frappe.parse_json(row.execution_references or "{}")).get("projection_version")
			if operation.mode == BILLING_ADJUSTMENT and row.monthly_bill and projection_version is not None:
				revert_effective_regularization_projection(
					row.monthly_bill,
					regularization_name=operation.name,
					item_name=row.name,
					expected_entry_version=projection_version,
				)
			if row.monthly_bill:
				sync_monthly_bill_payment_status(row.monthly_bill)
		group_refs["voided_charges"] = sorted(charges)
		references[name] = group_refs
	references["credit_reversals"] = reverse_advance_movements_for_reference(
		DOCTYPE, operation.name, actor_user=frappe.session.user, reason=operation.reversal_reason,
	)
	return references


def validate_bill_cancellation(bill, method=None):
	"""Preserve adjusted invoices and operational source evidence on native cancellation."""
	if bill.flags.from_billing_regularization or not frappe.db.exists("DocType", DOCTYPE):
		return
	quantum, _precision = get_currency_quantum()
	frappe.db.get_value("Service Contract", bill.service_contract, "name", for_update=True)
	try:
		_replacement_dependencies(
			bill, get_monthly_bill_obligations(bill.name, for_update=True), quantum, lock=True,
		)
	except RegularizationReviewRequired as exc:
		frappe.throw(str(exc))
	if frappe.db.exists(
		ITEM, {"replacement_bill": bill.name, "result": PROCESSED, "docstatus": 1},
	):
		frappe.throw(_("Reverse the billing regularization before cancelling this replacement."))


def validate_receipt_reversal(debt_names):
	"""Guard a receipt against reversal when its settlement supported a subsequent credit."""
	if not debt_names or not frappe.db.exists("DocType", DOCTYPE):
		return
	entries = frappe.get_all(
		"Debt Ledger Entry", filters={"name": ["in", sorted(set(debt_names))]},
		fields=["name", "entry_type", "reference_doctype", "reference_name", "monthly_bill", "is_independent_charge"],
	)
	bills = {get_operative_monthly_bill(row) for row in entries}
	for row in entries:
		if row.reference_doctype == DOCTYPE:
			if row.monthly_bill:
				bills.add(row.monthly_bill)
			else:
				bills.update(frappe.get_all(ITEM, filters={
					"adjustment_debt": row.name, "result": PROCESSED,
				}, pluck="monthly_bill"))
		elif row.reference_doctype == "Service Charge":
			bills.add(get_source_monthly_bill_for_charge(row.reference_name))
	for bill in sorted(bill for bill in bills if bill):
		if any(
			row.available_credit or row.late_fee_credit
			for row in get_effective_bill_adjustments(bill, for_update=True)
		):
			frappe.throw(_("Monthly Bill {0} has a credit dependent on its settlement.").format(bill))


def _role_for_mode(mode):
	return "Collections Manager" if mode == DEBT_WAIVER else "Billing Manager"


def _can_use_mode(mode):
	roles = set(frappe.get_roles())
	return frappe.session.user == "Administrator" or bool(roles.intersection(("System Manager", _role_for_mode(mode))))


def _check_role(mode):
	if not _can_use_mode(mode):
		frappe.throw(
			_("This regularization mode requires the {0} role.").format(_(_role_for_mode(mode))),
			frappe.PermissionError,
		)


@frappe.whitelist(methods=["GET"])
def get_contract_regularization_actions(service_contract: str) -> list[str]:
	frappe.has_permission("Service Contract", "read", doc=service_contract, throw=True)
	if not frappe.has_permission(DOCTYPE, "create"):
		return []
	return [mode for mode in (PERIOD_EXCLUSION, DEBT_WAIVER) if _can_use_mode(mode)]


def _request(operation):
	"""Use the same review inputs for a stored draft and a Desk JSON submission."""
	request = {field: operation.get(field) or None for field in REQUEST_FIELDS}
	request["recalculate_bill"] = cint(request["recalculate_bill"])
	if request["independent_due_date"]:
		request["independent_due_date"] = getdate(request["independent_due_date"]).isoformat()
	if request["target_amount"] is not None or request["waiver_amount"] is not None:
		quantum, _precision = get_currency_quantum()
		for field in ("target_amount", "waiver_amount"):
			if request[field] is not None:
				request[field] = str(to_decimal(request[field], quantum))
	return request


def _queue(name):
	frappe.enqueue(
		"qota.billing.doctype.billing_regularization.billing_regularization.execute_regularization",
		name=name, queue="long", timeout=3600, enqueue_after_commit=True,
	)


def _lock_exclusion_cycles(cycle_names):
	lock_billing_cycles(cycle_names)


class BillingRegularization(DocumentWithProtectedChildren):
	_execution_issuer = object()

	def check_if_latest(self):
		lock_calendar()
		return super().check_if_latest()

	def load_doc_before_save(self, *, raise_exception: bool = False):
		if self.docstatus == 1 and self.service_contract and not self.service_rate:
			if self.mode == PERIOD_EXCLUSION:
				_lock_exclusion_cycles(frappe.get_all(ITEM, filters={"parent": self.name}, pluck="billing_cycle"))
			frappe.db.get_value("Service Contract", self.service_contract, "name", for_update=True)
		return super().load_doc_before_save(raise_exception=raise_exception)

	def validate(self):
		validate_child_row_provenance(self, 'items', 'Billing Regularization Item', frozen=self.docstatus in (1, 2))
		_check_role(self.mode)
		self.service_contract = get_source_contract(self)
		self.reason = (self.reason or "").strip()
		self.evidence = (self.evidence or "").strip()
		if not self.reason or not self.evidence:
			frappe.throw(_("A reason and supporting evidence are required for billing regularization."))
		if self.is_new():
			self.set("items", [])
			self.preview_fingerprint = None
			self.status = "Draft"
			self.authorized_by = self.authorized_at = self.executed_at = None
			self.reversal_reason = self.reversed_by = self.reversed_at = self.reversal_references = None
			return
		previous = self.get_doc_before_save()
		if not previous or previous.docstatus != 0:
			return
		if (previous.service_rate or None) != (self.service_rate or None):
			frappe.throw(_("The source rate cannot be changed after creating a tariff regularization."))
		if not self.flags.preparing_regularization:
			self.set("items", [row.as_dict() for row in previous.items])
			self.preview_fingerprint = previous.preview_fingerprint if _request(previous) == _request(self) else None
			if not self.preview_fingerprint:
				self.set("items", [])
		self.status = "Draft"
		self.authorized_by = self.authorized_at = self.executed_at = None
		self.reversal_reason = self.reversed_by = self.reversed_at = self.reversal_references = None

	@frappe.whitelist(methods=["POST"])
	def prepare_preview(self):
		doc = frappe.get_doc(DOCTYPE, self.name, for_update=True)
		doc.check_permission("write")
		_check_role(doc.mode)
		if doc.docstatus != 0:
			frappe.throw(_("Prepare the preview on a draft billing regularization."))
		sources = affected_sources(doc)
		if not sources:
			frappe.throw(_("No submitted monthly bills are affected by this tariff."))
		doc.set("items", [])
		for contract, names in sorted(sources.items()):
			for row in prepare_contract(doc, contract, names):
				doc.append("items", row)
		doc.preview_fingerprint = fingerprint(_request(doc))
		doc.flags.preparing_regularization = True
		doc.save()
		return dict(items=len(doc.items), ready=sum(row.result == "Ready" for row in doc.items))

	def before_submit(self):
		_check_role(self.mode)
		if not self.preview_fingerprint or self.preview_fingerprint != fingerprint(_request(self)) or not self.items:
			frappe.throw(_("Prepare and review a current preview before authorizing billing regularization."))
		if any(row.adjustment_kind == "Independent Charge" and not row.due_date for row in self.items):
			frappe.throw(_("Set a due date for independent regularization charges before authorizing."))
		if not self.service_rate:
			_apply_locked_plan(self, self.items)
		self.authorized_by = frappe.session.user
		self.authorized_at = local_now()
		self.status = "Queued" if self.service_rate else "Executed"

	def on_submit(self):
		if self.service_rate:
			_queue(self.name)
			return
		_execute_contract(self, self.items)
		self.db_set("executed_at", local_now(), update_modified=False)

	def before_update_after_submit(self):
		validate_child_row_provenance(self, 'items', 'Billing Regularization Item', frozen=self.docstatus in (1, 2))
		frappe.throw(_("An authorized billing regularization is immutable. Create a new authorization for revised terms."))

	@frappe.whitelist(methods=["POST"])
	def retry_execution(self):
		doc = frappe.get_doc(DOCTYPE, self.name, for_update=True)
		doc.check_permission("submit")
		_check_role(doc.mode)
		if doc.docstatus != 1 or not doc.service_rate:
			frappe.throw(_("Only an authorized tariff regularization may be retried."))
		if not any(row.result in RETRYABLE for row in doc.items):
			frappe.throw(_("There are no pending or technically failed contracts to retry."))
		doc.db_set("status", "Queued", update_modified=False)
		_queue(doc.name)

	@frappe.whitelist(methods=["POST"])
	def reverse(self, reason):
		doc = frappe.get_doc(DOCTYPE, self.name)
		doc.check_permission("cancel")
		_check_role(doc.mode)
		if doc.docstatus == 2:
			return doc.name
		if doc.docstatus != 1 or not str(reason or "").strip():
			frappe.throw(_("A submitted regularization and a reversal reason are required."))
		lock_calendar()
		if doc.mode in (PERIOD_EXCLUSION, BILL_REPLACEMENT):
			for row in doc.items:
				if is_billing_year_closed(row.billing_year):
					frappe.throw(_("Billing Year {0} is closed.").format(row.billing_year))
		for contract in sorted({row.service_contract for row in doc.items}):
			frappe.db.get_value("Service Contract", contract, "name", for_update=True)
		doc = frappe.get_doc(DOCTYPE, self.name, for_update=True)
		if doc.docstatus == 2:
			return doc.name
		doc.reversal_reason = str(reason).strip()
		from qota.common.transactions import isolated_savepoint

		with isolated_savepoint("reverse_regularization"):
			doc._reversing = self._execution_issuer
			try:
				doc.cancel()
			finally:
				doc._reversing = None
		return doc.name

	def before_cancel(self):
		_check_role(self.mode)
		if getattr(self, "_reversing", None) is not self._execution_issuer:
			frappe.throw(_("Use Reverse Regularization and enter a reason."))
		if self.status == "Queued":
			frappe.throw(_("Wait for the background execution to finish before reversing the regularization."))
		self.reversal_references = as_json(_reverse_operation(self, self.items))
		self.reversed_by = frappe.session.user
		self.reversed_at = local_now()
		self.status = "Reversed"
		for row in self.items:
			if row.result == PROCESSED:
				row.result = "Reversed"
		self.ignore_linked_doctypes = ("Debt Ledger Entry", "Advance Ledger Entry")

	def on_trash(self):
		if self.docstatus != 0:
			frappe.throw(_("Authorized billing regularizations must be retained for audit."))

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)


def create_rate_regularization(service_rate):
	"""Open the draft requested by the confirmed retroactive rate, without financial effects."""
	existing = frappe.db.get_value(DOCTYPE, {"service_rate": service_rate, "docstatus": ["!=", 2]}, "name")
	if existing:
		return existing
	doc = frappe.get_doc({
		"doctype": DOCTYPE,
		"mode": BILLING_ADJUSTMENT,
		"service_rate": service_rate,
		"reason": _("Confirmed retroactive tariff"),
		"evidence": _("Service Rate {0}").format(service_rate),
	})
	doc.insert()
	return doc.name


def on_service_rate_submit(doc, method=None):
	if doc.retroactive_confirmed:
		create_rate_regularization(doc.name)


def _apply_locked_plan(operation, rows):
	"""Reject execution if persisted evidence and recalculation differ under the contract lock."""
	contract = rows[0].service_contract
	if operation.service_rate:
		frappe.has_permission("Service Rate", "read", operation.service_rate, throw=True)
	frappe.has_permission("Service Contract", "read", contract, throw=True)
	current = prepare_contract(operation, contract, sources_for_items(operation, rows), lock=True)
	if current and current[0]["result"] == CLOSED_CONTRACT:
		if operation.service_rate:
			return CLOSED_CONTRACT, current[0]["result_message"]
		frappe.throw(current[0]["result_message"])
	if current and current[0]["result"] == HISTORICAL_INCONSISTENCY:
		if operation.service_rate:
			return STALE_PREVIEW, current[0]["result_message"]
		frappe.throw(current[0]["result_message"])
	if [row.fingerprint for row in rows] != [row["fingerprint"] for row in current]:
		message = _("The financial or historical evidence changed after preview. Prepare a new authorization.")
		if operation.service_rate:
			return STALE_PREVIEW, message
		frappe.throw(message)
	return None


def execute_regularization_contract(name, contract):
	"""Apply one authorized contract without committing its caller's transaction."""
	frappe.db.get_value("Service Contract", contract, "name", for_update=True)
	operation = frappe.get_doc(DOCTYPE, name, for_update=True)
	operation.check_permission("submit")
	_check_role(operation.mode)
	if operation.docstatus != 1 or not operation.service_rate:
		return
	rows = [row for row in operation.items if row.service_contract == contract]
	if not any(row.result in RETRYABLE for row in rows):
		return [row.result for row in rows]
	rows = [row for row in rows if row.result in (*RETRYABLE, NO_DIFFERENCE)]
	stale = _apply_locked_plan(operation, rows)
	if stale:
		for row in rows:
			operation._persist_child_fields(row, {"result": stale[0], "result_message": stale[1]})
	else:
		_execute_contract(operation, rows)
	return [row.result for row in rows]


def execute_regularization(name):
	"""Process authorized contracts independently and retain failures for safe retries."""
	operation = frappe.get_doc(DOCTYPE, name)
	operation.check_permission("submit")
	_check_role(operation.mode)
	if operation.docstatus != 1 or not operation.service_rate:
		return
	contracts = sorted({row.service_contract for row in operation.items if row.result in RETRYABLE})
	for contract in contracts:
		try:
			with isolated_savepoint("billing_regularization_contract"):
				execute_regularization_contract(name, contract)
		except Exception:
			frappe.logger("qota.billing").exception(
				"Billing regularization %s failed while processing contract %s", name, contract,
			)
			operation = frappe.get_doc(DOCTYPE, name, for_update=True)
			for row in operation.items:
				if row.service_contract == contract and row.result in RETRYABLE:
					operation._persist_child_fields(row, {
						"result": "Technical Error",
						"result_message": _("Execution failed. Retry this contract after resolving the error."),
					})
		frappe.db.commit()
	operation = frappe.get_doc(DOCTYPE, name, for_update=True)
	if operation.docstatus != 1:
		return
	results = {row.result for row in operation.items}
	success = {PROCESSED, NO_DIFFERENCE}
	status = "Executed" if results <= success else ("Partially Executed" if results & success else "Requires Review")
	operation.db_set({"status": status, "executed_at": local_now()}, update_modified=False)


@frappe.whitelist(methods=["POST"])
def contextual_actions(doctype, name):
	"""Offer only the modes the current user may prepare on this source."""
	source = frappe.get_doc(doctype, name) if doctype in ("Monthly Bill", "Debt Ledger Entry") else None
	if not source or not source.has_permission("read") or not frappe.has_permission(DOCTYPE, "create"):
		return []
	if not is_open_contract(get_regularization_contract_header(source.service_contract)):
		return []
	roles = set(frappe.get_roles())
	manager = "System Manager" in roles or frappe.session.user == "Administrator"
	if doctype == "Debt Ledger Entry":
		if manager or "Collections Manager" in roles:
			if is_obligation_waiver_eligible(source, require_positive_balance=True):
				return [DEBT_WAIVER]
		return []
	if source.docstatus != 1 or not (manager or "Billing Manager" in roles):
		return []
	replacement = False
	try:
		quantum, _precision = get_currency_quantum()
		_replacement_dependencies(source, get_monthly_bill_obligations(name), quantum, lock=False)
		replacement = True
	except RegularizationReviewRequired:
		pass
	return [BILL_REPLACEMENT, BILLING_ADJUSTMENT] if replacement else [BILLING_ADJUSTMENT]


def get_processed_regularization_reductions(contract_name: str, quantum: Decimal) -> list[dict]:
	"""Return processed Debt Waiver and Billing Adjustment reduction entries for one Service Contract."""
	if not contract_name:
		return []
	zero = Decimal("0").quantize(quantum)
	out: list[dict] = []
	for item in frappe.db.sql(
		"""
		SELECT item.parent, item.executed_at, item.billing_period, item.source_debt,
		       item.waived_amount, item.details, operation.mode
		FROM `tabBilling Regularization Item` item
		JOIN `tabBilling Regularization` operation ON operation.name = item.parent
		WHERE item.service_contract = %s
		  AND operation.docstatus = 1
		  AND item.result = 'Processed'
		  AND operation.mode IN ('Debt Waiver', 'Billing Adjustment')
		ORDER BY item.executed_at, item.name
		""",
		(contract_name,),
		as_dict=True,
	):
		waiver = item.mode == DEBT_WAIVER
		portions = (
			[{"debt": item.source_debt, "amount": item.waived_amount}]
			if waiver
			else json.loads(item.details or "{}").get("reductions", [])
		)
		for portion in portions:
			amount = to_decimal(portion.get("amount"), quantum)
			if amount <= zero:
				continue
			out.append(
				{
					"parent": item.parent,
					"mode": item.mode,
					"is_waiver": waiver,
					"executed_at": item.executed_at,
					"billing_period": item.billing_period,
					"debt": portion.get("debt"),
					"amount": amount,
				}
			)
	return out


def get_regularization_report_rows(filters: dict, child_fields: list[str]) -> list[dict]:
	"""Return permission-scoped Billing Regularization report rows in bounded O(1) queries."""
	filters = frappe._dict(filters or {})
	parent_filters = {"docstatus": ["in", [1, 2]]}
	for field in ("mode", "service_rate"):
		if filters.get(field):
			parent_filters[field] = filters[field]
	if limits := [filters.get("from_date"), filters.get("to_date")]:
		if all(limits):
			parent_filters["authorized_at"] = ["between", [limits[0], f"{limits[1]} 23:59:59"]]
		elif limits[0]:
			parent_filters["authorized_at"] = [">=", limits[0]]
		elif limits[1]:
			parent_filters["authorized_at"] = ["<=", f"{limits[1]} 23:59:59"]

	parents = frappe.get_list(
		DOCTYPE,
		filters=parent_filters,
		fields=["name", "mode", "authorized_by", "reversed_at"],
		limit_page_length=0,
	)
	if not parents:
		return []
	index = {row.name: row for row in parents}
	child_filters = {"parenttype": DOCTYPE, "parent": ["in", sorted(index)]}
	for field in ("service_contract", "result", "adjustment_debt"):
		if filters.get(field):
			child_filters[field] = filters[field]
	rows = frappe.get_all(
		ITEM,
		filters=child_filters,
		fields=["parent", *child_fields],
		order_by="parent desc, idx asc",
	)
	contract_names = sorted({row.service_contract for row in rows if row.service_contract})
	if not contract_names:
		return []
	visible = set(
		frappe.get_list(
			"Service Contract",
			filters={"name": ["in", contract_names]},
			pluck="name",
			limit_page_length=0,
		)
	)
	result = []
	for row in rows:
		if row.service_contract not in visible:
			continue
		parent = index[row.parent]
		row.update(
			regularization=parent.name,
			mode=_(parent.mode),
			result=_(row.result),
			authorized_by=parent.authorized_by,
			reversed_at=parent.reversed_at,
		)
		result.append(row)
	return result


def _read_regularization_children(parents, fields, **kwargs):
	meta = frappe.get_meta(DOCTYPE)
	if meta.get_field("items").permlevel not in meta.get_permlevel_access("read"):
		return None
	if not can_read_fields(ITEM, (*fields, *kwargs), parent_doctype=DOCTYPE):
		return None
	if not parents:
		return []
	return frappe.get_list(
		ITEM,
		parent_doctype=DOCTYPE,
		fields=["parent", *fields],
		filters={"parenttype": DOCTYPE, "parentfield": "items", "parent": ["in", list(parents)], **kwargs},
		order_by=None,
		limit_page_length=0,
	)


def get_visible_period_exclusions(contracts) -> list | None:
	"""Owner permission-scoped Period Exclusion projection for Billing Home continuity."""
	if not contracts:
		return []
	item_fields = ("service_contract", "billing_cycle", "billing_year", "fiscal_month", "result")
	if not can_read_fields(DOCTYPE, ("mode", "docstatus")) or not can_read_fields(
		ITEM, item_fields, parent_doctype=DOCTYPE
	):
		return None
	parents = frappe.get_list(
		DOCTYPE,
		filters={"docstatus": 1, "mode": PERIOD_EXCLUSION},
		pluck="name",
		order_by=None,
		limit_page_length=0,
	)
	children = _read_regularization_children(
		parents,
		item_fields,
		service_contract=["in", list(contracts)],
		result=PROCESSED,
	)
	regularization = frappe.qb.DocType(DOCTYPE)
	item = frappe.qb.DocType(ITEM)
	total = (
		frappe.qb.from_(item)
		.join(regularization)
		.on(item.parent == regularization.name)
		.select(Count(item.name))
		.where(regularization.docstatus == 1)
		.where(regularization.mode == PERIOD_EXCLUSION)
		.where(item.parenttype == DOCTYPE)
		.where(item.parentfield == "items")
		.where(item.service_contract.isin(list(contracts)))
		.where(item.result == PROCESSED)
	).run()[0][0]
	if children is None or len(children) != total:
		return None
	return [
		frappe._dict(
			name=row.parent,
			service_contract=row.service_contract,
			billing_cycle=row.billing_cycle,
			fiscal_year=row.billing_year,
			fiscal_month=row.fiscal_month,
		)
		for row in children
	]


def get_visible_cycle_regularization_metrics(cycle) -> dict:
	"""Owner permission-scoped Billing Regularization metrics for a Billing Cycle on Billing Home."""
	fields = ("name", "mode", "service_rate", "docstatus")
	rows = read_rows(DOCTYPE, fields, {"docstatus": 1}, order_by=None, limit_page_length=0)
	if rows is None:
		return {}
	by_name = {row.name: row for row in rows}
	item_fields = ("service_contract", "billing_cycle", "billing_year", "fiscal_month", "result")
	candidates = _read_regularization_children(
		by_name,
		item_fields,
		billing_year=cycle.fiscal_year,
		fiscal_month=cycle.fiscal_month,
		result=["in", [PROCESSED, NO_DIFFERENCE]],
	)
	adjustments = _read_regularization_children(
		[row.name for row in rows if row.mode == BILLING_ADJUSTMENT and row.service_rate],
		("service_contract", "delta", "result", "executed_at"),
		result=PROCESSED,
		delta=["!=", 0],
		executed_at=["between", [f"{cycle.start_date} 00:00:00", f"{cycle.end_date} 23:59:59.999999"]],
	)
	metrics = {}
	if candidates is not None:
		metrics["regularizations"] = len(
			{row.parent for row in candidates if not row.billing_cycle or row.billing_cycle == cycle.name}
		)
	if adjustments is not None:
		metrics["rate_adjustments"] = len({row.service_contract for row in adjustments})
	return metrics


def on_settlement_reversal(doc, method=None, *, debt_names):
	validate_receipt_reversal(debt_names)


def annual_effects(years):
	"""Structural operations must be resolved. Keep subsequent price and waiver effects distinct."""
	return frappe.db.sql(
		"""SELECT r.name, r.docstatus=0 AS draft, i.name AS item, i.service_contract, i.billing_cycle, i.billing_year AS fiscal_year,
			i.fiscal_month, i.delta, i.waived_amount,
			(r.mode='Period Exclusion' AND r.docstatus=1 AND i.result='Processed') AS excluded,
			(r.mode IN ('Period Exclusion','Bill Replacement') AND r.docstatus=0) AS unresolved
		FROM `tabBilling Regularization` r JOIN `tabBilling Regularization Item` i ON i.parent=r.name
		WHERE r.docstatus!=2 AND i.billing_year IN %s AND (r.docstatus=0 OR i.result='Processed')
		ORDER BY r.name,i.idx LOCK IN SHARE MODE""", (sorted(years),), as_dict=True)

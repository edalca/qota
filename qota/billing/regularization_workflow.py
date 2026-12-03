# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Prepare and execute adjustments using historical invoice and settlement evidence."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import add_days, cint, getdate

from qota.billing.doctype.monthly_bill.monthly_bill import MONTH_NAME_TO_NUM
from qota.billing.doctype.service_rate.service_rate import (
	calculate_retroactive_bill,
	get_affected_monthly_bills,
	get_historical_discount_rules,
)
from qota.billing.engine import _evaluate_contract_gross_lines, compute_discount_totals
from qota.billing.periods import EXCLUDED, BillingIssueError, ContractPeriodEvidence, billing_period
from qota.billing.regularization_history import get_effective_bill_adjustments
from qota.billing.regularization_surcharges import get_paid_surcharge_credit
from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import (
	record_available_credit,
	reverse_advance_movements_for_reference,
)
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	apply_dle_settlement,
	assert_no_pending_contract_payment_verification,
	get_monthly_bill_obligations,
	get_operative_monthly_bill,
	make_debt_ledger_entry,
	sync_monthly_bill_payment_status,
	void_unsettled_debt_for_regularization,
)
from qota.common.dates import local_now, local_today
from qota.common.money import get_currency_quantum, reconcile_largest_remainder, to_decimal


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
UNWAIVABLE = {"Reconnection Fee"}
LEDGER_FIELDS = (
	"amount", "outstanding_amount", "paid_amount", "advance_applied_amount", "refinanced_amount",
	"waived_amount", "adjustment_credit_amount", "is_reserved", "reserved_by_refinancing",
	"reserved_until", "due_date", "entry_type",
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
	return frappe.db.get_value(
		"Service Contract", name, ["name", "subscriber", "status", "docstatus", "start_date"],
		as_dict=True, for_update=lock,
	)


def _period(year, fiscal_month):
	number = frappe.db.get_value("Billing Year", year, "year_name")
	month = MONTH_NAME_TO_NUM.get(fiscal_month)
	return f"{month:02d}-{int(number):04d}" if month and number else None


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
		rate = frappe.get_doc("Service Rate", operation.service_rate, for_update=lock)
		frappe.has_permission("Service Rate", "read", rate, throw=True)
		if rate.docstatus != 1 or not rate.retroactive_confirmed:
			frappe.throw(_("A tariff regularization requires a submitted rate with confirmed retroactivity."))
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
		first = frappe.get_doc("Billing Cycle", operation.first_billing_cycle, for_update=lock)
		last = frappe.get_doc("Billing Cycle", operation.last_billing_cycle or first.name, for_update=lock)
		if first.docstatus == 2 or last.docstatus == 2 or first.start_date > last.start_date:
			frappe.throw(_("Select a valid, chronological range of Billing Cycles."))
		cycles = frappe.get_all(
			"Billing Cycle",
			filters={"start_date": ["between", [first.start_date, last.start_date]], "docstatus": ["!=", 2]},
			fields=["name", "start_date", "end_date"],
			order_by="start_date, name",
		)
		if any(add_days(previous.end_date, 1) != current.start_date for previous, current in zip(cycles, cycles[1:])):
			frappe.throw(_("The range contains missing or overlapping Billing Cycles."))
		return {operation.service_contract: [cycle.name for cycle in cycles]}
	source = operation.debt_ledger_entry if operation.mode == DEBT_WAIVER else operation.monthly_bill
	if not source:
		frappe.throw(_("Select the source document for this regularization."))
	return {operation.service_contract: [source]}


def _overlapping_invoice(contract, cycle, *, lock):
	return frappe.db.sql(
		f"""
		SELECT name FROM `tabMonthly Bill`
		WHERE service_contract = %s AND docstatus != 2
		  AND (billing_cycle = %s OR (start_date <= %s AND end_date >= %s))
		ORDER BY name {"FOR UPDATE" if lock else ""}
		""",
		(contract.name, cycle.name, cycle.end_date, cycle.start_date),
	)


def _existing_exclusion(contract, cycle, *, lock):
	period = billing_period(
		cycle.start_date, cycle.end_date, cycle=cycle.name, year=cycle.fiscal_year, month=cycle.fiscal_month,
	)
	resolution = ContractPeriodEvidence(contract.name, lock=lock, bills=[]).classify(period, existing_only=True)
	return resolution["regularization"] if resolution["state"] == EXCLUDED else None


def _exclusion(contract, source, *, lock):
	cycle = frappe.get_doc("Billing Cycle", source, for_update=lock)
	row = _period_row(contract, cycle)
	if cycle.docstatus == 2 or cycle.end_date < contract.start_date:
		_review(_("Billing Cycle {0} is not an eligible period of this contract.").format(source))
	if existing := _overlapping_invoice(contract, cycle, lock=lock):
		_review(_("Billing Cycle {0} already has an active invoice or draft {1}.").format(source, existing[0][0]))
	if existing := _existing_exclusion(contract, cycle, lock=lock):
		_review(_("Billing Cycle {0} is already excluded by {1}.").format(source, existing))
	return row


def _ledger_state(debt, quantum):
	state = {key: debt.get(key) for key in LEDGER_FIELDS}
	components = tuple(to_decimal(debt.get(field), quantum) for field in LEDGER_FIELDS[2:7])
	if min(components) < 0 or sum(components) + to_decimal(debt.outstanding_amount, quantum) != to_decimal(debt.amount, quantum):
		_review(_("Obligation {0} has inconsistent settlement evidence.").format(debt.name))
	return state


def _refinancings(debt_names):
	if not debt_names:
		return []
	return frappe.db.sql(
		"""
		SELECT DISTINCT agreement.name, agreement.status, item.source_refinancing
		FROM `tabRefinancing Settled Debt` item
		JOIN `tabDebt Refinancing` agreement ON agreement.name = item.parent
		WHERE item.debt_ledger_entry IN %(debts)s AND agreement.docstatus = 1
		ORDER BY agreement.name, item.source_refinancing
		""",
		{"debts": tuple(debt_names)}, as_dict=True,
	)


def _operational_dependency(debt_names, *, include_scheduled=True):
	if not debt_names:
		return False
	states = ("Suspension Scheduled",) if include_scheduled else ()
	return bool(frappe.db.sql(
		"""
		SELECT cycle.name
		FROM `tabService Status Cycle Obligation` obligation
		JOIN `tabService Status Cycle` cycle ON cycle.name = obligation.parent
		WHERE cycle.docstatus != 2
		  AND obligation.debt_ledger_entry IN %(debts)s
		  AND (cycle.executed_suspension_date IS NOT NULL OR cycle.status IN %(scheduled)s)
		LIMIT 1
		""",
		{"debts": tuple(debt_names), "scheduled": states or ("",)},
	))


def _waiver(operation, contract, source, quantum, *, lock):
	debt = frappe.get_doc("Debt Ledger Entry", source, for_update=lock)
	if debt.service_contract != contract.name or debt.docstatus == 2 or debt.entry_type in UNWAIVABLE:
		_review(_("Obligation {0} is not eligible for a waiver.").format(source))
	amount = to_decimal(operation.waiver_amount, quantum)
	if amount <= 0 or amount > to_decimal(debt.outstanding_amount, quantum):
		_review(_("The waiver amount must be positive and cannot exceed the outstanding balance."))
	return {
		"service_contract": contract.name, "subscriber": contract.subscriber, "source_debt": debt.name,
		"monthly_bill": get_operative_monthly_bill(debt), "billing_cycle": debt.billing_cycle,
		"billing_period": debt.billing_period, "waived_amount": amount, "debt_reduction": amount,
		"due_date": debt.due_date,
		"details": {"ledger": _ledger_state(debt, quantum), "refinancings": _refinancings([debt.name])},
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
	cycle = frappe.db.get_value(
		"Billing Cycle", bill.billing_cycle,
		["is_transition_cycle", "previous_cycle_start_day"], as_dict=True,
	) if bill.billing_cycle else None
	lines, days = _evaluate_contract_gross_lines(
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
		return calculate_retroactive_bill(frappe.get_doc("Service Rate", operation.service_rate), bill)
	if operation.mode == BILL_REPLACEMENT or operation.recalculate_bill:
		payload = _historical_payload(bill, quantum)
		nets = _service_nets(payload, quantum)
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
	services = defaultdict(Decimal)
	for item in bill.items:
		services[item.contract_service] += to_decimal(item.amount, quantum)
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


def _service_nets(payload, quantum):
	"""Allocate general discounts to the historical services for surcharge calculation only."""
	nets, eligible = defaultdict(Decimal), defaultdict(Decimal)
	for row in payload.get("items") or ():
		service = row.get("contract_service")
		if not service:
			continue
		value = to_decimal(row.get("amount"), quantum)
		nets[service] += value
		if cint(row.get("allow_discounts")):
			eligible[service] += value
	for discount, weights in (
		(payload.get("general_pct_discount_amount"), eligible), (payload.get("general_fixed_discount_amount"), nets),
	):
		for service, value in reconcile_largest_remainder(discount, weights, quantum).items():
			nets[service] -= value
	return dict(nets)


def _replacement_dependencies(bill, debts, quantum, *, lock):
	names = [debt.name for debt in debts]
	if frappe.db.get_value("Billing Year", bill.fiscal_year, "is_closed", for_update=lock):
		_review(_("Monthly Bill {0} belongs to a closed Billing Year.").format(bill.name))
	if get_effective_bill_adjustments(bill.name, for_update=lock):
		_review(_("Monthly Bill {0} has an active economic adjustment.").format(bill.name))
	if any(
		debt.is_reserved or any(to_decimal(debt.get(field), quantum) for field in
			("paid_amount", "refinanced_amount", "waived_amount", "adjustment_credit_amount"))
		for debt in debts
	):
		_review(_("Monthly Bill {0} has a settlement or reservation that prevents replacement.").format(bill.name))
	if _refinancings(names) or _operational_dependency(names):
		_review(_("Monthly Bill {0} has refinancing or operational dependencies.").format(bill.name))
	if names and frappe.db.exists("Payment Receipt Item", {"debt_ledger_entry": ["in", names], "docstatus": 1}):
		_review(_("Monthly Bill {0} is referenced by a submitted receipt.").format(bill.name))
	if frappe.db.exists("Service Charge", {"source_monthly_bill": bill.name, "docstatus": 1}):
		_review(_("Monthly Bill {0} has materialized surcharge dependencies.").format(bill.name))
	return [_automatic_advances(debt, quantum, lock=lock) for debt in debts]


def _automatic_advances(debt, quantum, *, lock):
	rows = frappe.db.sql(
		f"""
		SELECT name, amount, source_credit_entry FROM `tabAdvance Ledger Entry`
		WHERE reference_doctype = 'Debt Ledger Entry' AND reference_name = %s AND debt_ledger_entry = %s
		  AND movement_type = 'Automatic Application' AND entry_kind = 'Debit' AND is_reversed = 0
		ORDER BY name {"FOR UPDATE" if lock else ""}
		""",
		(debt.name, debt.name), as_dict=True,
	)
	total = sum((to_decimal(row.amount, quantum) for row in rows), ZERO)
	if total != to_decimal(debt.advance_applied_amount, quantum) or any(not row.source_credit_entry for row in rows):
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
	row.update(current_amount=current, delta=delta)
	details.update(chain=[item.name for item in effective], reductions=[], credit=ZERO, late_fee_credit=ZERO)
	original = next((debt for debt in debts if debt.entry_type == "Monthly Fee"), None)
	operative = [debt for debt in debts if get_operative_monthly_bill(debt) == bill.name]
	if delta > 0:
		original_refinanced = original and to_decimal(original.refinanced_amount, quantum)
		still_open = original and not original_refinanced and any(
			to_decimal(debt.outstanding_amount, quantum) for debt in operative
		)
		row["adjustment_kind"] = "Open Monthly Bill" if still_open else "Independent Charge"
		due_date_value = original.due_date if still_open else operation.independent_due_date
		row["due_date"] = getdate(due_date_value) if due_date_value else None
		if still_open and not row["due_date"]:
			_review(_("Monthly Bill {0} has no original due date.").format(bill.name))
		row["charge_key"] = fingerprint((bill.service_contract, bill.name))
	elif delta < 0:
		refunded = sum((to_decimal(_details(item).get("credit"), quantum) for item in effective), ZERO)
		paid = sum((
			to_decimal(debt.get(field), quantum)
			for debt in debts for field in ("paid_amount", "advance_applied_amount", "refinanced_amount")
		), ZERO)
		balances = [
			(debt.name, to_decimal(debt.outstanding_amount, quantum))
			for debt in debts
		]
		reductions, credit, waived = allocate_economic_reduction(-delta, balances, paid, refunded)
		row["debt_reduction"] = sum((allocation["amount"] for allocation in reductions), ZERO)
		row["available_credit"] = credit
		details.update(reductions=reductions, credit=credit, non_creditable_amount=waived)
		fee_credit = get_paid_surcharge_credit(bill.name, details["corrected_service_nets"], quantum)
		row["late_fee_credit"] = max(ZERO, to_decimal(fee_credit, quantum))
		details["late_fee_credit"] = row["late_fee_credit"]
	elif not delta:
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
		corrected_nets = _service_nets({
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
			"refinancings": _refinancings([debt.name for debt in debts]),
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
	if not contract or contract.docstatus != 1 or contract.status in ("Closed", "Cancelled"):
		return _excluded_rows(
			operation, contract_name, sources, CLOSED_CONTRACT,
			_("The service contract is closed, cancelled, or not submitted."),
		)
	plans = []
	try:
		assert_no_pending_contract_payment_verification(
			contract_name,
			operation_label=_("Billing Regularization"),
			for_update=lock,
		)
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


def _record_credit(operation, row, amount, movement_type):
	if not amount:
		return None
	entry = record_available_credit(
		row.service_contract, amount, movement_type, DOCTYPE, operation.name,
		origin_item=row.name, reason=operation.reason,
	)
	return entry.name


def _post_charge(operation, row, quantum):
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
	).name


def _stamp_item(row, references=None, **values):
	stamp = local_now()
	row.db_set({
		"result": PROCESSED, "result_message": None, "executed_at": stamp,
		"execution_references": as_json(references or {}), **values,
	}, update_modified=False)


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
		for row in bill.items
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
		void_unsettled_debt_for_regularization(debt.name)
	# The regularization, debt, and advance records intentionally retain their original references.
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


def execute_contract(operation, rows):
	"""Post one authorized contract while holding its Service Contract lock."""
	quantum, _precision = get_currency_quantum()
	if operation.mode == PERIOD_EXCLUSION:
		for row in rows:
			_stamp_item(row)
		return
	if operation.mode == DEBT_WAIVER:
		row = rows[0]
		debt = _apply_reduction(operation, to_decimal(row.waived_amount, quantum), row.source_debt, waived=True)
		_stamp_item(row, {"ledger_after": {debt.name: _ledger_state(debt, quantum)}})
		return
	if operation.mode == BILL_REPLACEMENT:
		row = rows[0]
		bill = frappe.get_doc("Monthly Bill", row.monthly_bill, for_update=True)
		reversals = _annul_bill(operation, bill, quantum, reason=operation.reason)
		new_bill = _issue_replacement(bill, _details(row)["replacement_payload"])
		_stamp_item(row, {"advance_reversals": reversals}, replacement_bill=new_bill)
		return

	for row in rows:
		if row.result == NO_DIFFERENCE:
			continue
		adjustment_debt = _post_charge(operation, row, quantum) if row.charge_key else None
		details = _details(row)
		after = {}
		for allocation in details.get("reductions", []):
			debt = _apply_reduction(
				operation, to_decimal(allocation["amount"], quantum), allocation["debt"],
			)
			after[debt.name] = _ledger_state(debt, quantum)
		credit = _record_credit(operation, row, to_decimal(row.available_credit, quantum), "Billing Regularization Credit")
		fee = _record_credit(operation, row, to_decimal(row.late_fee_credit, quantum), "Late Fee Credit")
		_stamp_item(
			row, {
				"ledger_after": after,
				"available_credit": credit, "late_fee_credit": fee,
			},
			adjustment_debt=adjustment_debt,
		)
	for bill in sorted({row.monthly_bill for row in rows if row.monthly_bill}):
		sync_monthly_bill_payment_status(bill)


def reverse_operation(operation, rows):
	"""Cancel accounted effects in one transaction after checking subsequent dependencies."""
	quantum, _precision = get_currency_quantum()
	grouped = defaultdict(list)
	references = {}
	for row in rows:
		if row.result == PROCESSED:
			grouped[row.service_contract].append(row)
	for name in sorted(grouped):
		contract = _contract(name, lock=True)
		if not contract or contract.docstatus != 1 or contract.status in ("Closed", "Cancelled"):
			frappe.throw(_("Reversal requires an open service contract ({0}).").format(name))
		assert_no_pending_contract_payment_verification(
			name,
			operation_label=_("Billing Regularization Reversal"),
			for_update=True,
		)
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
		if _operational_dependency(set(ledger_after) | charges, include_scheduled=False):
			frappe.throw(_("An executed service operation depends on this regularization."))
		debt_names = set(ledger_after) | charges
		if any(item.status != "Pending Down Payment" for item in _refinancings(debt_names)):
			frappe.throw(_("A formalized refinancing prevents reversal of this regularization."))
		for name_, state in sorted(ledger_after.items()):
			debt = frappe.get_doc("Debt Ledger Entry", name_, for_update=True)
			if debt.docstatus == 2 or fingerprint(_ledger_state(debt, quantum)) != fingerprint(state):
				frappe.throw(_("Obligation {0} changed after this regularization.").format(name_))
		for charge in sorted(charges):
			void_unsettled_debt_for_regularization(charge)
		for row in reversed(items):
			if row.waived_amount:
				_apply_reduction(
					operation, -to_decimal(row.waived_amount, quantum), row.source_debt, waived=True,
				)
			for allocation in reversed(_details(row).get("reductions", [])):
				_apply_reduction(
					operation, -to_decimal(allocation["amount"], quantum), allocation["debt"],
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
	assert_no_pending_contract_payment_verification(
		bill.service_contract,
		operation_label=_("Monthly Bill Cancellation"),
		for_update=True,
	)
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
			bills.add(frappe.db.get_value("Service Charge", row.reference_name, "source_monthly_bill"))
	for bill in sorted(bill for bill in bills if bill):
		if any(
			row.available_credit or row.late_fee_credit
			for row in get_effective_bill_adjustments(bill, for_update=True)
		):
			frappe.throw(_("Monthly Bill {0} has a credit dependent on its settlement.").format(bill))

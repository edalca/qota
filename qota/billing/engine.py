# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""
Consolidated pure-Decimal Billing Engine for Qota.

Handles cycle transitions, reading windows, historical service policies, incomplete
periods, active-day bounds, and the seven-step discount calculation. Shared
discounts compete across contracts. Currency uses ROUND_HALF_UP and Largest
Remainder reconciliation.
"""

from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

import frappe
from frappe import _
from frappe.utils import add_days, cint, formatdate, getdate

from qota.billing.doctype.billing_settings.billing_settings import (
	build_ordinary_reference_slices,
	get_currency_quantum,
)
from qota.billing.doctype.discount_rule.discount_rule import compute_discount_totals
from qota.billing.doctype.meter_reading.meter_reading import missing_meter_reading
from qota.billing.doctype.service_rate.service_rate import (
	ServiceRateResolutionError,
	price_metered_consumption as _price_metered_consumption,
	price_service_subsegments,
	resolve_rate_for_day as _resolve_rate_for_day_owner,
)
from qota.billing.periods import (
	BILLED,
	EXCLUDED,
	BillingIssueError,
	ContractPeriodEvidence,
	active_service_days as _reconstruct_service_days,
	billing_period,
	iter_dates as _iter_dates,
)
from qota.common.money import reconcile_additive_largest_remainder
from qota.common.transactions import isolated_savepoint
from qota.service_management.doctype.service_type.service_type import (
	MissingPolicyRevision,
	get_effective_policy_revision,
)


def _dec(val) -> Decimal:
	return Decimal(str(val if val is not None else 0))


def _qround(val: Decimal, quantum: Decimal = Decimal("0.01")) -> Decimal:
	return val.quantize(quantum, rounding=ROUND_HALF_UP)


def reconcile_largest_remainder(
	raw_parts: list[Decimal],
	target_total: Decimal,
	quantum: Decimal = Decimal("0.01"),
) -> list[Decimal]:
	"""
	Round `raw_parts` to `quantum` such that their sum equals `target_total`
	using Hamilton's Largest Remainder Method with deterministic index tie-breaking.
	"""
	return reconcile_additive_largest_remainder(raw_parts, target_total, quantum)


def _calendar_age(birth_date: date, ref_date: date) -> int:
	return ref_date.year - birth_date.year - (
		(ref_date.month, ref_date.day) < (birth_date.month, birth_date.day)
	)


def resolve_rate_for_day(
	*,
	service_type: str,
	service_category: str,
	contract_service: str | None,
	billing_basis: str,
	target_date: date,
	service_contract: str | None = None,
	requires_individual_rate: bool = False,
) -> dict:
	"""Resolve daily rate via Service Rate and translate resolution errors into BillingIssueError."""
	try:
		return _resolve_rate_for_day_owner(
			service_type=service_type,
			service_category=service_category,
			contract_service=contract_service,
			billing_basis=billing_basis,
			target_date=target_date,
			service_contract=service_contract,
			requires_individual_rate=requires_individual_rate,
		)
	except ServiceRateResolutionError as exc:
		raise BillingIssueError(exc.code, exc.reason, exc.details, contract_service=exc.contract_service) from exc


def _get_service_consumption_and_reading(
	cs_doc,
	active_days: list[dict],
	cycle_name: str | None,
	cycle_start: date,
	cycle_end: date,
	projection_mode: bool = False,
) -> tuple[Decimal, list[str]]:
	"""
	Verify required Meter Readings exist for metered days in the cycle and sum actual
	consumption deltas across Periodic and intra-period closing/replacement readings.
	Never assumes 0 when a required reading is missing.
	"""
	metered_days = [d for d in active_days if d["billing_basis"] == "Metered"]
	if not metered_days:
		return Decimal("0"), []

	periodic_row = None

	if cycle_name:
		periodic_rows = frappe.get_all(
			"Meter Reading",
			filters={
				"contract_service": cs_doc.name,
				"billing_cycle": cycle_name,
				"reading_type": "Periodic",
				"docstatus": 1,
			},
			fields=["name", "consumption", "reading_date"],
			limit=1,
		)
		if periodic_rows:
			periodic_row = periodic_rows[0]

	# Non-periodic readings occurring within [cycle_start, cycle_end]
	op_rows = frappe.db.sql(
		"""
		SELECT name, reading_type, consumption, reading_date
		FROM `tabMeter Reading`
		WHERE contract_service = %s
		  AND docstatus = 1
		  AND reading_type != 'Periodic'
		  AND reading_date BETWEEN %s AND %s
		ORDER BY reading_date ASC, creation ASC
		""",
		(cs_doc.name, str(cycle_start), str(cycle_end)),
		as_dict=True,
	)

	missing = missing_meter_reading(metered_days, cycle_end, periodic_row, op_rows)
	if missing == "Periodic" and not projection_mode:
		raise BillingIssueError(
			"MISSING_READING",
			_("Missing Reading"),
			_("Required Periodic Meter Reading missing for service {0}.").format(cs_doc.name),
			contract_service=cs_doc.name,
		)

	if missing == "Closing" and not projection_mode:
		last_metered_day = max(day["date"] for day in metered_days)
		raise BillingIssueError(
			"MISSING_READING",
			_("Missing Closing Meter Reading"),
			_("Service {0} was metered until {1} without a closing or periodic reading.").format(
				cs_doc.name, formatdate(last_metered_day)
			),
			contract_service=cs_doc.name,
		)

	readings = list(op_rows)
	if periodic_row:
		readings.append(periodic_row)
	return sum((_dec(r.consumption) for r in readings), Decimal(0)), [r.name for r in readings]


def _compute_service_subsegments(
	cs_doc,
	active_days: list[dict],
	cycle_name: str | None,
	cycle_start: date,
	cycle_end: date,
	is_transition_cycle: bool,
	previous_cycle_start_day: int | None,
	quantum: Decimal,
	projection_mode: bool = False,
	historical_pricing: dict | None = None,
	meter_evidence: tuple[Decimal, list[str]] | None = None,
) -> list[dict]:
	"""Compose metered consumption evidence and delegate daily subsegment pricing to Service Rate."""
	if not active_days:
		return []
	total_m3, reading_names = (
		meter_evidence
		if meter_evidence is not None
		else _get_service_consumption_and_reading(
			cs_doc, active_days, cycle_name, cycle_start, cycle_end, projection_mode=projection_mode
		)
	)
	try:
		return price_service_subsegments(
			cs_doc=cs_doc,
			active_days=active_days,
			cycle_start=cycle_start,
			cycle_end=cycle_end,
			is_transition_cycle=is_transition_cycle,
			previous_cycle_start_day=previous_cycle_start_day,
			quantum=quantum,
			total_m3=total_m3,
			reading_names=reading_names,
			historical_pricing=historical_pricing,
			rate_resolver=resolve_rate_for_day,
			policy_resolver=get_effective_policy_revision,
		)
	except ServiceRateResolutionError as exc:
		raise BillingIssueError(exc.code, exc.reason, exc.details, contract_service=exc.contract_service) from exc


def _gather_candidate_benefits(contract_doc, cycle_start: date, cycle_end: date) -> list[dict]:
	"""Gather eligible active Discount Rules (Age, All Subscribers, Benefit Discount) as of cycle_end."""
	sub = frappe.db.get_value(
		"Subscriber",
		contract_doc.subscriber,
		["subscriber_type", "birth_date"],
		as_dict=True,
	)
	sub_type = (sub.subscriber_type if sub else "Natural Person") or "Natural Person"
	candidates: dict[str, dict] = {}

	# 1. Age rules (Natural Persons with birth_date only)
	if sub_type != "Juridical Person" and sub and sub.birth_date:
		age = _calendar_age(getdate(sub.birth_date), cycle_end)
		age_rules = frappe.get_all(
			"Discount Rule",
			filters={"condition_type": "Age", "is_active": 1, "minimum_age": ["<=", age]},
			fields=[
				"name", "discount_name", "application_scope", "service_type", "service_category",
				"discount_type", "fixed_amount", "discount_percentage", "maximum_age", "creation",
			],
		)
		for r in age_rules:
			if cint(r.maximum_age or 0) == 0 or age <= cint(r.maximum_age):
				candidates[r.name] = {
					**r,
					"assigned_date": getdate(r.creation),
					"assigned_creation": r.creation,
				}

	# 2. All Subscribers rules
	all_rules = frappe.get_all(
		"Discount Rule",
		filters={"condition_type": "All Subscribers", "is_active": 1},
		fields=[
			"name", "discount_name", "application_scope", "service_type", "service_category",
			"discount_type", "fixed_amount", "discount_percentage", "creation",
		],
	)
	for r in all_rules:
		candidates[r.name] = {
			**r,
			"assigned_date": getdate(r.creation),
			"assigned_creation": r.creation,
		}

	# 3. Manual Tag benefits assigned via submitted Benefit Discount
	benefits = frappe.db.sql(
		"""
		SELECT bd.discount_rule, bd.effective_date, bd.creation
		FROM `tabBenefit Discount` bd
		WHERE bd.service_contract = %s
		  AND bd.docstatus = 1
		  AND bd.status = 'Active'
		  AND bd.effective_date <= %s
		  AND (bd.effective_to IS NULL OR bd.effective_to >= %s)
		ORDER BY bd.effective_date ASC, bd.creation ASC
		""",
		(contract_doc.name, str(cycle_end), str(cycle_start)),
		as_dict=True,
	)
	for b in benefits:
		r = frappe.db.get_value(
			"Discount Rule",
			b.discount_rule,
			[
				"name", "discount_name", "application_scope", "service_type", "service_category",
				"discount_type", "fixed_amount", "discount_percentage", "is_active", "creation",
			],
			as_dict=True,
		)
		if r and cint(r.is_active):
			candidates[r.name] = {
				**r,
				"assigned_date": getdate(b.effective_date),
				"assigned_creation": b.creation,
			}

	return list(candidates.values())


def _select_contract_benefits(
	service_lines: list[dict],
	candidates: list[dict],
	settings,
	quantum: Decimal,
) -> tuple[list[dict], dict]:
	"""
	Select up to `max_discounts_per_connection` effective discounts for one contract
	based on monetary yield and `benefit_selection_priority`.
	"""
	max_conn = max(cint(settings.max_discounts_per_connection or 0), 0)
	if max_conn == 0 or not candidates:
		return [], compute_discount_totals(service_lines, [], quantum)

	baseline = compute_discount_totals(service_lines, [], quantum)
	base_total = _dec(baseline["grand_total"])

	scored: list[tuple[Decimal, dict]] = []
	for cand in candidates:
		res = compute_discount_totals(service_lines, [cand], quantum)
		impact = base_total - _dec(res["grand_total"])
		if impact > Decimal("0"):
			scored.append((impact, cand))

	if not scored:
		return [], baseline

	priority = getattr(settings, "benefit_selection_priority", None) or "Highest"
	if priority == "Lowest":
		scored.sort(key=lambda pair: (pair[0], pair[1]["assigned_date"], pair[1]["assigned_creation"], pair[1]["name"]))
	else:
		scored.sort(key=lambda pair: (-pair[0], pair[1]["assigned_date"], pair[1]["assigned_creation"], pair[1]["name"]))

	selected = [pair[1] for pair in scored[:max_conn]]
	return selected, compute_discount_totals(service_lines, selected, quantum)


def evaluate_contract_gross_lines(
	contract_doc,
	cycle_name: str | None,
	cycle_start: date,
	cycle_end: date,
	is_transition_cycle: bool,
	previous_cycle_start_day: int | None,
	billing_basis_filter: str = "All",
	quantum: Decimal = Decimal("0.01"),
	projection_mode: bool = False,
) -> tuple[list[dict], int]:
	"""Compute all sub-segment gross lines and total active billable day count across a contract's services."""
	cs_names = frappe.get_all(
		"Contract Service",
		filters={"service_contract": contract_doc.name},
		order_by="creation asc, name asc",
		pluck="name",
	)
	if not cs_names:
		if projection_mode:
			return [], 0
		raise BillingIssueError(
			"NO_SERVICES",
			_("No Contract Services Configured"),
			_("Service Contract {0} has no Contract Service records.").format(contract_doc.name),
		)

	lines: list[dict] = []
	total_active_days = 0
	encountered_bases: set[str] = set()

	for cs_name in cs_names:
		cs_doc = frappe.get_doc("Contract Service", cs_name)
		active_days = _reconstruct_service_days(cs_doc, cycle_start, cycle_end)
		if not active_days:
			continue
		total_active_days += len(active_days)
		for d in active_days:
			encountered_bases.add(d["billing_basis"])

		lines.extend(
			_compute_service_subsegments(
				cs_doc=cs_doc,
				active_days=active_days,
				cycle_name=cycle_name,
				cycle_start=cycle_start,
				cycle_end=cycle_end,
				is_transition_cycle=is_transition_cycle,
				previous_cycle_start_day=previous_cycle_start_day,
				quantum=quantum,
				projection_mode=projection_mode,
			)
		)

	if billing_basis_filter != "All" and encountered_bases and encountered_bases != {billing_basis_filter}:
		return [], 0

	return lines, total_active_days


def _submitted_contract_discounts(subscriber, billing_cycle, cycle_start, cycle_end, *, lock):
	"""Freeze submitted awards when allocating the remaining subscriber slots."""
	period = "start_date = %s AND end_date = %s"
	params = (subscriber, cycle_start, cycle_end)
	if billing_cycle:
		period = f"(billing_cycle = %s OR ({period}))"
		params = (subscriber, billing_cycle, cycle_start, cycle_end)
	return dict(frappe.db.sql(
		f"""SELECT service_contract,
		        (COALESCE(service_discounts_total, 0) + COALESCE(general_pct_discount_amount, 0)
		         + COALESCE(general_fixed_discount_amount, 0)) > 0
		    FROM `tabMonthly Bill` WHERE subscriber = %s AND docstatus = 1 AND {period}
		    ORDER BY service_contract {"FOR UPDATE" if lock else ""}""",
		params,
	))


def evaluate_subscriber_batch(
	*,
	subscriber: str,
	contract_names: list[str],
	cycle_name: str | None,
	cycle_start: date,
	cycle_end: date,
	is_transition_cycle: bool = False,
	previous_cycle_start_day: int | None = None,
	billing_basis_filter: str = "All",
	target_contract_names: set[str] | None = None,
	projection_mode: bool = False,
	fiscal_year: str | None = None,
	fiscal_month: str | None = None,
) -> tuple[dict[str, dict], list[dict]]:
	"""
	Lock and evaluate all competing contracts of `subscriber` simultaneously when evaluating shared discounts.
	Returns `(payload_by_contract_name, issue_rows)`.
	"""
	quantum, _prec = get_currency_quantum()
	settings = frappe.get_cached_doc("Billing Settings")
	ordered_names = sorted(set(contract_names))
	if not ordered_names:
		return {}, []

	# Canonical lock on all contracts of the subscriber (skip DB row locks in read-only projection mode)
	if not projection_mode:
		frappe.db.sql(
			f"""
			SELECT name FROM `tabService Contract`
			WHERE name IN ({', '.join(['%s'] * len(ordered_names))})
			ORDER BY name ASC
			FOR UPDATE
			""",
			tuple(ordered_names),
		)

	evaluations: list[dict] = []
	failed_contracts: dict[str, BillingIssueError] = {}
	skipped_zero_days: dict[str, BillingIssueError] = {}

	submitted = _submitted_contract_discounts(subscriber, cycle_name, cycle_start, cycle_end, lock=not projection_mode)
	for cname in ordered_names:
		if cname in submitted and (target_contract_names is None or cname not in target_contract_names):
			continue
		contract_doc = frappe.get_doc("Service Contract", cname)
		if getdate(contract_doc.start_date) > cycle_end:
			continue
		evidence = ContractPeriodEvidence(cname, lock=not projection_mode)
		period = billing_period(cycle_start, cycle_end, cycle=cycle_name, year=fiscal_year, month=fiscal_month)
		if evidence.classify(period, existing_only=True)["state"] == EXCLUDED:
			if target_contract_names is None or cname in target_contract_names:
				skipped_zero_days[cname] = BillingIssueError(
					"PERIOD_EXCLUDED", _("Period Excluded"), _("An approved regularization excludes this period.")
				)
			continue
		try:
			lines, active_days_count = evaluate_contract_gross_lines(
				contract_doc=contract_doc,
				cycle_name=cycle_name,
				cycle_start=cycle_start,
				cycle_end=cycle_end,
				is_transition_cycle=is_transition_cycle,
				previous_cycle_start_day=previous_cycle_start_day,
				billing_basis_filter=billing_basis_filter,
				quantum=quantum,
				projection_mode=projection_mode,
			)
		except BillingIssueError as exc:
			failed_contracts[cname] = exc
			continue

		if active_days_count == 0 or not lines:
			resolution = evidence.classify(period)
			if resolution.get("issue"):
				failed_contracts[cname] = BillingIssueError(
					"UNRESOLVED_PERIOD", _("Unresolved Billing Period"), resolution["issue"]
				)
				continue
			if target_contract_names is None or cname in target_contract_names:
				skipped_zero_days[cname] = BillingIssueError(
					"NO_BILLABLE_DAYS",
					_("No Billable Days"),
					_("Contract {0} accrued 0 active billable days in this period.").format(cname),
				)
			continue

		candidates = _gather_candidate_benefits(contract_doc, cycle_start, cycle_end)
		selected_rules, discounted_payload = _select_contract_benefits(lines, candidates, settings, quantum)
		evaluations.append(
			{
				"contract": contract_doc,
				"lines": lines,
				"selected_rules": selected_rules,
				"discounted_payload": discounted_payload,
			}
		)

	issues: list[dict] = []
	for cname, err in failed_contracts.items():
		if target_contract_names is None or cname in target_contract_names:
			issues.append(
				{
					"service_contract": cname,
					"contract_service": err.contract_service,
					"issue_code": err.code,
					"reason": err.reason,
					"details": err.details,
				}
			)

	for cname, err in skipped_zero_days.items():
		issues.append(
			{
				"service_contract": cname,
				"contract_service": err.contract_service,
				"issue_code": err.code,
				"reason": err.reason,
				"details": err.details,
			}
		)

	# Check whether unresolved siblings block multi-contract discount competition (A2)
	max_sub_discounts = max(cint(settings.max_discounts_per_subscriber or 0), 0)
	already_used = sum(used for name, used in submitted.items() if name not in (target_contract_names or set()))
	remaining_slots = max(0, max_sub_discounts - already_used)

	if failed_contracts and remaining_slots > 0:
		# Check if at least one failed sibling could have had active billable days & candidate discounts,
		# and total potentially-discountable contracts exceed max_discounts_per_subscriber.
		potential_discount_siblings = 0
		for fc_name in failed_contracts:
			fc_doc = frappe.get_doc("Service Contract", fc_name)
			if _gather_candidate_benefits(fc_doc, cycle_start, cycle_end):
				potential_discount_siblings += 1
		current_discount_candidates = sum(1 for ev in evaluations if ev["selected_rules"])
		if potential_discount_siblings > 0 and (current_discount_candidates + potential_discount_siblings) > remaining_slots:
			# Hold competing evaluations on this subscriber as Pending without affecting other subscribers
			payloads: dict[str, dict] = {}
			failed_list = ", ".join(sorted(failed_contracts.keys()))
			for ev in evaluations:
				cname = ev["contract"].name
				if target_contract_names is None or cname in target_contract_names:
					if ev["selected_rules"]:
						issues.append(
							{
								"service_contract": cname,
								"contract_service": None,
								"issue_code": "SUBSCRIBER_SIBLING_PENDING",
								"reason": _("Pending Sibling Contract Resolution"),
								"details": _(
									"Subscriber {0} discount limit ({1}) cannot be allocated while sibling "
									"contract(s) [{2}] have unresolved issues."
								).format(subscriber, max_sub_discounts, failed_list),
							}
						)
					else:
						# Contract does not compete for subscriber discounts; bill cleanly without discounts
						payloads[cname] = ev["discounted_payload"]
			return payloads, issues

	# Allocate subscriber-level discount cap across competing contracts (A2)
	competing = [ev for ev in evaluations if ev["selected_rules"]]
	non_competing = [ev for ev in evaluations if not ev["selected_rules"]]

	comp_priority = getattr(settings, "contract_discount_selection_priority", None) or "Highest"
	if comp_priority == "Lowest":
		competing.sort(
			key=lambda ev: (
				ev["discounted_payload"]["applicable_eligible_base"],
				getdate(ev["contract"].start_date),
				ev["contract"].name,
			)
		)
	else:
		competing.sort(
			key=lambda ev: (
				-ev["discounted_payload"]["applicable_eligible_base"],
				getdate(ev["contract"].start_date),
				ev["contract"].name,
			)
		)

	payloads: dict[str, dict] = {}
	for idx, ev in enumerate(competing):
		cname = ev["contract"].name
		if idx < remaining_slots:
			payload = ev["discounted_payload"]
		else:
			payload = compute_discount_totals(ev["lines"], [], quantum)
		if target_contract_names is None or cname in target_contract_names:
			payloads[cname] = payload

	for ev in non_competing:
		cname = ev["contract"].name
		if target_contract_names is None or cname in target_contract_names:
			payloads[cname] = ev["discounted_payload"]

	return payloads, issues


def build_contract_bill_payload(
	contract_name: str,
	start_date: date | str,
	end_date: date | str,
	billing_cycle: str | None = None,
	projection_mode: bool = False,
	fiscal_year: str | None = None,
	fiscal_month: str | None = None,
) -> dict:
	"""
	Evaluate a single contract cleanly (including subscriber-wide lock & A2 discount competition).
	When `projection_mode=True` (read-only coupon book / advance projections), uses 0 excess
	consumption for unmeasured future Metered periods and returns empty 0.00 payload if no billable
	days or services exist rather than raising Blocking exceptions.
	"""
	contract_doc = frappe.get_doc("Service Contract", contract_name)
	cycle_start = getdate(start_date)
	cycle_end = getdate(end_date)

	is_transition = False
	prev_start_day = None
	if billing_cycle:
		cycle_meta = frappe.db.get_value(
			"Billing Cycle",
			billing_cycle,
			["is_transition_cycle", "previous_cycle_start_day", "fiscal_year", "fiscal_month"],
			as_dict=True,
		)
		if cycle_meta:
			is_transition = bool(cint(cycle_meta.is_transition_cycle))
			prev_start_day = cycle_meta.previous_cycle_start_day
			fiscal_year = fiscal_year or cycle_meta.fiscal_year
			fiscal_month = fiscal_month or cycle_meta.fiscal_month

	sibling_names = frappe.get_all(
		"Service Contract",
		filters={
			"subscriber": contract_doc.subscriber,
			"docstatus": 1,
			"status": ["in", ["Active", "Suspended"]],
			"start_date": ["<=", str(cycle_end)],
		},
		order_by="name asc",
		pluck="name",
	)
	if contract_name not in sibling_names:
		sibling_names.append(contract_name)

	payloads, issues = evaluate_subscriber_batch(
		subscriber=contract_doc.subscriber,
		contract_names=sibling_names,
		cycle_name=billing_cycle,
		cycle_start=cycle_start,
		cycle_end=cycle_end,
		is_transition_cycle=is_transition,
		previous_cycle_start_day=prev_start_day,
		billing_basis_filter="All",
		target_contract_names={contract_name},
		projection_mode=projection_mode,
		fiscal_year=fiscal_year,
		fiscal_month=fiscal_month,
	)
	if contract_name in payloads:
		return payloads[contract_name]

	contract_issues = [i for i in issues if i["service_contract"] == contract_name]
	if projection_mode:
		return {
			"projection_issue": contract_issues[0]["issue_code"] if contract_issues else None,
			"items": [],
			"gross_services_total": 0.0,
			"service_discounts_total": 0.0,
			"net_services_subtotal": 0.0,
			"general_eligible_base": 0.0,
			"general_pct_discount_amount": 0.0,
			"general_fixed_discount_amount": 0.0,
			"total_discount_applied": 0.0,
			"grand_total": 0.0,
			"selected_rules": [],
		}

	if contract_issues:
		first = contract_issues[0]
		frappe.throw(_("{0}: {1}").format(first["reason"], first["details"]))
	frappe.throw(_("Unable to generate billing breakdown for Service Contract {0}.").format(contract_name))


def execute_cycle_billing(cycle_doc, is_dry_run: bool = True, only_pending: bool = False) -> dict:
	"""
	Execute consolidated billing across all eligible subscriber batches for `cycle_doc`.
	Isolates each subscriber batch cleanly with DB savepoints so no single contract or
	subscriber blocks unrelated subscribers.
	"""
	cycle_doc.set("issues", [])
	cycle_start = getdate(cycle_doc.start_date)
	cycle_end = getdate(cycle_doc.end_date)
	is_transition = bool(cint(getattr(cycle_doc, "is_transition_cycle", 0)))
	prev_start_day = getattr(cycle_doc, "previous_cycle_start_day", None)
	basis_filter = cycle_doc.billing_basis or "All"

	candidate_contracts = frappe.get_all(
		"Service Contract",
		filters={
			"docstatus": 1,
			"status": ["in", ["Active", "Suspended"]],
			"start_date": ["<=", str(cycle_end)],
		},
		fields=["name", "subscriber"],
		order_by="subscriber asc, name asc",
	)

	period = billing_period(cycle_start, cycle_end, cycle=cycle_doc.name,
		year=cycle_doc.fiscal_year, month=cycle_doc.fiscal_month)

	# Group ALL active/suspended contracts by subscriber so A2 competition always evaluates
	# full subscriber state, while target_set skips already-billed contracts when needed.
	by_subscriber: dict[str, list[str]] = {}
	target_by_subscriber: dict[str, set[str]] = {}
	for row in candidate_contracts:
		by_subscriber.setdefault(row.subscriber, []).append(row.name)
		state = ContractPeriodEvidence(row.name).classify(period, existing_only=True)["state"]
		if state == EXCLUDED:
			continue
		if state != BILLED:
			target_by_subscriber.setdefault(row.subscriber, set()).add(row.name)
		elif not only_pending:
			cycle_doc.append(
				"issues",
				{
					"service_contract": row.name,
					"issue_code": "ALREADY_BILLED",
					"reason": _("Already Billed"),
					"details": _("A Monthly Bill already exists for this cycle."),
				},
			)

	total_gen = Decimal("0")
	count = 0
	pending_count = 0

	collected_issues: list[dict] = []

	for subscriber in sorted(target_by_subscriber.keys()):
		target_set = target_by_subscriber[subscriber]
		if not target_set:
			continue

		sp_name = f"cycle_sub_{count}_{pending_count}"
		batch_issues: list[dict] = []
		batch_pending = 0
		batch_count = 0
		batch_total = Decimal("0")

		try:
			if is_dry_run:
				payloads, sub_issues = evaluate_subscriber_batch(
					subscriber=subscriber,
					contract_names=by_subscriber[subscriber],
					cycle_name=cycle_doc.name,
					cycle_start=cycle_start,
					cycle_end=cycle_end,
					is_transition_cycle=is_transition,
					previous_cycle_start_day=prev_start_day,
					billing_basis_filter=basis_filter,
					target_contract_names=target_set,
					fiscal_year=cycle_doc.fiscal_year,
					fiscal_month=cycle_doc.fiscal_month,
				)
				for iss in sub_issues:
					if iss["issue_code"] not in ("NO_BILLABLE_DAYS", "PERIOD_EXCLUDED"):
						batch_pending += 1
					batch_issues.append(iss)
				for cname in sorted(payloads.keys()):
					batch_total += _dec(payloads[cname]["grand_total"])
					batch_count += 1
			else:
				with isolated_savepoint(sp_name):
					payloads, sub_issues = evaluate_subscriber_batch(
						subscriber=subscriber,
						contract_names=by_subscriber[subscriber],
						cycle_name=cycle_doc.name,
						cycle_start=cycle_start,
						cycle_end=cycle_end,
						is_transition_cycle=is_transition,
						previous_cycle_start_day=prev_start_day,
						billing_basis_filter=basis_filter,
						target_contract_names=target_set,
						fiscal_year=cycle_doc.fiscal_year,
						fiscal_month=cycle_doc.fiscal_month,
					)
					for iss in sub_issues:
						if iss["issue_code"] not in ("NO_BILLABLE_DAYS", "PERIOD_EXCLUDED"):
							batch_pending += 1
						batch_issues.append(iss)
					for cname in sorted(payloads.keys()):
						payload = payloads[cname]
						mb = frappe.new_doc("Monthly Bill")
						mb.service_contract = cname
						mb.fiscal_year = cycle_doc.fiscal_year
						mb.fiscal_month = cycle_doc.fiscal_month
						mb.start_date = cycle_doc.start_date
						mb.end_date = cycle_doc.end_date
						mb.billing_cycle = cycle_doc.name
						mb.posting_date = cycle_doc.posting_date
						mb.flags._precomputed_payload = payload
						mb.insert(ignore_permissions=True)
						mb.submit()
						batch_total += _dec(mb.grand_total)
						batch_count += 1
		except Exception as exc:
			# Savepoint already rolled back DB and discarded any in-memory callbacks/events.
			pending_count += len(target_set)
			for cname in sorted(target_set):
				collected_issues.append(
					{
						"service_contract": cname,
						"issue_code": "EXECUTION_ERROR",
						"reason": _("Execution Error"),
						"details": str(exc),
					}
				)
		else:
			# Publish accumulators only after the subscriber's savepoint succeeded completely.
			total_gen += batch_total
			count += batch_count
			pending_count += batch_pending
			# A fully inactive period is resolved. Keep its explanation available
			# to individual projections without recording a cycle incident.
			collected_issues.extend(iss for iss in batch_issues if iss["issue_code"] != "NO_BILLABLE_DAYS")

	return {
		"total_gen": float(total_gen),
		"count": count,
		"pending_count": pending_count,
		"issues": collected_issues,
	}

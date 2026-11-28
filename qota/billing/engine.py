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
)
from qota.governance.contract_closure import get_currency_quantum
from qota.governance.doctype.service_type.service_type import (
	MissingPolicyRevision,
	get_effective_policy_revision,
)


class BillingIssueError(Exception):
	"""Domain exception describing a contract/service condition that leaves the cycle Pending."""

	def __init__(self, code: str, reason: str, details: str = "", contract_service: str | None = None):
		self.code = code
		self.reason = reason
		self.details = details
		self.contract_service = contract_service
		super().__init__(f"{code}: {reason} ({details})")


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
	if not raw_parts:
		return []
	target = _qround(target_total, quantum)
	if len(raw_parts) == 1:
		return [target]

	step = quantum
	floored: list[Decimal] = []
	remainders: list[tuple[Decimal, int]] = []
	for idx, val in enumerate(raw_parts):
		units = (val / step).to_integral_value(rounding="ROUND_FLOOR")
		fl_val = units * step
		floored.append(fl_val)
		remainders.append((val - fl_val, idx))

	diff_units = int(((target - sum(floored, Decimal("0"))) / step).to_integral_value(rounding=ROUND_HALF_UP))
	if diff_units > 0:
		remainders.sort(key=lambda pair: (-pair[0], pair[1]))
		for i in range(min(diff_units, len(remainders))):
			floored[remainders[i][1]] += step
	elif diff_units < 0:
		remainders.sort(key=lambda pair: (pair[0], -pair[1]))
		for i in range(min(-diff_units, len(remainders))):
			floored[remainders[i][1]] -= step

	return floored


def _calendar_age(birth_date: date, ref_date: date) -> int:
	return ref_date.year - birth_date.year - (
		(ref_date.month, ref_date.day) < (birth_date.month, birth_date.day)
	)


def _iter_dates(start_dt: date, end_dt: date):
	curr = start_dt
	while curr <= end_dt:
		yield curr
		curr += timedelta(days=1)


def resolve_rate_for_day(
	*,
	service_type: str,
	service_category: str,
	contract_service: str,
	billing_basis: str,
	target_date: date,
) -> dict:
	"""
	Resolve the effective confirmed Service Rate for a single day.
	Priority: Individual (contract_service) > Standard (service_category).
	Ignores current Service Rate.status and checks docstatus = 1 historical bounds.
	"""
	t_str = str(target_date)
	indiv_rows = frappe.db.sql(
		"""
		SELECT name, rate_name, rate_scope, service_type, service_category, contract_service,
		       billing_basis, effective_from, effective_to, flat_rate_price, fixed_charge,
		       min_consumption, metered_calculation_method
		FROM `tabService Rate`
		WHERE docstatus = 1
		  AND rate_scope = 'Individual'
		  AND contract_service = %s
		  AND service_type = %s
		  AND billing_basis = %s
		  AND effective_from <= %s
		  AND (effective_to IS NULL OR effective_to >= %s)
		ORDER BY effective_from DESC, creation DESC
		""",
		(contract_service, service_type, billing_basis, t_str, t_str),
		as_dict=True,
	)
	if len(indiv_rows) > 1:
		raise BillingIssueError(
			"RATE_AMBIGUOUS",
			_("Ambiguous Individual Service Rates"),
			_("Multiple Individual rates match {0} on {1}: {2}").format(
				contract_service, formatdate(target_date), ", ".join(r.name for r in indiv_rows)
			),
			contract_service=contract_service,
		)
	if indiv_rows:
		return indiv_rows[0]

	std_rows = frappe.db.sql(
		"""
		SELECT name, rate_name, rate_scope, service_type, service_category, contract_service,
		       billing_basis, effective_from, effective_to, flat_rate_price, fixed_charge,
		       min_consumption, metered_calculation_method
		FROM `tabService Rate`
		WHERE docstatus = 1
		  AND rate_scope = 'Standard'
		  AND service_category = %s
		  AND service_type = %s
		  AND billing_basis = %s
		  AND effective_from <= %s
		  AND (effective_to IS NULL OR effective_to >= %s)
		ORDER BY effective_from DESC, creation DESC
		""",
		(service_category, service_type, billing_basis, t_str, t_str),
		as_dict=True,
	)
	if not std_rows:
		raise BillingIssueError(
			"RATE_MISSING",
			_("Missing Service Rate"),
			_("No confirmed {0} rate found for category {1} on {2}.").format(
				_(billing_basis), service_category, formatdate(target_date)
			),
			contract_service=contract_service,
		)

	latest_eff = std_rows[0].effective_from
	same_start = [r for r in std_rows if r.effective_from == latest_eff]
	if len(same_start) > 1:
		raise BillingIssueError(
			"RATE_AMBIGUOUS",
			_("Ambiguous Standard Service Rates"),
			_("Multiple Standard rates share effective date {0} for {1}: {2}").format(
				formatdate(latest_eff), service_category, ", ".join(r.name for r in same_start)
			),
			contract_service=contract_service,
		)
	return std_rows[0]


def _reconstruct_service_days(
	cs_doc,
	cycle_start: date,
	cycle_end: date,
) -> list[dict]:
	"""
	Reconstruct active days in [cycle_start, cycle_end] from Contract Service History.
	Activation & Reconnection days are included; Suspension & Termination days are excluded.
	"""
	if cint(cs_doc.has_ambiguous_history):
		raise BillingIssueError(
			"AMBIGUOUS_HISTORY",
			_("Ambiguous Contract Service History"),
			cs_doc.ambiguity_notes or _("Service {0} is marked as having ambiguous history.").format(cs_doc.name),
			contract_service=cs_doc.name,
		)

	if cs_doc.status == "Pending Activation":
		return []

	history = sorted(cs_doc.plan_history or [], key=lambda r: cint(r.sequence_no))
	if not history:
		raise BillingIssueError(
			"AMBIGUOUS_HISTORY",
			_("Missing Contract Service History"),
			_("Service {0} has no history records to establish active days.").format(cs_doc.name),
			contract_service=cs_doc.name,
		)

	for row in history:
		r_start = getdate(row.effective_from) if row.effective_from else None
		r_end = getdate(row.effective_to) if row.effective_to else None
		intersects = (r_start is None or r_start <= cycle_end) and (r_end is None or r_end >= cycle_start)
		if intersects and (not cint(row.is_accredited) or row.operational_status == "Unknown"):
			raise BillingIssueError(
				"AMBIGUOUS_HISTORY",
				_("Unaccredited Service Interval"),
				_("Service {0} contains an unaccredited or Unknown history interval.").format(cs_doc.name),
				contract_service=cs_doc.name,
			)

	active_days: list[dict] = []
	for day in _iter_dates(cycle_start, cycle_end):
		# Pick the latest history row (in sequence_no ASC) covering `day`
		covering = None
		for row in history:
			if not row.effective_from:
				continue
			r_start = getdate(row.effective_from)
			r_end = getdate(row.effective_to) if row.effective_to else None
			if r_start <= day and (r_end is None or day <= r_end):
				covering = row
		if covering and covering.operational_status == "Active":
			active_days.append(
				{
					"date": day,
					"service_category": covering.service_category or cs_doc.service_category,
					"billing_basis": covering.billing_basis or cs_doc.billing_basis,
					"meter_id": covering.meter_id or cs_doc.meter_id,
				}
			)

	return active_days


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

	last_metered_day = metered_days[-1]["date"]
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

	# If service was Metered on cycle_end, Periodic reading is mandatory unless closed by end-day Suspension/Termination
	still_active_on_end = metered_days[-1]["date"] == cycle_end
	closing_types = {"Suspension Cut", "Termination Final", "Meter Replacement Final"}
	has_end_closing_op = any(
		r.reading_type in closing_types and getdate(r.reading_date) >= last_metered_day
		for r in op_rows
	)

	if still_active_on_end and not periodic_row and not projection_mode:
		raise BillingIssueError(
			"MISSING_READING",
			_("Missing Reading"),
			_("Required Periodic Meter Reading missing for service {0}.").format(cs_doc.name),
			contract_service=cs_doc.name,
		)

	if not still_active_on_end and not periodic_row and not has_end_closing_op and not projection_mode:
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


def _price_metered_consumption(total_m3: Decimal, rate: dict) -> Decimal:
	"""Price `total_m3` against a Metered Service Rate using Progressive Tiered or Block Reached."""
	min_m3 = _dec(rate.get("min_consumption") or 0)
	excess_m3 = total_m3 - min_m3
	if excess_m3 <= Decimal("0"):
		return Decimal("0")

	ranges = frappe.get_all(
		"Service Rate Consumption Range",
		filters={"parent": rate["name"], "parenttype": "Service Rate"},
		fields=["from_unit", "to_unit", "price_per_unit"],
		order_by="idx asc",
	)
	if not ranges:
		return Decimal("0")

	method = rate.get("metered_calculation_method") or "Progressive Tiered"
	if method == "Block Reached":
		chosen_price = Decimal("0")
		for r in ranges:
			f_unit = _dec(r.from_unit)
			t_unit = _dec(r.to_unit) if _dec(r.to_unit) > Decimal("0") else None
			if total_m3 >= f_unit and (t_unit is None or total_m3 <= t_unit):
				chosen_price = _dec(r.price_per_unit)
				break
			if t_unit is not None and total_m3 > t_unit:
				chosen_price = _dec(r.price_per_unit)
		return excess_m3 * chosen_price

	# Progressive Tiered
	remaining = excess_m3
	prev_limit = min_m3
	total_cost = Decimal("0")
	for r in ranges:
		if remaining <= Decimal("0"):
			break
		f_unit = _dec(r.from_unit)
		t_unit = _dec(r.to_unit) if _dec(r.to_unit) > Decimal("0") else None
		# Bridge discrete 1-unit offset (e.g. min=15, tier from_unit=16) seamlessly
		tier_floor = prev_limit if (f_unit - prev_limit) <= Decimal("1") else max(f_unit, min_m3)
		if tier_floor > prev_limit and total_m3 <= tier_floor:
			break
		if t_unit is None:
			tier_m3 = remaining
		else:
			span = max(Decimal("0"), t_unit - tier_floor)
			tier_m3 = min(remaining, span)
		total_cost += tier_m3 * _dec(r.price_per_unit)
		remaining -= tier_m3
		if t_unit is not None:
			prev_limit = t_unit
	return total_cost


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
) -> list[dict]:
	"""
	Compute rounded Decimal gross line items for a single Contract Service, respecting:
	- Daily policy & rate lookups
	- Transition period reference slices even under Full Charge
	- Multi-revision incomplete period evaluation (A1)
	- Exact metered consumption pricing weighted by active days without consumption proration
	- Largest Remainder reconciliation across sub-segments
	"""
	if not active_days:
		return []

	total_cycle_days = (cycle_end - cycle_start).days + 1
	d_total = len(active_days)
	is_incomplete_service = d_total < total_cycle_days

	ref_slices: list[dict] = []
	day_to_slice: dict[date, dict] = {}
	if is_transition_cycle:
		ref_start_day = cint(previous_cycle_start_day or 1)
		ref_slices = build_ordinary_reference_slices(cycle_start, cycle_end, ref_start_day)
		for sl in ref_slices:
			for d in _iter_dates(sl["slice_start"], sl["slice_end"]):
				day_to_slice[d] = sl

	total_m3, reading_names = _get_service_consumption_and_reading(
		cs_doc, active_days, cycle_name, cycle_start, cycle_end, projection_mode=projection_mode
	)
	metered_day_count = sum(1 for d in active_days if d["billing_basis"] == "Metered")

	# Annotate every active day with effective Policy Revision and Service Rate
	annotated: list[dict] = []
	policy_cache: dict[tuple[str, date], dict] = {}
	rate_cache: dict[tuple[str, str, str, date], dict] = {}
	for d_info in active_days:
		day = d_info["date"]
		p_key = (cs_doc.service_type, day)
		if p_key not in policy_cache:
			try:
				policy_cache[p_key] = get_effective_policy_revision(cs_doc.service_type, day)
			except MissingPolicyRevision as exc:
				raise BillingIssueError(
					"POLICY_MISSING",
					_("Missing Service Type Policy Revision"),
					str(exc),
					contract_service=cs_doc.name,
				) from exc
		policy = policy_cache[p_key]

		r_key = (cs_doc.service_type, d_info["service_category"], d_info["billing_basis"], day)
		if r_key not in rate_cache:
			rate_cache[r_key] = resolve_rate_for_day(
				service_type=cs_doc.service_type,
				service_category=d_info["service_category"],
				contract_service=cs_doc.name,
				billing_basis=d_info["billing_basis"],
				target_date=day,
			)
		rate = rate_cache[r_key]
		annotated.append({**d_info, "policy": policy, "rate": rate})

	# Group contiguous days with identical (policy_revision, service_rate, billing_basis, service_category)
	subsegments: list[dict] = []
	for item in annotated:
		key = (
			item["policy"]["name"],
			item["rate"]["name"],
			item["billing_basis"],
			item["service_category"],
		)
		if not subsegments or subsegments[-1]["key"] != key or item["date"] != subsegments[-1]["days"][-1] + timedelta(days=1):
			subsegments.append(
				{
					"key": key,
					"policy": item["policy"],
					"rate": item["rate"],
					"billing_basis": item["billing_basis"],
					"service_category": item["service_category"],
					"days": [item["date"]],
				}
			)
		else:
			subsegments[-1]["days"].append(item["date"])

	raw_amounts: list[Decimal] = []
	segment_meta: list[dict] = []

	for seg in subsegments:
		policy = seg["policy"]
		rate = seg["rate"]
		seg_days: list[date] = seg["days"]
		d_s = len(seg_days)
		basis = seg["billing_basis"]

		base_monthly = _dec(rate["flat_rate_price"]) if basis == "Flat Rate" else _dec(rate["fixed_charge"])
		if is_transition_cycle:
			full_cycle_equiv = sum(
				(base_monthly * _dec(sl["overlap_days"]) / _dec(sl["ordinary_days"]) for sl in ref_slices),
				Decimal("0"),
			)
			ref_days_display = sum(sl["ordinary_days"] for sl in ref_slices)
		else:
			full_cycle_equiv = base_monthly
			ref_days_display = total_cycle_days

		if not is_incomplete_service:
			if is_transition_cycle:
				fixed_raw = sum(
					(base_monthly / _dec(day_to_slice[d]["ordinary_days"]) for d in seg_days),
					Decimal("0"),
				)
				charge_mode = "Transition"
			else:
				fixed_raw = full_cycle_equiv * _dec(d_s) / _dec(d_total)
				charge_mode = "Full Charge" if basis == "Flat Rate" else "Metered"
		else:
			inc_policy = policy.get("incomplete_period_policy") or "Full Charge"
			if inc_policy == "Full Charge":
				fixed_raw = full_cycle_equiv * _dec(d_s) / _dec(d_total)
				charge_mode = "Transition" if is_transition_cycle else "Full Charge"
			elif inc_policy == "Minimum Days Threshold":
				threshold = cint(policy.get("incomplete_period_threshold_days") or 0)
				if d_total >= threshold:
					fixed_raw = full_cycle_equiv * _dec(d_s) / _dec(d_total)
					charge_mode = "Minimum Days Threshold"
				else:
					fixed_raw = Decimal("0")
					charge_mode = "Below Threshold"
			elif inc_policy == "Proportional With Full Threshold":
				threshold = cint(policy.get("incomplete_period_threshold_days") or 0)
				if d_total >= threshold:
					fixed_raw = full_cycle_equiv * _dec(d_s) / _dec(d_total)
					charge_mode = "Full Charge"
				else:
					if is_transition_cycle:
						fixed_raw = sum(
							(base_monthly / _dec(day_to_slice[d]["ordinary_days"]) for d in seg_days),
							Decimal("0"),
						)
					else:
						fixed_raw = base_monthly * _dec(d_s) / _dec(total_cycle_days)
					charge_mode = "Prorate"
			else:  # Proportional
				if is_transition_cycle:
					fixed_raw = sum(
						(base_monthly / _dec(day_to_slice[d]["ordinary_days"]) for d in seg_days),
						Decimal("0"),
					)
				else:
					fixed_raw = base_monthly * _dec(d_s) / _dec(total_cycle_days)
				charge_mode = "Prorate"

		var_raw = Decimal("0")
		seg_consumption = 0.0
		if basis == "Metered" and metered_day_count > 0:
			var_total = _price_metered_consumption(total_m3, rate)
			var_raw = var_total * _dec(d_s) / _dec(metered_day_count)
			seg_consumption = float(total_m3)
			if charge_mode in ("Full Charge", "Transition") and basis == "Metered":
				charge_mode = "Metered"

		raw_total = fixed_raw + var_raw
		raw_amounts.append(raw_total)

		st_label = frappe.db.get_value("Service Type", cs_doc.service_type, "service_name") or cs_doc.service_type
		desc = f"{st_label} - {seg['service_category']} ({rate['rate_name']})"
		if basis == "Metered":
			desc = f"{desc} [{float(total_m3):g} m³]"
		if d_s < total_cycle_days or is_transition_cycle:
			desc = f"{desc} ({d_s}/{total_cycle_days}d)"

		segment_meta.append(
			{
				"description": desc,
				"contract_service": cs_doc.name,
				"service_type": cs_doc.service_type,
				"service_category": seg["service_category"],
				"billing_basis": basis,
				"service_rate": rate["name"],
				"rate_scope": rate["rate_scope"],
				"policy_revision": policy["name"],
				"segment_start": str(seg_days[0]),
				"segment_end": str(seg_days[-1]),
				"active_days": d_s,
				"reference_days": ref_days_display,
				"consumption_m3": seg_consumption,
				"meter_reading": reading_names[-1] if basis == "Metered" and reading_names else None,
				"meter_readings": reading_names if basis == "Metered" else [],
				"allow_discounts": cint(policy.get("allow_discounts")),
				"charge_mode": charge_mode,
			}
		)

	target_service_total = _qround(sum(raw_amounts, Decimal("0")), quantum)
	reconciled = reconcile_largest_remainder(raw_amounts, target_service_total, quantum)
	for meta, amt in zip(segment_meta, reconciled):
		meta["gross_amount"] = amt

	return segment_meta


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


def _service_discount_amounts(lines: list[dict], rules: list[dict], quantum: Decimal) -> list[Decimal]:
	"""Apply percentages on their common base, then each fixed rule once per service."""
	gross = [_qround(_dec(line["gross_amount"]), quantum) for line in lines]
	discounts = [Decimal(0)] * len(lines)
	groups = {}
	for i, line in enumerate(lines):
		if cint(line.get("allow_discounts")) and gross[i] > 0:
			groups.setdefault(line.get("contract_service") or i, []).append(i)

	service_rules = [r for r in rules if r.get("application_scope") == "Service"]
	for indices in groups.values():
		percentages = {i: Decimal(0) for i in indices}
		fixed = []
		for rule in service_rules:
			matching = [i for i in indices if all(
				not rule.get(field) or rule[field] == lines[i].get(field)
				for field in ("service_type", "service_category")
			)]
			if rule["discount_type"] == "Percentage":
				for i in matching:
					percentages[i] += _dec(rule["discount_percentage"])
			elif matching:
				fixed.append((matching, rule))
		raw = [gross[i] * min(percentages[i], 100) / 100 for i in indices]
		for i, value in zip(indices, reconcile_largest_remainder(raw, sum(raw), quantum)):
			discounts[i] = value

		# Apply narrowly scoped rules first so a general service rule can use the remaining lines.
		for matching, rule in sorted(fixed, key=lambda pair: (len(pair[0]), pair[1]["name"])):
			bases = [gross[i] - discounts[i] for i in matching]
			base = sum(bases)
			if base:
				amount = min(base, _qround(_dec(rule["fixed_amount"]), quantum))
				parts = [amount * part / base for part in bases]
				for i, value in zip(matching, reconcile_largest_remainder(parts, amount, quantum)):
					discounts[i] += value
	return discounts


def compute_discount_totals(
	service_lines: list[dict],
	selected_rules: list[dict],
	quantum: Decimal = Decimal("0.01"),
) -> dict:
	"""
	Execute the exact seven-step discount & rounding pipeline in pure Decimal:
	  1. Gross service amounts + allow_discounts eligibility flag.
	  2. Service-scoped discounts (Percentage additive, then Fixed Amount; floored at 0).
	  3. Net service subtotal.
	  4. General eligible base (net of allow_discounts == 1 lines).
	  5. General Percentage discounts on general eligible base.
	  6. General Fixed Amount discounts on total remaining invoice net (independent of allow_discounts).
	  7. Final non-negative grand_total >= 0.00.
	"""
	line_outputs: list[dict] = []
	gross_services_total = Decimal("0")
	service_discounts_total = Decimal("0")

	per_line_discounts = _service_discount_amounts(service_lines, selected_rules, quantum)
	for line, svc_discount in zip(service_lines, per_line_discounts):
		gross = _qround(_dec(line["gross_amount"]), quantum)
		gross_services_total += gross
		eligible = cint(line.get("allow_discounts")) == 1

		net_line = max(Decimal("0"), gross - svc_discount)
		service_discounts_total += svc_discount
		line_outputs.append(
			{
				**line,
				"gross_amount": float(gross),
				"service_discount_amount": float(svc_discount),
				"amount": float(net_line),
				"_net_dec": net_line,
				"_gross_dec": gross,
				"_eligible": eligible,
			}
		)

	net_services_subtotal = sum((x["_net_dec"] for x in line_outputs), Decimal("0"))
	general_eligible_base = sum((x["_net_dec"] for x in line_outputs if x["_eligible"]), Decimal("0"))

	gen_pct_rules = [
		r for r in selected_rules
		if (r.get("application_scope") or "General") == "General" and r.get("discount_type") == "Percentage"
	]
	gen_pct = min(sum((_dec(r.get("discount_percentage")) for r in gen_pct_rules), Decimal("0")), Decimal("100"))
	gen_pct_amt = min(general_eligible_base, _qround(general_eligible_base * gen_pct / Decimal("100"), quantum))
	total_after_gen_pct = max(Decimal("0"), net_services_subtotal - gen_pct_amt)

	gen_fixed_rules = [
		r for r in selected_rules
		if (r.get("application_scope") or "General") == "General" and r.get("discount_type") == "Fixed Amount"
	]
	gen_fixed = sum((_dec(r.get("fixed_amount")) for r in gen_fixed_rules), Decimal("0"))
	gen_fixed_amt = min(total_after_gen_pct, _qround(gen_fixed, quantum))
	grand_total = max(Decimal("0"), total_after_gen_pct - gen_fixed_amt)

	has_general_fixed = any(
		(r.get("application_scope") or "General") == "General" and r.get("discount_type") == "Fixed Amount"
		for r in selected_rules
	)
	applicable_eligible_base = total_after_gen_pct if has_general_fixed else general_eligible_base

	total_discount_applied = gross_services_total - grand_total

	for x in line_outputs:
		x.pop("_net_dec", None)
		x.pop("_gross_dec", None)
		x.pop("_eligible", None)

	return {
		"items": line_outputs,
		"gross_services_total": float(gross_services_total),
		"service_discounts_total": float(service_discounts_total),
		"net_services_subtotal": float(net_services_subtotal),
		"general_eligible_base": float(general_eligible_base),
		"general_pct_discount_amount": float(gen_pct_amt),
		"general_fixed_discount_amount": float(gen_fixed_amt),
		"total_discount_applied": float(total_discount_applied),
		"applicable_eligible_base": applicable_eligible_base,
		"grand_total": float(grand_total),
		"selected_rules": [
			{
				"name": r["name"],
				"discount_name": r.get("discount_name"),
				"application_scope": r.get("application_scope") or "General",
				"discount_type": r.get("discount_type"),
			}
			for r in selected_rules
		],
	}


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


def _evaluate_contract_gross_lines(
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
		try:
			lines, active_days_count = _evaluate_contract_gross_lines(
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
			["is_transition_cycle", "previous_cycle_start_day"],
			as_dict=True,
		)
		if cycle_meta:
			is_transition = bool(cint(cycle_meta.is_transition_cycle))
			prev_start_day = cycle_meta.previous_cycle_start_day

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

	already_billed = {
		r[0]
		for r in frappe.db.sql(
			"""
			SELECT DISTINCT service_contract
			FROM `tabMonthly Bill`
			WHERE billing_cycle = %s AND docstatus != 2
			FOR UPDATE
			""",
			(cycle_doc.name,),
		)
	}

	# Group ALL active/suspended contracts by subscriber so A2 competition always evaluates
	# full subscriber state, while target_set skips already-billed contracts when needed.
	by_subscriber: dict[str, list[str]] = {}
	target_by_subscriber: dict[str, set[str]] = {}
	for row in candidate_contracts:
		by_subscriber.setdefault(row.subscriber, []).append(row.name)
		if row.name not in already_billed:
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

	for subscriber in sorted(target_by_subscriber.keys()):
		target_set = target_by_subscriber[subscriber]
		if not target_set:
			continue

		sp_name = f"cycle_sub_{count}_{pending_count}"
		if not is_dry_run:
			frappe.db.savepoint(sp_name)
		try:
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
			)
			for iss in sub_issues:
				if iss["issue_code"] != "NO_BILLABLE_DAYS":
					pending_count += 1
				cycle_doc.append("issues", iss)

			for cname in sorted(payloads.keys()):
				payload = payloads[cname]
				if is_dry_run:
					total_gen += _dec(payload["grand_total"])
					count += 1
					continue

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
				total_gen += _dec(mb.grand_total)
				count += 1

			if not is_dry_run:
				frappe.db.release_savepoint(sp_name)
		except Exception as exc:
			if not is_dry_run:
				frappe.db.rollback(save_point=sp_name)
			pending_count += len(target_set)
			for cname in sorted(target_set):
				cycle_doc.append(
					"issues",
					{
						"service_contract": cname,
						"issue_code": "EXECUTION_ERROR",
						"reason": _("Execution Error"),
						"details": str(exc),
					},
				)

	if is_dry_run:
		cycle_doc.save(ignore_permissions=True)
	else:
		# Persist updated diagnostic issues table on submitted Billing Cycle cleanly
		frappe.db.delete("Billing Cycle Issue", {"parent": cycle_doc.name, "parenttype": "Billing Cycle"})
		for idx, iss in enumerate(cycle_doc.issues or [], start=1):
			iss.parent = cycle_doc.name
			iss.parenttype = "Billing Cycle"
			iss.parentfield = "issues"
			iss.idx = idx
			iss.db_insert()

	return {
		"total_gen": float(total_gen),
		"count": count,
		"pending_count": pending_count,
	}

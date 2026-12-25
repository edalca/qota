# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, formatdate, getdate, now_datetime

from qota.billing.doctype.billing_settings.billing_settings import build_ordinary_reference_slices
from qota.common.money import reconcile_additive_largest_remainder
from qota.common.transactions import DocumentWithProtectedChildren, block_document_rename, validate_child_row_provenance
from qota.service_management.doctype.service_category.service_category import require_category_member
from qota.service_management.doctype.service_type.service_type import (
	MissingPolicyRevision,
	get_effective_policy_revision,
)
from qota.common.transactions import block_finalized_document_trash


class ServiceRateResolutionError(Exception):
	"""Raised by Service Rate when a rate is missing or ambiguous for a target date."""

	def __init__(self, code: str, reason: str, details: str = "", contract_service: str | None = None):
		self.code = code
		self.reason = reason
		self.details = details
		self.contract_service = contract_service
		super().__init__(f"{code}: {reason} ({details})")


def _dec(val) -> Decimal:
	return Decimal(str(val if val is not None else 0))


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
	"""Resolve the effective confirmed Service Rate for a single day.

	Priority: Individual (contract_service / service_contract) > Standard (service_category).
	Ignores current Service Rate.status and checks docstatus = 1 historical bounds.
	"""
	t_str = str(target_date)
	indiv_rows = frappe.db.sql(
		"""
		SELECT name, rate_name, rate_scope, service_type, service_category, contract_service,
		       retroactive_confirmed, billing_basis, effective_from, effective_to, flat_rate_price, fixed_charge,
		       min_consumption, metered_calculation_method
		FROM `tabService Rate`
		WHERE docstatus = 1
		  AND rate_scope = 'Individual'
		  AND (contract_service = %s OR
		       (COALESCE(contract_service, '') = '' AND service_contract = %s))
		  AND service_type = %s
		  AND billing_basis = %s
		  AND effective_from <= %s
		  AND (effective_to IS NULL OR effective_to >= %s)
		ORDER BY effective_from DESC, creation DESC
		""",
		(contract_service, service_contract, service_type, billing_basis, t_str, t_str),
		as_dict=True,
	)
	if len(indiv_rows) > 1 and (
		indiv_rows[0].effective_from == indiv_rows[1].effective_from
		or not cint(indiv_rows[0].get("retroactive_confirmed"))
	):
		raise ServiceRateResolutionError(
			"RATE_AMBIGUOUS",
			_("Ambiguous Individual Service Rates"),
			_("Multiple Individual rates match {0} on {1}: {2}").format(
				contract_service, formatdate(target_date), ", ".join(r.name for r in indiv_rows)
			),
			contract_service=contract_service,
		)
	if indiv_rows:
		return indiv_rows[0]
	if requires_individual_rate:
		raise ServiceRateResolutionError(
			"RATE_MISSING",
			_("Missing Service Rate"),
			_("Service {0} requires a confirmed individual rate on {1}.").format(
				service_type, formatdate(target_date)
			),
			contract_service=contract_service,
		)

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
		raise ServiceRateResolutionError(
			"RATE_MISSING",
			_("Missing Service Rate"),
			_("No confirmed {0} rate found for service {1} in category {2} on {3}.").format(
				_(billing_basis), service_type, service_category, formatdate(target_date)
			),
			contract_service=contract_service,
		)

	latest_eff = std_rows[0].effective_from
	same_start = [r for r in std_rows if r.effective_from == latest_eff]
	if len(same_start) > 1:
		raise ServiceRateResolutionError(
			"RATE_AMBIGUOUS",
			_("Ambiguous Standard Service Rates"),
			_("Multiple Standard rates share effective date {0} for {1}: {2}").format(
				formatdate(latest_eff), service_category, ", ".join(r.name for r in same_start)
			),
			contract_service=contract_service,
		)
	return std_rows[0]


def price_metered_consumption(total_m3: Decimal, rate: dict) -> Decimal:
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


def _iter_dates_local(start: date, end: date):
	cursor = start
	while cursor <= end:
		yield cursor
		cursor += timedelta(days=1)


def price_service_subsegments(
	*,
	cs_doc,
	active_days: list[dict],
	cycle_start: date,
	cycle_end: date,
	is_transition_cycle: bool,
	previous_cycle_start_day: int | None,
	quantum: Decimal,
	total_m3: Decimal,
	reading_names: list[str],
	historical_pricing: dict | None = None,
	rate_resolver=None,
	policy_resolver=None,
) -> list[dict]:
	"""Price contiguous service subsegments using Service Rate and Service Type Policy Revision."""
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
			for d in _iter_dates_local(sl["slice_start"], sl["slice_end"]):
				day_to_slice[d] = sl

	metered_day_count = sum(1 for d in active_days if d["billing_basis"] == "Metered")
	resolve_rate_fn = rate_resolver or resolve_rate_for_day
	resolve_policy_fn = policy_resolver or get_effective_policy_revision

	annotated: list[dict] = []
	policy_cache: dict[tuple[str, date], dict] = {}
	rate_cache: dict[tuple[str, str, str, date], dict] = {}
	for d_info in active_days:
		day = d_info["date"]
		if historical_pricing is not None:
			annotated.append({**d_info, **historical_pricing[day]})
			continue
		p_key = (cs_doc.service_type, day)
		if p_key not in policy_cache:
			try:
				policy_cache[p_key] = resolve_policy_fn(cs_doc.service_type, day)
			except MissingPolicyRevision as exc:
				raise ServiceRateResolutionError(
					"POLICY_MISSING",
					_("Missing Service Type Policy Revision"),
					str(exc),
					contract_service=cs_doc.name,
				) from exc
		policy = policy_cache[p_key]

		r_key = (cs_doc.service_type, d_info["service_category"], d_info["billing_basis"], day)
		if r_key not in rate_cache:
			rate_cache[r_key] = resolve_rate_fn(
				service_type=cs_doc.service_type,
				service_category=d_info["service_category"],
				contract_service=cs_doc.name,
				service_contract=cs_doc.service_contract,
				requires_individual_rate=bool(d_info.get("requires_individual_rate")),
				billing_basis=d_info["billing_basis"],
				target_date=day,
			)
		rate = rate_cache[r_key]
		annotated.append({**d_info, "policy": policy, "rate": rate})

	subsegments: list[dict] = []
	for item in annotated:
		key = (
			item["policy"]["name"],
			item["rate"]["name"],
			item["billing_basis"],
			item["service_category"],
		)
		if (
			not subsegments
			or subsegments[-1]["key"] != key
			or item["date"] != subsegments[-1]["days"][-1] + timedelta(days=1)
		):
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
			else:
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
			var_total = price_metered_consumption(total_m3, rate)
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

	target_service_total = sum(raw_amounts, Decimal("0")).quantize(quantum, rounding=ROUND_HALF_UP)
	reconciled = reconcile_additive_largest_remainder(raw_amounts, target_service_total, quantum)
	for meta, amt in zip(segment_meta, reconciled):
		meta["gross_amount"] = amt

	return segment_meta


def get_affected_monthly_bills(service_rate) -> list[dict]:
	"""Identify invoices intersecting the newly established rate's historical scope."""
	if isinstance(service_rate, str):
		service_rate = frappe.get_doc("Service Rate", service_rate)
	if not service_rate.effective_from or not service_rate.billing_basis:
		return []
	scope = service_rate.rate_scope or "Standard"
	individual = scope == "Individual"
	contract = service_rate.service_contract if individual else None
	service = service_rate.contract_service if individual else None
	if individual and not contract and service:
		contract = frappe.db.get_value("Contract Service", service, "service_contract")
	category = service_rate.service_category if not individual else None
	if not (contract or category):
		return []
	end = getdate(service_rate.effective_to) if service_rate.effective_to else None
	rates = _lock_rate_key(scope, service_rate.service_type, service_rate.billing_basis, contract or category)
	next_starts = [
		getdate(rate.effective_from) for rate in rates
		if rate.docstatus == 1 and rate.effective_from and getdate(rate.effective_from) > getdate(service_rate.effective_from)
	]
	if next_starts:
		boundary = getdate(add_days(min(next_starts), -1))
		end = min(end, boundary) if end else boundary
	params = {
		"category": category, "service": service, "contract": contract, "scope": scope,
		"type": service_rate.service_type, "basis": service_rate.billing_basis,
		"start": getdate(service_rate.effective_from), "end": end or getdate("9999-12-31"),
	}

	return frappe.db.sql(
		"""
		SELECT DISTINCT bill.name, bill.service_contract, bill.billing_cycle, bill.fiscal_year,
		                bill.fiscal_month, bill.start_date, bill.end_date
		FROM `tabMonthly Bill` bill
		WHERE bill.docstatus = 1 AND bill.end_date >= %(start)s AND bill.start_date <= %(end)s
		  AND (EXISTS (
		      SELECT 1 FROM `tabMonthly Bill Item` item
		      WHERE item.parent = bill.name AND item.parenttype = 'Monthly Bill'
		        AND item.service_type = %(type)s AND item.billing_basis = %(basis)s
		        AND ((%(scope)s = 'Individual' AND bill.service_contract = %(contract)s
		              AND (%(service)s IS NULL OR item.contract_service = %(service)s))
		             OR (%(scope)s = 'Standard' AND item.service_category = %(category)s
		                 AND COALESCE(item.rate_scope, '') != 'Individual'))
		        AND COALESCE(item.segment_end, bill.end_date) >= %(start)s
		        AND COALESCE(item.segment_start, bill.start_date) <= %(end)s
		  ) OR (
		      (%(scope)s = 'Standard' OR bill.service_contract = %(contract)s)
		      AND EXISTS (
		          SELECT 1 FROM `tabContract Service` legacy_service
		          JOIN `tabContract Service History` history ON history.parent = legacy_service.name
		          WHERE legacy_service.service_contract = bill.service_contract
		            AND legacy_service.service_type = %(type)s AND history.billing_basis = %(basis)s
		            AND (%(service)s IS NULL OR legacy_service.name = %(service)s)
		            AND (%(scope)s = 'Individual' OR history.service_category = %(category)s)
		            AND history.effective_from <= LEAST(bill.end_date, %(end)s)
		            AND COALESCE(history.effective_to, bill.end_date) >= GREATEST(bill.start_date, %(start)s)
		      )
		      AND NOT EXISTS (
		          SELECT 1 FROM `tabMonthly Bill Item` historic
		          WHERE historic.parent = bill.name AND historic.parenttype = 'Monthly Bill'
		            AND COALESCE(historic.contract_service, '') != ''
		      )
		  ))
		ORDER BY bill.service_contract, bill.start_date, bill.name
		""",
		params, as_dict=True,
	)


@frappe.whitelist(methods=["POST"])
def preview_rate_retroactivity(rate) -> dict:
	"""Tell the editing user whether the proposed validity needs explicit confirmation."""
	frappe.has_permission("Service Rate", "create", throw=True)
	frappe.has_permission("Monthly Bill", "read", throw=True)
	values = frappe.parse_json(rate)
	if not isinstance(values, dict):
		frappe.throw(_("Invalid Service Rate data."))
	doc = frappe.new_doc("Service Rate")
	for field in ("rate_scope", "service_type", "service_category", "contract_service", "service_contract", "billing_basis",
		"effective_from", "effective_to"):
		doc.set(field, values.get(field))
	doc.rate_scope = doc.rate_scope or "Standard"
	doc.resolve_scope_and_service_type()
	if doc.rate_scope == "Standard":
		frappe.has_permission("Service Category", "read", doc=doc.service_category, throw=True)
	else:
		frappe.has_permission("Service Contract", "read", doc=doc.service_contract, throw=True)
	return {"requires_confirmation": bool(get_affected_monthly_bills(doc))}


def _lock_rate_key(rate_scope: str, service_type: str, billing_basis: str, key_value: str) -> list[dict]:
	"""Lock existing rates sharing the exact scope/key/modality tuple."""
	target = (
		"COALESCE(NULLIF(service_contract, ''), (SELECT cs.service_contract FROM `tabContract Service` cs "
		"WHERE cs.name = `tabService Rate`.contract_service)) = %s"
		if rate_scope == "Individual" else "service_category = %s"
	)
	return frappe.db.sql(
		f"""
		SELECT name, effective_from, effective_to, docstatus
		FROM `tabService Rate`
		WHERE rate_scope = %s
		  AND service_type = %s
		  AND billing_basis = %s
		  AND {target}
		  AND docstatus != 2
		ORDER BY effective_from ASC, creation ASC
		FOR UPDATE
		""",
		(rate_scope, service_type, billing_basis, key_value),
		as_dict=True,
	)


@frappe.whitelist(methods=["POST"])
def end_individual_rate(rate_name: str, effective_to: str, reason: str) -> dict:
	"""Controlled action to terminate an Individual Service Rate agreement cleanly on a given date."""
	if not any(r in frappe.get_roles() for r in ("System Manager", "Billing Manager")):
		frappe.throw(_("Only Billing Manager or System Manager can end a rate agreement."), frappe.PermissionError)

	clean_reason = (reason or "").strip()
	if not clean_reason:
		frappe.throw(_("A Reason is required to end a rate agreement."))

	frappe.has_permission("Service Rate", "write", rate_name, throw=True)
	frappe.db.sql("SELECT name FROM `tabService Rate` WHERE name = %s FOR UPDATE", (rate_name,))
	doc = frappe.get_doc("Service Rate", rate_name)
	if doc.docstatus != 1:
		frappe.throw(_("Only submitted Service Rates can be ended."))
	if doc.rate_scope != "Individual":
		frappe.throw(_("End Rate Agreement applies only to Individual rate agreements."))

	end_dt = getdate(effective_to)
	if end_dt < getdate(doc.effective_from):
		frappe.throw(_("Effective To cannot precede Effective From ({0}).").format(formatdate(doc.effective_from)))

	# Reject truncating before any already-billed day using this Individual rate
	billed = frappe.db.sql(
		"""
		SELECT mb.name, COALESCE(mbi.segment_end, mb.end_date) AS billed_until
		FROM `tabMonthly Bill Item` mbi
		JOIN `tabMonthly Bill` mb ON mb.name = mbi.parent
		WHERE mb.docstatus = 1
		  AND mbi.service_rate = %s
		  AND COALESCE(mbi.segment_end, mb.end_date) > %s
		LIMIT 1
		""",
		(doc.name, str(end_dt)),
		as_dict=True,
	)
	if billed:
		frappe.throw(
			_("Cannot set Effective To before {0} because Monthly Bill {1} already used this rate.").format(
				formatdate(billed[0].billed_until), billed[0].name
			)
		)

	frappe.flags.allow_controlled_rate_end = True
	try:
		doc.effective_to = str(end_dt)
		doc.ended_by = frappe.session.user
		doc.ended_at = now_datetime()
		doc.end_reason = clean_reason
		doc.save()
		doc.add_comment(
			"Info",
			_("Rate agreement ended on {0} by {1}. Reason: {2}").format(
				formatdate(end_dt), frappe.session.user, clean_reason
			),
		)
	finally:
		frappe.flags.allow_controlled_rate_end = False

	return {
		"name": doc.name,
		"effective_to": str(end_dt),
		"ended_by": doc.ended_by,
		"ended_at": str(doc.ended_at),
		"end_reason": doc.end_reason,
	}


class ServiceRate(DocumentWithProtectedChildren):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF
		from qota.billing.doctype.service_rate_additional_fee.service_rate_additional_fee import (
			ServiceRateAdditionalFee,
		)
		from qota.billing.doctype.service_rate_consumption_range.service_rate_consumption_range import (
			ServiceRateConsumptionRange,
		)

		additional_fees: DF.Table[ServiceRateAdditionalFee]
		amended_from: DF.Link | None
		billing_basis: DF.Literal["Flat Rate", "Metered"]
		cistern_fee: DF.Currency
		contract_service: DF.Link | None
		effective_from: DF.Date
		effective_to: DF.Date | None
		end_reason: DF.SmallText | None
		ended_at: DF.Datetime | None
		ended_by: DF.Link | None
		fixed_charge: DF.Currency
		flat_rate_price: DF.Currency
		metered_calculation_method: DF.Literal["Progressive Tiered", "Block Reached"]
		min_consumption: DF.Float
		ranges: DF.Table[ServiceRateConsumptionRange]
		rate_name: DF.Data
		rate_scope: DF.Literal["Standard", "Individual"]
		service_category: DF.Link | None
		service_type: DF.Link
		status: DF.Literal["Active", "Inactive"]
	# end: auto-generated types

	def validate(self):
		frozen_children = cint(self.docstatus) != 0
		validate_child_row_provenance(self, "ranges", "Service Rate Consumption Range", frozen=frozen_children)
		validate_child_row_provenance(self, "additional_fees", "Service Rate Additional Fee", frozen=frozen_children)
		if self.docstatus == 0:
			self.rate_scope = self.rate_scope or "Standard"
			self.resolve_scope_and_service_type()
		self.validate_positive_values()
		self.validate_ranges()
		if not self.effective_from:
			frappe.throw(_("Effective From is required."))
		if self.retroactive_confirmed and not any(
			role in frappe.get_roles() for role in ("System Manager", "Billing Manager")
		):
			frappe.throw(_("Only Billing Manager or System Manager can confirm retroactive rates."), frappe.PermissionError)
		if self.docstatus == 0:
			self.validate_effective_dates_and_overlap()

	def before_submit(self):
		self.rate_scope = self.rate_scope or "Standard"
		self.resolve_scope_and_service_type()
		self.validate_positive_values()
		self.validate_ranges()
		self.validate_effective_dates_and_overlap(check_strict_ascending=True)

	def on_submit(self):
		self.close_superseded_individual_rates()

	def close_superseded_individual_rates(self):
		"""Close any earlier overlapping submitted Individual rate when a retroactive Individual rate takes effect."""
		if self.rate_scope != "Individual" or not cint(self.retroactive_confirmed):
			return
		eff_from = getdate(self.effective_from)
		close_date = add_days(eff_from, -1)
		locked_rows = _lock_rate_key(self.rate_scope, self.service_type, self.billing_basis, self.service_contract)
		reason = _("Superseded by retroactive Service Rate {0}").format(self.name)
		frappe.flags.allow_controlled_rate_end = True
		try:
			for row in locked_rows:
				if row.name == self.name or cint(row.docstatus) != 1:
					continue
				row_start = getdate(row.effective_from)
				row_end = getdate(row.effective_to) if row.effective_to else None
				if row_start < eff_from and (row_end is None or row_end >= eff_from):
					prev_doc = frappe.get_doc("Service Rate", row.name)
					prev_doc.effective_to = str(close_date)
					prev_doc.ended_by = frappe.session.user
					prev_doc.ended_at = now_datetime()
					prev_doc.end_reason = reason
					prev_doc.save()
					prev_doc.add_comment(
						"Info",
						_("Rate agreement ended on {0} by {1}. Reason: {2}").format(
							formatdate(close_date), frappe.session.user, reason
						),
					)
		finally:
			frappe.flags.allow_controlled_rate_end = False

	def before_update_after_submit(self):
		validate_child_row_provenance(self, "ranges", "Service Rate Consumption Range", frozen=True)
		validate_child_row_provenance(self, "additional_fees", "Service Rate Additional Fee", frozen=True)
		previous = self.get_doc_before_save()
		for field in (
			"rate_scope", "service_type", "service_category", "service_contract", "contract_service",
			"billing_basis", "flat_rate_price", "fixed_charge", "min_consumption",
			"metered_calculation_method", "effective_from", "retroactive_confirmed",
		):
			if previous and str(previous.get(field) or "") != str(self.get(field) or ""):
				frappe.throw(_("Field {0} cannot be changed on a confirmed Service Rate.").format(self.meta.get_label(field)))
		if previous and not frappe.flags.get("allow_controlled_rate_end"):
			for field in ("effective_to", "ended_by", "ended_at", "end_reason"):
				if str(previous.get(field) or "") != str(self.get(field) or ""):
					frappe.throw(_("Use End Rate Agreement to set or modify Effective To on a submitted Service Rate."))

	def before_rename(self, old, new, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def before_cancel(self):
		if frappe.db.exists("DocType", "Billing Regularization") and frappe.db.exists(
			"Billing Regularization", {"service_rate": self.name, "docstatus": ["!=", 2]},
		):
			frappe.throw(_("Cannot cancel a Service Rate linked to a Billing Regularization."))
		used = frappe.db.sql(
			"""
			SELECT mb.name
			FROM `tabMonthly Bill Item` mbi
			JOIN `tabMonthly Bill` mb ON mb.name = mbi.parent
			WHERE mbi.service_rate = %s AND mb.docstatus = 1
			LIMIT 1
			""",
			(self.name,),
		)
		if used:
			frappe.throw(
				_("Cannot cancel Service Rate {0} because it is referenced by submitted Monthly Bill {1}.").format(
					self.name, used[0][0]
				)
			)

	def resolve_scope_and_service_type(self):
		"""Ensure scope target and service_type alignment cleanly."""
		if self.rate_scope == "Standard":
			if not self.service_category:
				frappe.throw(_("Service Category is required for a Standard Service Rate."))
			require_category_member(self.service_category, self.service_type)
			self.service_contract = None
			self.contract_service = None
			if self.effective_to and not (self.retroactive_confirmed or frappe.flags.get("allow_historical_rate")):
				frappe.throw(_("Standard Service Rates do not support manual Effective To unless closed historically."))
		elif self.rate_scope == "Individual":
			if self.contract_service:
				service = frappe.get_doc("Contract Service", self.contract_service)
				service.check_permission("read")
				if (self.service_type and self.service_type != service.service_type) or (
					self.service_contract and self.service_contract != service.service_contract
				):
					frappe.throw(_("The selected Contract Service must match the contract and service type."))
				self.service_type = service.service_type
				self.service_contract = service.service_contract
			if not self.service_contract or not self.service_type:
				frappe.throw(_("Service Contract and Service Type are required for an Individual Service Rate."))
			contract = frappe.get_doc("Service Contract", self.service_contract, for_update=True)
			contract.check_permission("read")
			if contract.docstatus != 1 or contract.status in ("Closed", "Cancelled"):
				frappe.throw(_("Individual rates require an open submitted Service Contract."))
			self.service_category = None

	def validate_positive_values(self):
		if flt(self.fixed_charge) < 0 or flt(self.flat_rate_price) < 0 or flt(self.min_consumption) < 0:
			frappe.throw(_("Price and consumption values cannot be negative."))
		if self.effective_from and self.effective_to and getdate(self.effective_to) < getdate(self.effective_from):
			frappe.throw(_("Effective To cannot be earlier than Effective From."))

	def validate_ranges(self):
		"""Validate metered consumption range continuity and non-negative unit prices."""
		if self.billing_basis != "Metered" or not self.ranges:
			return

		last_to_unit = flt(self.min_consumption or 0)
		for idx, d in enumerate(self.ranges):
			if flt(d.price_per_unit) < 0:
				frappe.throw(_("Row {0}: Price per unit cannot be negative.").format(d.idx))
			if d.to_unit and flt(d.to_unit) <= flt(d.from_unit):
				frappe.throw(_("Row {0}: 'To' unit must be greater than 'From' unit.").format(d.idx))
			if flt(d.from_unit) < last_to_unit:
				frappe.throw(
					_("Row {0}: 'From' unit ({1}) overlaps the previous limit ({2}).").format(
						d.idx, d.from_unit, last_to_unit
					)
				)
			if not d.to_unit and idx < len(self.ranges) - 1:
				frappe.throw(_("Row {0}: Open-ended range (To Unit = 0) must be the final row.").format(d.idx))
			last_to_unit = flt(d.to_unit) if d.to_unit else float("inf")

	def validate_effective_dates_and_overlap(self, check_strict_ascending: bool = False):
		"""Lock the target's rate timeline and enforce explicit approval for billed dates."""
		if not self.effective_from:
			frappe.throw(_("Effective From is required."))
		eff_from = getdate(self.effective_from)
		key_val = self.service_contract if self.rate_scope == "Individual" else self.service_category
		locked_rows = _lock_rate_key(self.rate_scope, self.service_type, self.billing_basis, key_val)
		submitted = [row for row in locked_rows if row.name != self.name and cint(row.docstatus) == 1]
		retroactive = bool(cint(self.retroactive_confirmed))
		historical_import = bool(frappe.flags.get("allow_historical_rate"))

		if not historical_import:
			affected = get_affected_monthly_bills(self)
			if affected and not retroactive:
				frappe.throw(
					_("Service Rate validity affects previously billed periods. Correct the effective date or confirm retroactive application.")
				)
			if submitted and not retroactive:
				latest = max(getdate(row.effective_from) for row in submitted)
				if eff_from <= latest:
					frappe.throw(
						_("Ordinary Service Rate Effective From ({0}) must be strictly after the latest confirmed rate ({1}).")
						.format(formatdate(eff_from), formatdate(latest))
					)
			if retroactive and not affected:
				frappe.throw(_("This Service Rate does not affect any previously billed period."))

		if retroactive and check_strict_ascending:
			next_start = min(
				(getdate(row.effective_from) for row in submitted if getdate(row.effective_from) > eff_from),
				default=None,
			)
			if next_start and (not self.effective_to or getdate(self.effective_to) >= next_start):
				self.effective_to = add_days(next_start, -1)
		eff_to = getdate(self.effective_to) if self.effective_to else None

		for row in submitted:
			row_start = getdate(row.effective_from)
			row_end = getdate(row.effective_to) if row.effective_to else None
			if row_start == eff_from:
				frappe.throw(
					_("Another confirmed Service Rate ({0}) already starts on {1}.")
					.format(row.name, formatdate(eff_from))
				)
			if (row_end and row_end < eff_from) or (eff_to and eff_to < row_start):
				continue
			if retroactive and row_start < eff_from:
				continue
			if not row_end and row_start < eff_from and (
				self.rate_scope == "Standard" or not check_strict_ascending or historical_import
			):
				continue
			frappe.throw(
				_("Service Rate validity overlaps with confirmed rate {0} ({1} to {2}).")
				.format(row.name, formatdate(row_start), formatdate(row_end) if row_end else _("Open"))
			)

	def on_trash(self):
		block_finalized_document_trash(self)


def is_historical_rate_applicable(rate, item, day, service_contract) -> bool:
	if rate.service_type != item.service_type or rate.billing_basis != item.billing_basis:
		return False
	if day < getdate(rate.effective_from) or (rate.effective_to and day > getdate(rate.effective_to)):
		return False
	if rate.rate_scope == "Individual":
		return (rate.contract_service == item.contract_service if rate.contract_service
			else rate.service_contract == service_contract)
	return rate.service_category == item.service_category and item.rate_scope != "Individual"


def get_verified_segment_rate(
	rate_name: str,
	*,
	service_type: str,
	billing_basis: str,
	service_category: str,
	contract_service: str,
	service_contract: str | None,
	segment_start,
):
	"""Owner verification that a stored Service Rate matches its billed service segment."""
	stored_rate = frappe.get_doc("Service Rate", rate_name)
	seg_start = getdate(segment_start)
	if (
		cint(stored_rate.docstatus) != 1
		or stored_rate.service_type != service_type
		or stored_rate.billing_basis != billing_basis
		or (stored_rate.rate_scope == "Standard" and stored_rate.service_category != service_category)
		or (
			stored_rate.rate_scope == "Individual"
			and (
				stored_rate.contract_service != contract_service
				if stored_rate.contract_service
				else stored_rate.service_contract != service_contract
			)
		)
		or getdate(stored_rate.effective_from) > seg_start
	):
		return None
	return stored_rate


def select_retroactive_day_rate(
	approved_rates,
	source_rate,
	*,
	item,
	contract_service: str,
	service_contract: str | None,
	target_date,
	rate_resolver=None,
) -> dict | None:
	"""Owner precedence and posting-eligibility resolution for retroactive daily repricing."""
	candidates = [
		candidate
		for candidate in approved_rates
		if is_historical_rate_applicable(candidate, item, target_date, service_contract)
	]
	if not candidates:
		return None
	candidate = max(
		candidates,
		key=lambda proposed: (
			proposed.rate_scope == "Individual",
			getdate(proposed.effective_from),
			proposed.name,
		),
	)
	resolver = rate_resolver or resolve_rate_for_day
	effective_rate = resolver(
		service_type=item.service_type,
		service_category=item.service_category,
		contract_service=contract_service,
		service_contract=service_contract,
		billing_basis=item.billing_basis,
		target_date=target_date,
	)
	if effective_rate["name"] == candidate.name:
		return effective_rate
	if effective_rate["name"] not in {approved.name for approved in approved_rates}:
		prior = [approved for approved in candidates if approved.name != source_rate.name]
		if prior and candidate in prior:
			return candidate.as_dict()
	return None


def get_confirmed_retroactive_rate(name, *, lock=False):
	rate = frappe.get_doc("Service Rate", name, for_update=lock)
	rate.check_permission("read")
	if rate.docstatus != 1 or not rate.retroactive_confirmed:
		frappe.throw(_("A tariff regularization requires a submitted rate with confirmed retroactivity."))
	return rate

# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Centralized contractual closure evaluation engine (REQ-GOV-08)."""

from datetime import date
from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import add_days, add_months, cint, getdate

from qota.common.money import get_currency_quantum, to_decimal


_MONTH_NAMES = (
	"January",
	"February",
	"March",
	"April",
	"May",
	"June",
	"July",
	"August",
	"September",
	"October",
	"November",
	"December",
)


from qota.governance.doctype.service_type.service_type import MissingPolicyRevision, get_effective_policy_revision


def _condition_result(status: str, reasons: list[str] | None = None, details: dict | None = None) -> dict:
	return {
		"status": status,
		"ok": status == "passed",
		"reasons": reasons or [],
		"details": details or {},
	}


def evaluate_contract_closure(
	service_contract: str,
	closing_date: str | date,
	lock: bool = False,
) -> dict:
	"""Evaluate all six mandatory closure conditions of REQ-GOV-08.

	Acquires SELECT ... FOR UPDATE locks in canonical order when lock=True.
	Returns {can_close, closing_date, conditions} without ever netting obligations
	against advances or passing indeterminate checks.
	"""
	if not service_contract:
		frappe.throw(_("Service Contract is required."))

	closing_dt = getdate(closing_date)
	quantum, _precision = get_currency_quantum()

	contract = _load_contract(service_contract, lock=lock)
	services = _load_services(service_contract, lock=lock)
	dles = _load_dles(service_contract, lock=lock)
	refinancings = _load_refinancings(service_contract, lock=lock)
	suspensions = _load_suspensions(service_contract, lock=lock)
	reconnections = _load_reconnections(service_contract, lock=lock)
	status_cycles = _load_status_cycles(service_contract, lock=lock)
	receipts = _load_receipts(service_contract, lock=lock)
	bills = _load_monthly_bills(service_contract, lock=lock)

	conditions = {
		"services": _check_services_condition(contract, services, bills, suspensions, reconnections, closing_dt),
		"obligations": _check_obligations_condition(contract, dles, quantum),
		"accrued_periods": _check_accrued_periods_condition(contract, services, bills, closing_dt),
		"refinancings": _check_refinancings_condition(refinancings, dles, quantum),
		"operational_orders": _check_operational_orders_condition(suspensions, reconnections, status_cycles),
		"advances": _check_advances_condition(service_contract, receipts, quantum, lock=lock),
	}

	can_close = all(cond["status"] == "passed" for cond in conditions.values())
	return {
		"service_contract": service_contract,
		"closing_date": str(closing_dt),
		"currency_quantum": str(quantum),
		"can_close": can_close,
		"conditions": conditions,
	}


def validate_service_termination(
	contract: dict,
	*,
	suspended: bool,
	contract_service: str | None = None,
) -> None:
	"""Check pending orders and establish settlement before terminating a service.

	The caller holds the contract and service row locks.
	"""
	cycles = _load_status_cycles(contract.name, lock=True, contract_service=contract_service)
	for cycle in cycles:
		if cint(cycle.docstatus) == 0 or cycle.status in ("Suspension Scheduled", "Reconnection Scheduled"):
			frappe.throw(
				_("Pending Service Status Cycle {0} (status: {1}).").format(
					cycle.name, _(cycle.status or "Draft")
				)
			)

	orders = _check_operational_orders_condition(
		_load_suspensions(contract.name, lock=True),
		_load_reconnections(contract.name, lock=True),
	)
	if not orders["ok"]:
		frappe.throw("\n".join(orders["reasons"]))

	if suspended:
		quantum, _precision = get_currency_quantum()
		dles = _load_dles(contract.name, lock=True)
		if contract_service:
			from qota.governance.doctype.service_status_cycle.service_status_cycle import (
				IndeterminateServiceAttribution,
				_trace_dle_covered_services,
			)

			filtered_dles = []
			for d in dles:
				try:
					covered = _trace_dle_covered_services(d.name, contract.name)
				except IndeterminateServiceAttribution:
					covered = {contract_service}
				if not covered or contract_service in covered:
					filtered_dles.append(d)
			dles_to_check = filtered_dles
		else:
			dles_to_check = dles

		obligations = _check_obligations_condition(contract, dles_to_check, quantum)
		refinancings = _check_refinancings_condition(
			_load_refinancings(contract.name, lock=True), dles, quantum
		)
		if not obligations["ok"] or not refinancings["ok"]:
			frappe.throw(_("Settlement must be verified before a suspended service can be terminated."))


def _load_contract(service_contract: str, lock: bool) -> dict:
	premises = frappe.db.get_value("Service Contract", service_contract, "premises")
	if lock and premises:
		frappe.db.sql("SELECT name FROM `tabPremises` WHERE name = %s FOR UPDATE", (premises,))

	for_update = " FOR UPDATE" if lock else ""
	rows = frappe.db.sql(
		f"""
		SELECT
			name, docstatus, status, subscriber, premises, start_date, end_date,
			service_category, reactivation_date, suspended_since
		FROM `tabService Contract`
		WHERE name = %s
		{for_update}
		""",
		(service_contract,),
		as_dict=True,
	)
	if not rows:
		frappe.throw(_("Service Contract {0} does not exist.").format(service_contract))
	return rows[0]


def _load_services(service_contract: str, lock: bool) -> list[dict]:
	for_update = " FOR UPDATE" if lock else ""
	services = frappe.db.sql(
		f"""
		SELECT
			name, service_type, service_category, billing_basis, status,
			start_date, activation_date, end_date, has_ambiguous_history, ambiguity_notes
		FROM `tabContract Service`
		WHERE service_contract = %s
		ORDER BY name ASC
		{for_update}
		""",
		(service_contract,),
		as_dict=True,
	)
	if not services:
		return []

	names = tuple(s.name for s in services)
	history_rows = frappe.db.sql(
		f"""
		SELECT
			parent, sequence_no, event_type, operational_status, is_accredited,
			effective_from, effective_to, service_category, billing_basis,
			reference_doctype, reference_name
		FROM `tabContract Service History`
		WHERE parent IN %s
		ORDER BY parent ASC, sequence_no ASC
		{for_update}
		""",
		(names,),
		as_dict=True,
	)
	by_parent: dict[str, list[dict]] = {}
	for row in history_rows:
		by_parent.setdefault(row.parent, []).append(row)
	for svc in services:
		svc["history"] = by_parent.get(svc.name, [])
	return services


def _load_dles(service_contract: str, lock: bool) -> list[dict]:
	meta = frappe.get_meta("Debt Ledger Entry")
	extra_cols = [
		col
		for col in (
			"advance_applied_amount",
			"refinanced_amount",
			"waived_amount",
			"adjustment_credit_amount",
		)
		if meta.has_field(col)
	]
	select_cols = [
		"name",
		"docstatus",
		"status",
		"entry_type",
		"billing_period",
		"amount",
		"paid_amount",
		"outstanding_amount",
		"reference_doctype",
		"reference_name",
		*extra_cols,
	]
	for_update = " FOR UPDATE" if lock else ""
	return frappe.db.sql(
		f"""
		SELECT {", ".join(select_cols)}
		FROM `tabDebt Ledger Entry`
		WHERE service_contract = %s
		ORDER BY name ASC
		{for_update}
		""",
		(service_contract,),
		as_dict=True,
	)


def _load_refinancings(service_contract: str, lock: bool) -> list[dict]:
	meta = frappe.get_meta("Debt Refinancing")
	optional_cols = [
		col
		for col in (
			"status",
			"unissued_principal",
			"unissued_non_capitalized_interest",
			"issued_principal_pending",
		)
		if meta.has_field(col)
	]
	extra_sql = (", " + ", ".join(optional_cols)) if optional_cols else ""
	for_update = " FOR UPDATE" if lock else ""
	return frappe.db.sql(
		f"""
		SELECT name, docstatus, down_payment, new_financed_debt, installments{extra_sql}
		FROM `tabDebt Refinancing`
		WHERE service_contract = %s
		ORDER BY name ASC
		{for_update}
		""",
		(service_contract,),
		as_dict=True,
	)


def _load_suspensions(service_contract: str, lock: bool) -> list[dict]:
	for_update = " FOR UPDATE" if lock else ""
	return frappe.db.sql(
		f"""
		SELECT name, docstatus, status, effective_date, executed_date
		FROM `tabService Suspension`
		WHERE service_contract = %s
		ORDER BY name ASC
		{for_update}
		""",
		(service_contract,),
		as_dict=True,
	)


def _load_reconnections(service_contract: str, lock: bool) -> list[dict]:
	for_update = " FOR UPDATE" if lock else ""
	return frappe.db.sql(
		f"""
		SELECT name, docstatus, status, execution_date, reconnection_fee
		FROM `tabService Reconnection`
		WHERE service_contract = %s
		ORDER BY name ASC
		{for_update}
		""",
		(service_contract,),
		as_dict=True,
	)


def _load_status_cycles(
	service_contract: str,
	lock: bool,
	contract_service: str | None = None,
) -> list[dict]:
	if not frappe.db.exists("DocType", "Service Status Cycle"):
		return []
	for_update = " FOR UPDATE" if lock else ""
	extra_filter = " AND contract_service = %s" if contract_service else ""
	params = (service_contract, contract_service) if contract_service else (service_contract,)
	return frappe.db.sql(
		f"""
		SELECT
			name, docstatus, status, contract_service,
			executed_suspension_date, executed_reconnection_date, terminated_at, reconnection_dle
		FROM `tabService Status Cycle`
		WHERE service_contract = %s
		{extra_filter}
		ORDER BY name ASC
		{for_update}
		""",
		params,
		as_dict=True,
	)


def _load_receipts(service_contract: str, lock: bool) -> list[dict]:
	for_update = " FOR UPDATE" if lock else ""
	return frappe.db.sql(
		f"""
		SELECT name, docstatus, status, total_to_pay
		FROM `tabPayment Receipt`
		WHERE service_contract = %s
		ORDER BY name ASC
		{for_update}
		""",
		(service_contract,),
		as_dict=True,
	)


def _load_monthly_bills(service_contract: str, lock: bool) -> list[dict]:
	for_update = " FOR UPDATE" if lock else ""
	return frappe.db.sql(
		f"""
		SELECT name, docstatus, status, fiscal_year, fiscal_month, start_date, end_date
		FROM `tabMonthly Bill`
		WHERE service_contract = %s
		ORDER BY start_date ASC, name ASC
		{for_update}
		""",
		(service_contract,),
		as_dict=True,
	)


def _check_services_condition(
	contract: dict,
	services: list[dict],
	bills: list[dict],
	suspensions: list[dict],
	reconnections: list[dict],
	closing_dt: date,
) -> dict:
	reasons: list[str] = []
	indeterminate = False

	if not services:
		has_legacy_activity = bool(
			contract.service_category
			and (
				bills
				or suspensions
				or reconnections
				or frappe.db.exists("Connection Bill", {"service_contract": contract.name, "docstatus": ["<", 2]})
				or frappe.db.exists("Meter Reading", {"service_contract": contract.name, "docstatus": ["<", 2]})
			)
		)
		if has_legacy_activity:
			return _condition_result(
				"indeterminate",
				[
					_(
						"Contract {0} has legacy service activity without Contract Service records; "
						"migrate service coverage before closing."
					).format(contract.name)
				],
			)
		return _condition_result("passed")

	for svc in services:
		if cint(svc.has_ambiguous_history):
			indeterminate = True
			reasons.append(
				_("Contract Service {0} has ambiguous history that must be resolved before closure.").format(
					svc.name
				)
			)
		if svc.status != "Terminated":
			reasons.append(
				_("Contract Service {0} is in '{1}' status and must be Terminated.").format(
					svc.name, _(svc.status)
				)
			)
		elif not svc.end_date:
			indeterminate = True
			reasons.append(_("Terminated Contract Service {0} is missing its End Date.").format(svc.name))
		elif getdate(svc.end_date) > closing_dt:
			reasons.append(
				_("Contract Service {0} termination date ({1}) cannot be after closing date ({2}).").format(
					svc.name, svc.end_date, closing_dt
				)
			)

	if not reasons:
		return _condition_result("passed", details={"service_count": len(services)})
	return _condition_result("indeterminate" if indeterminate else "impediment", reasons)


def _check_obligations_condition(contract: dict, dles: list[dict], quantum: Decimal) -> dict:
	reasons: list[str] = []
	indeterminate = False

	for doctype in (
		"Monthly Bill",
		"Connection Bill",
		"Service Charge",
		"Service Fine",
		"Payment Receipt Adjustment",
	):
		if not frappe.db.exists("DocType", doctype):
			continue
		drafts = frappe.get_all(
			doctype,
			filters={"service_contract": contract.name, "docstatus": 0},
			pluck="name",
		)
		if drafts:
			reasons.append(
				_("Draft {0} document(s) exist: {1}.").format(_(doctype), ", ".join(drafts[:5]))
			)

	for dle in dles:
		if cint(dle.docstatus) == 2:
			continue
		amount = to_decimal(dle.amount, quantum)
		paid = to_decimal(dle.paid_amount, quantum)
		outstanding = to_decimal(dle.outstanding_amount, quantum)
		extra_settled = sum(
			(
				to_decimal(dle.get(col), quantum)
				for col in (
					"advance_applied_amount",
					"refinanced_amount",
					"waived_amount",
					"adjustment_credit_amount",
				)
				if col in dle
			),
			Decimal("0").quantize(quantum),
		)

		if (
			amount < Decimal("0")
			or paid < Decimal("0")
			or outstanding < Decimal("0")
			or (paid + extra_settled + outstanding) != amount
		):
			indeterminate = True
			reasons.append(
				_("Debt Ledger Entry {0} has inconsistent amounts ({1} != {2} + {3}).").format(
					dle.name, amount, paid + extra_settled, outstanding
				)
			)
			continue

		if outstanding >= quantum:
			reasons.append(
				_("Debt Ledger Entry {0} ({1}) has pending balance {2}.").format(
					dle.name, _(dle.entry_type), outstanding
				)
			)
		elif dle.status != "Paid":
			indeterminate = True
			reasons.append(
				_("Debt Ledger Entry {0} has zero balance but inconsistent status '{1}'.").format(
					dle.name, _(dle.status)
				)
			)

	if not reasons:
		return _condition_result("passed")
	return _condition_result("indeterminate" if indeterminate else "impediment", reasons)


def _check_accrued_periods_condition(
	contract: dict,
	services: list[dict],
	bills: list[dict],
	closing_dt: date,
) -> dict:
	reasons: list[str] = []
	indeterminate = False

	draft_bills = [b for b in bills if cint(b.docstatus) == 0]
	if draft_bills:
		reasons.append(
			_("Draft Monthly Bill(s) exist: {0}.").format(", ".join(b.name for b in draft_bills[:5]))
		)

	submitted_bills = [b for b in bills if cint(b.docstatus) == 1]
	submitted_periods = {(b.fiscal_year, b.fiscal_month) for b in submitted_bills}
	cancelled_bills = [b for b in bills if cint(b.docstatus) == 2]

	excluded_periods = _get_excluded_periods(contract.name)

	for cb in cancelled_bills:
		key = (cb.fiscal_year, cb.fiscal_month)
		if key not in submitted_periods and key not in excluded_periods:
			reasons.append(
				_("Cancelled Monthly Bill {0} ({1} {2}) has no replacement bill or approved exclusion.").format(
					cb.name, _(cb.fiscal_month), cb.fiscal_year
				)
			)

	active_intervals: list[tuple[str, str, date, date]] = []
	for svc in services:
		if cint(svc.has_ambiguous_history):
			indeterminate = True
			reasons.append(
				_("Service {0} has ambiguous history preventing accrued-period verification.").format(svc.name)
			)
			continue

		history = svc.get("history") or []
		if not history and svc.status != "Pending Activation":
			indeterminate = True
			reasons.append(
				_("Service {0} lacks Contract Service History records.").format(svc.name)
			)
			continue

		for row in history:
			if not cint(row.is_accredited) or row.operational_status == "Unknown":
				indeterminate = True
				reasons.append(
					_("Service {0} contains unaccredited interval (seq {1}).").format(
						svc.name, row.sequence_no
					)
				)
				continue

			if row.operational_status == "Active" and row.effective_from:
				seg_start = getdate(row.effective_from)
				if row.effective_to:
					seg_end = getdate(row.effective_to)
				elif svc.end_date:
					seg_end = getdate(svc.end_date)
				else:
					seg_end = closing_dt
				seg_end = min(seg_end, closing_dt)
				if seg_start <= seg_end:
					active_intervals.append((svc.name, svc.service_type, seg_start, seg_end))

	if not services and contract.service_category:
		# Legacy unmigrated contract with prior activity already flagged in services; also verify gaps.
		eff_start = getdate(contract.reactivation_date) if contract.reactivation_date else getdate(contract.start_date)
		if contract.start_date:
			eff_start = max(eff_start, getdate(contract.start_date))
		if contract.status != "Suspended" and eff_start <= closing_dt:
			active_intervals.append((contract.name, "", eff_start, closing_dt))

	if active_intervals:
		periods_to_check: list[tuple[date, date, str | None, str | None]] = []
		min_start = min(seg[2] for seg in active_intervals)
		max_end = min(max(seg[3] for seg in active_intervals), closing_dt)

		# 1. Inspect established non-cancelled Billing Cycles intersecting [min_start, max_end]
		established_cycles = frappe.get_all(
			"Billing Cycle",
			filters={
				"docstatus": ["!=", 2],
				"start_date": ["<=", str(max_end)],
				"end_date": [">=", str(min_start)],
			},
			fields=["name", "start_date", "end_date", "fiscal_year", "fiscal_month"],
			order_by="start_date asc",
		)
		for cyc in established_cycles:
			periods_to_check.append(
				(getdate(cyc.start_date), getdate(cyc.end_date), cyc.fiscal_year, cyc.fiscal_month)
			)

		latest_cyc_end = getdate(established_cycles[-1].end_date) if established_cycles else None
		start_day = cint(frappe.db.get_single_value("Billing Settings", "cycle_start_day") or 1)
		if start_day < 1 or start_day > 28:
			indeterminate = True
			reasons.append(_("Billing Settings cycle_start_day ({0}) is invalid.").format(start_day))
		else:
			year_rows = frappe.get_all("Billing Year", fields=["name", "year_name"])
			year_by_num = {}
			for yr in year_rows:
				try:
					year_by_num[int(yr.year_name)] = yr.name
				except (TypeError, ValueError):
					continue

			if latest_cyc_end is None:
				cursor = date(min_start.year, min_start.month, start_day)
				if cursor > min_start:
					cursor = add_months(cursor, -1)
				while cursor <= max_end:
					p_start = cursor
					p_end = add_days(add_months(p_start, 1), -1)
					periods_to_check.append((p_start, p_end, year_by_num.get(p_start.year), _MONTH_NAMES[p_start.month - 1]))
					cursor = add_months(cursor, 1)
			elif latest_cyc_end < max_end:
				cursor = add_days(latest_cyc_end, 1)
				while cursor <= max_end:
					p_start = cursor
					if p_start.day == start_day:
						p_end = add_days(add_months(p_start, 1), -1)
					else:
						next_ord = (
							date(p_start.year, p_start.month, start_day)
							if p_start.day < start_day
							else date(add_months(date(p_start.year, p_start.month, 1), 1).year, add_months(date(p_start.year, p_start.month, 1), 1).month, start_day)
						)
						p_end = add_days(next_ord, -1)
					periods_to_check.append((p_start, p_end, year_by_num.get(p_start.year), _MONTH_NAMES[p_start.month - 1]))
					cursor = add_days(p_end, 1)

			for p_start, p_end, year_link, month_name in periods_to_check:
				if not _any_interval_intersects(active_intervals, p_start, p_end):
					continue
				if not year_link:
					indeterminate = True
					reasons.append(
						_("No Billing Year configured to verify accrued period {0} {1}.").format(
							_(month_name), p_start.year
						)
					)
					continue

				# Match submitted bill or exclusion either by date overlap or by fiscal key
				has_bill = any(
					(b.start_date and b.end_date and getdate(b.start_date) <= p_end and getdate(b.end_date) >= p_start)
					or (b.fiscal_year == year_link and b.fiscal_month == month_name)
					for b in submitted_bills
				)
				if not has_bill and (year_link, month_name) not in excluded_periods:
					try:
						could_be_zero = _could_be_zero_charge_partial(active_intervals, p_start, p_end)
					except MissingPolicyRevision as exc:
						indeterminate = True
						reasons.append(str(exc))
					else:
						if could_be_zero:
							indeterminate = True
							reasons.append(
								_(
									"Accrued partial period {0} {1} has no submitted Monthly Bill or "
									"regularization exclusion."
								).format(_(month_name), p_start.year)
							)
						else:
							reasons.append(
								_("Accrued period {0} {1} has not been billed.").format(
									_(month_name), p_start.year
								)
							)

	# Check unbilled Meter Readings after last submitted Monthly Bill
	latest_bill_end = max((getdate(b.end_date) for b in submitted_bills if b.end_date), default=None)
	unbilled_readings = frappe.get_all(
		"Meter Reading",
		filters={
			"service_contract": contract.name,
			"docstatus": 1,
			**({"reading_date": [">", latest_bill_end]} if latest_bill_end else {}),
		},
		pluck="name",
	)
	if unbilled_readings and not services:
		indeterminate = True
		reasons.append(
			_("Submitted Meter Reading(s) exist after the last Monthly Bill: {0}.").format(
				", ".join(unbilled_readings[:5])
			)
		)

	if not reasons:
		return _condition_result("passed")
	return _condition_result("indeterminate" if indeterminate else "impediment", reasons)


def _get_excluded_periods(service_contract: str) -> set[tuple[str, str]]:
	"""Query Billing Regularization exclusions when the DocType is installed."""
	if not frappe.db.exists("DocType", "Billing Regularization"):
		return set()
	rows = frappe.db.sql(
		"""
		SELECT bri.fiscal_year, bri.fiscal_month
		FROM `tabBilling Regularization Item` bri
		JOIN `tabBilling Regularization` br ON br.name = bri.parent
		WHERE br.service_contract = %s
		  AND br.docstatus = 1
		  AND br.regularization_mode = 'Period Exclusion'
		""",
		(service_contract,),
		as_dict=True,
	)
	return {(r.fiscal_year, r.fiscal_month) for r in rows}


def _any_interval_intersects(intervals: list[tuple[str, str, date, date]], p_start: date, p_end: date) -> bool:
	return any(seg_start <= p_end and seg_end >= p_start for _svc, _st, seg_start, seg_end in intervals)


def _could_be_zero_charge_partial(intervals: list[tuple[str, str, date, date]], p_start: date, p_end: date) -> bool:
	intersecting = [
		(svc, st, seg_start, seg_end)
		for svc, st, seg_start, seg_end in intervals
		if seg_start <= p_end and seg_end >= p_start
	]
	if not intersecting:
		return False
	for _svc, st, seg_start, seg_end in intersecting:
		if seg_start <= p_start and seg_end >= p_end:
			return False
		if not st:
			return True
		rev = get_effective_policy_revision(st, p_end)
		if rev.get("incomplete_period_policy") != "Minimum Days Threshold":
			return False
	return True


def _check_refinancings_condition(
	refinancings: list[dict],
	dles: list[dict],
	quantum: Decimal,
) -> dict:
	reasons: list[str] = []
	indeterminate = False

	dle_by_ref: dict[str, list[dict]] = {}
	for dle in dles:
		if dle.reference_doctype == "Debt Refinancing" and dle.reference_name and cint(dle.docstatus) != 2:
			dle_by_ref.setdefault(dle.reference_name, []).append(dle)

	for ref in refinancings:
		if cint(ref.docstatus) == 0:
			reasons.append(_("Draft Debt Refinancing {0} exists.").format(ref.name))
			continue
		if cint(ref.docstatus) != 1:
			continue

		ref_status = ref.get("status")
		if ref_status in ("Active", "Pending Down Payment"):
			reasons.append(
				_("Debt Refinancing {0} is in '{1}' status and must be settled or resolved before closure.").format(
					ref.name, _(ref_status)
				)
			)
			continue

		if ref_status in ("Expired", "Cancelled", "Restructured"):
			# Still ensure no emitted DLE from this refinancing remains unpaid
			for dle in dle_by_ref.get(ref.name, []):
				outstanding = to_decimal(dle.outstanding_amount, quantum)
				if outstanding >= quantum or dle.status != "Paid":
					reasons.append(
						_("Debt Refinancing {0} has unsettled {1} ({2}: {3}).").format(
							ref.name, _(dle.entry_type), dle.name, outstanding
						)
					)
			continue

		unissued_p = to_decimal(ref.get("unissued_principal") or 0, quantum)
		unissued_nc = to_decimal(ref.get("unissued_non_capitalized_interest") or 0, quantum)
		if unissued_p >= quantum or unissued_nc >= quantum:
			reasons.append(
				_("Debt Refinancing {0} has unissued financed balance ({1} principal, {2} interest).").format(
					ref.name, unissued_p, unissued_nc
				)
			)
			continue

		linked_dles = dle_by_ref.get(ref.name, [])
		if ref_status == "Completed":
			for dle in linked_dles:
				outstanding = to_decimal(dle.outstanding_amount, quantum)
				if outstanding >= quantum or dle.status != "Paid":
					reasons.append(
						_("Debt Refinancing {0} has unsettled {1} ({2}: {3}).").format(
							ref.name, _(dle.entry_type), dle.name, outstanding
						)
					)
			continue

		# Legacy unmigrated Debt Refinancing without an explicit agreement status
		down_amt = to_decimal(ref.down_payment, quantum)
		financed_amt = to_decimal(ref.new_financed_debt, quantum)
		expected_total = down_amt + financed_amt
		actual_total = sum((to_decimal(d.amount, quantum) for d in linked_dles), Decimal("0").quantize(quantum))

		if not linked_dles or actual_total != expected_total:
			indeterminate = True
			reasons.append(
				_(
					"Debt Refinancing {0} ledger entries ({1}) do not match agreement total ({2})."
				).format(ref.name, actual_total, expected_total)
			)
			continue

		for dle in linked_dles:
			outstanding = to_decimal(dle.outstanding_amount, quantum)
			if outstanding >= quantum or dle.status != "Paid":
				reasons.append(
					_("Debt Refinancing {0} has unsettled {1} ({2}: {3}).").format(
						ref.name, _(dle.entry_type), dle.name, outstanding
					)
				)

	if not reasons:
		return _condition_result("passed")
	return _condition_result("indeterminate" if indeterminate else "impediment", reasons)


def _check_operational_orders_condition(
	suspensions: list[dict],
	reconnections: list[dict],
	status_cycles: list[dict] | None = None,
) -> dict:
	reasons: list[str] = []
	indeterminate = False

	for susp in suspensions:
		if cint(susp.docstatus) == 2:
			continue
		if cint(susp.docstatus) == 0 or susp.status != "Executed":
			reasons.append(
				_("Pending Service Suspension order {0} (status: {1}).").format(
					susp.name, _(susp.status or "Draft")
				)
			)
		elif not susp.executed_date:
			indeterminate = True
			reasons.append(
				_("Service Suspension {0} is marked Executed without executed_date.").format(susp.name)
			)

	for rec in reconnections:
		if cint(rec.docstatus) == 2:
			continue
		if cint(rec.docstatus) == 0 or rec.status != "Executed":
			reasons.append(
				_("Pending Service Reconnection order {0} (status: {1}).").format(
					rec.name, _(rec.status or "Draft")
				)
			)
		elif not rec.execution_date:
			indeterminate = True
			reasons.append(
				_("Service Reconnection {0} is marked Executed without execution_date.").format(rec.name)
			)

	for cycle in status_cycles or ():
		if cint(cycle.docstatus) == 2:
			continue
		if cint(cycle.docstatus) == 0 or cycle.status not in ("Completed", "Cancelled", "Closed by Termination"):
			reasons.append(
				_("Open Service Status Cycle {0} (status: {1}).").format(
					cycle.name, _(cycle.status or "Draft")
				)
			)
		elif cycle.status == "Completed" and (
			not cycle.executed_suspension_date or not cycle.executed_reconnection_date
		):
			indeterminate = True
			reasons.append(
				_("Service Status Cycle {0} is Completed without execution timestamps.").format(cycle.name)
			)
		elif cycle.status == "Closed by Termination" and (
			not cycle.executed_suspension_date or not cycle.terminated_at
		):
			indeterminate = True
			reasons.append(
				_("Service Status Cycle {0} is Closed by Termination without execution/termination evidence.").format(
					cycle.name
				)
			)

	if not reasons:
		return _condition_result("passed")
	return _condition_result("indeterminate" if indeterminate else "impediment", reasons)


def _check_advances_condition(
	service_contract: str,
	receipts: list[dict],
	quantum: Decimal,
	lock: bool = False,
) -> dict:
	reasons: list[str] = []
	indeterminate = False

	draft_receipts = [r for r in receipts if cint(r.docstatus) == 0]
	if draft_receipts:
		reasons.append(
			_("Draft Payment Receipt(s) exist: {0}.").format(
				", ".join(r.name for r in draft_receipts[:5])
			)
		)

	if frappe.db.exists("DocType", "Advance Operation"):
		draft_adv_ops = frappe.get_all(
			"Advance Operation",
			filters={"service_contract": service_contract, "docstatus": 0},
			pluck="name",
		)
		if draft_adv_ops:
			reasons.append(
				_("Draft Advance Operation(s) exist: {0}.").format(", ".join(draft_adv_ops[:5]))
			)

	submitted_names = tuple(r.name for r in receipts if cint(r.docstatus) == 1)
	if submitted_names:
		for_update = " FOR UPDATE" if lock else ""
		items = frappe.db.sql(
			f"""
			SELECT parent, name, amount, balance
			FROM `tabPayment Receipt Item`
			WHERE parent IN %s
			ORDER BY parent ASC, idx ASC
			{for_update}
			""",
			(submitted_names,),
			as_dict=True,
		)
		for item in items:
			amt = to_decimal(item.amount, quantum)
			bal = to_decimal(item.balance, quantum)
			if bal < Decimal("0") or bal > amt:
				indeterminate = True
				reasons.append(
					_("Payment Receipt {0} has inconsistent advance item balance ({1}).").format(
						item.parent, bal
					)
				)
			elif bal >= quantum:
				reasons.append(
					_("Unused advance balance of {0} remains on Payment Receipt {1}.").format(
						bal, item.parent
					)
				)

	if frappe.db.exists("DocType", "Advance Ledger Entry"):
		for_update = " FOR UPDATE" if lock else ""
		ale_rows = frappe.db.sql(
			f"""
			SELECT name, remaining_amount
			FROM `tabAdvance Ledger Entry`
			WHERE service_contract = %s
			  AND entry_kind = 'Credit'
			ORDER BY name ASC
			{for_update}
			""",
			(service_contract,),
			as_dict=True,
		)
		for row in ale_rows:
			rem = to_decimal(row.remaining_amount, quantum)
			if rem < Decimal("0"):
				indeterminate = True
				reasons.append(_("Negative advance balance detected in {0}.").format(row.name))
			elif rem >= quantum:
				reasons.append(
					_("Available advance balance of {0} remains in Advance Ledger Entry {1}.").format(
						rem, row.name
					)
				)

	if not reasons:
		return _condition_result("passed")
	return _condition_result("indeterminate" if indeterminate else "impediment", reasons)

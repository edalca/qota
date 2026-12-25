# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Unified non-recurring Service Charge controller (Fine, Manual Surcharge, Automatic Late Surcharge)."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, getdate, today
from qota.service_management.doctype.contract_service.contract_service import category_on_date

from qota.billing.doctype.monthly_bill.monthly_bill import (
	get_effective_surcharge_bases,
	get_effective_surcharge_basis,
)
from qota.billing.doctype.service_charge_rate.service_charge_rate import (
	compute_daily_surcharge_slice,
	get_daily_surcharge_rate_candidates,
	get_daily_surcharge_rates,
	resolve_and_validate_charge_amount,
	resolve_service_charge_rate,
)
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	get_chronological_settlements_batch,
	get_monthly_bill_obligations,
	get_monthly_bill_obligations_batch,
	make_debt_ledger_entry,
	void_unsettled_debt_for_source,
)
from qota.common.dates import local_today
from qota.service_management.doctype.suspension_reason.suspension_reason import available_reason
from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.common.money import reconcile_largest_remainder, to_decimal
from qota.service_management.doctype.service_type_policy_revision.service_type_policy_revision import (
	get_effective_policy_revision,
	load_late_payment_policy_revisions,
	select_late_payment_policy,
)
from qota.common.transactions import block_document_rename, block_finalized_document_trash


ELIGIBLE_CS_STATUSES = ("Pending Activation", "Active", "Suspended")
CHARGE_TO_ENTRY_TYPE = {
	"Fine": "Service Fine",
	"Surcharge": "Surcharge",
}


class ServiceCharge(Document):
	"""Individual Fine or Surcharge applied to a Contract Service."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		allow_modification_applied: DF.Check
		amended_from: DF.Link | None
		amount: DF.Currency
		amount_modified_by: DF.Link | None
		billed_from_day: DF.Int
		billed_to_day: DF.Int
		calculation_breakdown_json: DF.LongText | None
		charge_category: DF.Literal["", "Fine", "Surcharge"]
		charge_type: DF.Link
		contract_service: DF.Link
		default_amount: DF.Currency
		description: DF.SmallText
		full_name: DF.Data | None
		is_amount_modified: DF.Check
		is_automatic_late_surcharge: DF.Check
		modification_reason: DF.SmallText | None
		posting_date: DF.Date
		premises: DF.Link | None
		service_category: DF.Link | None
		service_charge_rate: DF.Link | None
		service_contract: DF.Link
		service_type: DF.Link | None
		source_dle: DF.Link | None
		source_monthly_bill: DF.Link | None
		status: DF.Literal["Draft", "Unpaid", "Partially Paid", "Paid", "Cancelled"]
		subscriber: DF.Link | None
		surcharge_days: DF.Int
		trigger_doctype: DF.Data | None
		trigger_name: DF.Data | None
	# end: auto-generated types

	def validate(self) -> None:
		self._validate_contract_and_service()
		self._validate_charge_type_and_rate()

	def on_submit(self) -> None:
		quantum, _prec = get_currency_quantum()
		if to_decimal(self.amount, quantum) >= quantum:
			self.db_set("status", "Unpaid")
			self._create_debt_ledger_entry()
		else:
			self.db_set("status", "Paid")

	def before_cancel(self) -> None:
		blocking_cycle = frappe.db.exists(
			"Service Status Cycle",
			{
				"source_service_charge": self.name,
				"status": ["!=", "Cancelled"],
			},
		)
		if blocking_cycle:
			frappe.throw(
				_(
					"Cannot cancel Service Charge {0} while active Service Status Cycle {1} references it."
				).format(self.name, blocking_cycle)
			)

	def on_cancel(self) -> None:
		void_unsettled_debt_for_source("Service Charge", self.name)
		self.db_set("status", "Cancelled")

	def _validate_contract_and_service(self) -> None:
		if not self.service_contract:
			frappe.throw(_("Service Contract is required."))
		sc = frappe.db.get_value(
			"Service Contract",
			self.service_contract,
			["docstatus", "status", "subscriber", "full_name", "premises"],
			as_dict=True,
		)
		if not sc or sc.docstatus != 1 or sc.status != "Active":
			frappe.throw(_("Service Contract {0} must be submitted and Active.").format(self.service_contract))
		self.subscriber = sc.subscriber
		self.full_name = sc.full_name
		self.premises = sc.premises

		if not self.contract_service:
			frappe.throw(_("Contract Service is required."))
		cs = frappe.db.get_value(
			"Contract Service",
			self.contract_service,
			["service_contract", "service_type", "service_category", "status"],
			as_dict=True,
		)
		if not cs:
			frappe.throw(_("Contract Service {0} does not exist.").format(self.contract_service))
		if cs.service_contract != self.service_contract:
			frappe.throw(
				_("Contract Service {0} does not belong to Service Contract {1}.").format(
					self.contract_service, self.service_contract
				)
			)
		if not cint(self.is_automatic_late_surcharge) and cs.status not in ELIGIBLE_CS_STATUSES:
			frappe.throw(
				_("Cannot record a Service Charge on Contract Service {0} with status '{1}'.").format(
					self.contract_service, _(cs.status)
				)
			)
		self.service_type = cs.service_type
		self.service_category = category_on_date(self.contract_service, self.posting_date or today())

	def _validate_charge_type_and_rate(self) -> None:
		if not self.charge_type:
			frappe.throw(_("Service Charge Type is required."))
		ct = frappe.db.get_value(
			"Service Charge Type",
			self.charge_type,
			["charge_name", "charge_category", "surcharge_mode", "is_active"],
			as_dict=True,
		)
		if not ct:
			frappe.throw(_("Service Charge Type {0} does not exist.").format(self.charge_type))
		if not cint(ct.is_active):
			frappe.throw(_("Service Charge Type '{0}' is inactive.").format(ct.charge_name))
		if ct.charge_category not in CHARGE_TO_ENTRY_TYPE:
			frappe.throw(
				_("Service Charge supports only Fine or Surcharge concepts, not '{0}'.").format(
					_(ct.charge_category)
				)
			)
		self.charge_category = ct.charge_category

		if cint(self.is_automatic_late_surcharge):
			if not self.flags.get("_authorized_auto_surcharge"):
				frappe.throw(
					_("Automatic Late Payment Surcharges can only be generated by the late-surcharge engine.")
				)
			if ct.charge_category != "Surcharge" or ct.surcharge_mode != "Automatic Late Payment":
				frappe.throw(
					_("Automatic Late Payment Surcharge requires an Automatic Late Payment charge type.")
				)
			quantum, _prec = get_currency_quantum()
			amt = to_decimal(self.amount, quantum)
			if amt < quantum:
				frappe.throw(_("Automatic Late Payment Surcharge amount must be positive."))
			self.amount = float(amt)
			self.default_amount = float(amt)
			self.is_amount_modified = 0
			self.allow_modification_applied = 0
			return

		if ct.charge_category == "Surcharge" and ct.surcharge_mode == "Automatic Late Payment":
			frappe.throw(
				_(
					"Service Charge Type '{0}' is reserved for automatic late payment surcharges and cannot be issued manually."
				).format(ct.charge_name)
			)

		if self.charge_category == "Fine":
			if not cint(frappe.db.get_value("Service Type", self.service_type, "allows_fines")):
				frappe.throw(
					_("Service Type '{0}' does not allow issuing fines.").format(self.service_type)
				)

		posting_dt = self.posting_date or today()
		use_submitted = self.amount is not None and str(self.amount) != ""
		resolved = resolve_and_validate_charge_amount(
			charge_type=self.charge_type,
			target_date=posting_dt,
			service_type=self.service_type,
			service_category=self.service_category,
			submitted_amount=self.amount if use_submitted else None,
			use_submitted_amount=use_submitted,
			modification_reason=self.modification_reason,
		)
		self.service_charge_rate = resolved["rate_name"]
		self.default_amount = resolved["default_amount"]
		self.amount = resolved["amount"]
		self.is_amount_modified = resolved["is_amount_modified"]
		self.allow_modification_applied = resolved["allow_modification_applied"]
		self.amount_modified_by = resolved["amount_modified_by"]
		self.modification_reason = resolved["modification_reason"]

	def _create_debt_ledger_entry(self) -> None:
		entry_type = CHARGE_TO_ENTRY_TYPE[self.charge_category]
		make_debt_ledger_entry(
			contract_name=self.service_contract,
			entry_type=entry_type,
			amount=self.amount,
			ref_dt="Service Charge",
			ref_dn=self.name,
			description=self.description or f"{_(self.charge_category)}: {self.contract_service}",
			reference_date=self.posting_date,
			covered_services=[self.contract_service] if self.contract_service else None,
		)

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def on_trash(self):
		block_finalized_document_trash(self)


def calculate_paid_surcharge_credit(
	monthly_bill: str,
	corrected_service_nets: dict,
	prior_credited: Decimal | float | int,
	quantum: Decimal,
	*, allocations=None, prior_by_debt=None, prior_restricted=None, lock=False,
) -> Decimal:
	"""Return additional credit for overpaid automatic late charges after previous restitutions."""
	charges = frappe.db.sql(
		"""
		SELECT sc.name, sc.contract_service, sc.calculation_breakdown_json, sc.amount,
		       dle.name AS obligation, dle.amount AS ledger_amount, dle.paid_amount,
		       dle.advance_applied_amount, dle.restricted_settled_amount
		FROM `tabService Charge` sc
		LEFT JOIN `tabDebt Ledger Entry` dle ON dle.reference_doctype = 'Service Charge'
		 AND dle.reference_name = sc.name AND dle.docstatus != 2
		WHERE sc.source_monthly_bill = %s AND sc.docstatus = 1 AND sc.is_automatic_late_surcharge = 1
		ORDER BY sc.name
		""" + (" FOR UPDATE" if lock else ""),
		(monthly_bill,),
		as_dict=True,
	)
	zero = Decimal("0").quantize(quantum)
	if not charges:
		return zero
	original_total = to_decimal(frappe.db.get_value("Monthly Bill", monthly_bill, "grand_total"), quantum)
	net = {k: to_decimal(v, quantum) for k, v in corrected_service_nets.items()}
	target_total = sum(net.values(), zero)
	credited = to_decimal(prior_credited, quantum)
	excess = zero
	components = []
	seen: set[str] = set()
	for charge in charges:
		if charge.name in seen or not charge.obligation or charge.amount != charge.ledger_amount:
			frappe.throw(_("Cannot reconcile the obligation of surcharge {0}.").format(charge.name))
		seen.add(charge.name)
		paid = to_decimal(charge.paid_amount, quantum) + to_decimal(charge.advance_applied_amount, quantum)
		if paid <= zero:
			continue
		try:
			slices = json.loads(charge.calculation_breakdown_json)
			corrected = Decimal("0")
			recorded = Decimal("0")
			for interval in slices:
				old_total = to_decimal(interval.get("economic_total", original_total), quantum)
				settled = old_total - to_decimal(interval["bill_balance"], quantum)
				balance = max(zero, target_total - settled)
				basis = (
					reconcile_largest_remainder(balance, net, quantum).get(charge.contract_service, zero)
					if balance
					else zero
				)
				days = int(interval["days"])
				method = interval["calculation_mode"]
				rate_val = Decimal(str(interval["rate_value"]))
				if method not in ("Daily Percentage", "Daily Fixed Amount"):
					raise ValueError
				if basis > zero:
					corrected += compute_daily_surcharge_slice(basis, rate_val, days, method)
				recorded += Decimal(str(interval["raw_surcharge"]))
			if to_decimal(recorded, quantum) != to_decimal(charge.amount, quantum):
				raise ValueError
		except (KeyError, TypeError, ValueError, ArithmeticError):
			frappe.throw(_("Cannot reconstruct the historical calculation of surcharge {0}.").format(charge.name))
		overpaid = max(zero, paid - to_decimal(corrected, quantum))
		excess += overpaid
		components.append((charge, overpaid))
	remaining = max(zero, excess - credited)
	if allocations is not None:
		for charge, overpaid in components:
			prior = (prior_by_debt or {}).get(charge.obligation, zero)
			amount = min(remaining, max(zero, overpaid - prior))
			if amount:
				used = (prior_restricted or {}).get(charge.obligation, zero)
				restricted = max(zero, to_decimal(charge.restricted_settled_amount, quantum) - used)
				allocations[charge.obligation] = {"amount": amount, "restricted": min(amount, restricted)}
				remaining -= amount
	return max(zero, excess - credited)


def _build_daily_balance_intervals(
	grand_total: Decimal,
	current_outstanding: Decimal,
	due_dt: date,
	d_from_excl: int,
	d_to_incl: int,
	events: list[tuple[date, Decimal]],
	quantum: Decimal,
) -> list[tuple[int, int, Decimal]]:
	"""Build contiguous day intervals (u, v, remaining_bill_balance) over (d_from_excl, d_to_incl]."""
	zero = Decimal("0").quantize(quantum)
	if d_to_incl <= d_from_excl:
		return []

	traced_total = sum((amt for _dt, amt in events), zero).quantize(quantum)
	actual_settled = max(zero, (grand_total - current_outstanding).quantize(quantum))
	untraced_baseline = max(zero, (actual_settled - traced_total).quantize(quantum))

	intervals: list[tuple[int, int, Decimal]] = []
	curr_u = d_from_excl
	curr_bal: Decimal | None = None

	for day_idx in range(d_from_excl + 1, d_to_incl + 1):
		day_date = add_days(due_dt, day_idx)
		cum_settled = untraced_baseline
		for ev_dt, amt in events:
			if ev_dt < day_date:
				cum_settled += amt
		cum_settled = min(grand_total, cum_settled).quantize(quantum)
		rem_bal = max(zero, (grand_total - cum_settled).quantize(quantum))

		if curr_bal is None:
			curr_bal = rem_bal
			curr_u = day_idx - 1
		elif rem_bal != curr_bal:
			intervals.append((curr_u, day_idx - 1, curr_bal))
			curr_u = day_idx - 1
			curr_bal = rem_bal

	if curr_bal is not None:
		intervals.append((curr_u, d_to_incl, curr_bal))
	return intervals


def project_monthly_bill_late_surcharges(
	dle_name: str, evaluation_date: str | date, *, lock: bool = False,
) -> list[dict]:
	"""Project unbilled late-payment surcharges for one monthly obligation."""
	return project_monthly_bill_late_surcharges_batch([dle_name], evaluation_date, lock=lock).get(dle_name, [])


def project_monthly_bill_late_surcharges_batch(dle_names, evaluation_date, *, lock=False) -> dict:
	"""Load bill economics, dated rate inputs and settlement facts once for the entire selection."""
	names = sorted({name for name in dle_names if name})
	if not names or not evaluation_date:
		return {}
	evaluation_date = getdate(evaluation_date)
	probes = frappe.get_all(
		"Debt Ledger Entry", filters={
			"name": ["in", names], "docstatus": ["!=", 2], "entry_type": "Monthly Fee",
			"reference_doctype": "Monthly Bill", "due_date": ["<", evaluation_date],
		}, fields=["name", "reference_name"],
	)
	bill_names = sorted({row.reference_name for row in probes if row.reference_name})
	if not bill_names:
		return {}
	if lock:
		bases = {name: get_effective_surcharge_basis(name, for_update=True) for name in bill_names}
		obligations = {
			name: get_monthly_bill_obligations(name, operative_only=True, for_update=True) for name in bill_names
		}
	else:
		bases = get_effective_surcharge_bases(bill_names)
		obligations = get_monthly_bill_obligations_batch(bill_names, operative_only=True)
	quantum, _ = get_currency_quantum()
	events = get_chronological_settlements_batch([row for rows in obligations.values() for row in rows], quantum)
	service_names = {name for basis in bases.values() for name in basis["corrected_service_nets"]}
	service_info = {
		row.name: (row.service_type, row.service_category)
		for row in frappe.get_all(
			"Contract Service", filters={"name": ["in", sorted(service_names)]},
			fields=["name", "service_type", "service_category"],
		)
	} if service_names else {}
	service_types = {stype for stype, category in service_info.values() if stype}
	service_types.update(item["service_type"] for basis in bases.values() for item in basis["items"] if item["service_type"])
	policies = load_late_payment_policy_revisions(service_types)
	rate_catalog = get_daily_surcharge_rates({
		row.late_payment_charge_type for rows in policies.values() for row in rows
		if row.enable_late_payment_charges and row.late_payment_charge_type
	})
	billed_through = {}
	lock_sql = "FOR UPDATE" if lock else ""
	for row in frappe.db.sql(
		f"""
		SELECT source_dle, contract_service, billed_to_day
		FROM `tabService Charge`
		WHERE docstatus = 1 AND is_automatic_late_surcharge = 1 AND source_dle IN %s
		ORDER BY source_dle, contract_service, billed_to_day DESC
		{lock_sql}
		""", (tuple(sorted(row.name for row in probes)),), as_dict=True,
	):
		billed_through.setdefault((row.source_dle, row.contract_service), cint(row.billed_to_day))

	output = {}
	for probe in probes:
		basis = bases.get(probe.reference_name)
		related = obligations.get(probe.reference_name, [])
		dle = next((row for row in related if row.name == probe.name), None)
		if not basis or cint(basis["docstatus"]) != 1 or not dle or not dle.due_date:
			continue
		if not basis["has_effective_adjustments"]:
			related = [dle]
		output[dle.name] = _project_monthly_surcharge(
			dle, related, basis, evaluation_date, quantum, events, service_info, policies, rate_catalog,
			billed_through,
		)
	return output


def _project_monthly_surcharge(
	dle, related, basis, evaluation_date, quantum, events, service_info, policies, rate_catalog, billed_through,
):
	zero = Decimal("0").quantize(quantum)
	if basis.get("has_effective_adjustments"):
		grand_total = basis["effective_target_amount"]
		current_outstanding = sum((to_decimal(entry.outstanding_amount, quantum) for entry in related), zero)
	else:
		grand_total = to_decimal(dle.amount, quantum)
		current_outstanding = to_decimal(dle.outstanding_amount, quantum)

	if grand_total < quantum or current_outstanding < quantum:
		return []

	due_dt = getdate(dle.due_date)
	eval_dt = getdate(evaluation_date)
	d_raw = max(0, (eval_dt - due_dt).days)
	if d_raw == 0:
		return []

	items = basis.get("items") or []
	if not items and not basis.get("corrected_service_nets"):
		return []

	meta_by_cs: dict[str, tuple[str | None, str | None]] = {}
	for row in items:
		cs_name = row.get("contract_service")
		if cs_name and (cs_name not in meta_by_cs or not meta_by_cs[cs_name][0]):
			meta_by_cs[cs_name] = (row.get("service_type"), row.get("service_category"))

	net_by_cs = {
		str(name): to_decimal(amount, quantum)
		for name, amount in (basis.get("corrected_service_nets") or {}).items()
	}
	if sum(net_by_cs.values(), zero) < quantum:
		return []

	bill_name = basis["bill_name"]
	bill_end_date = basis.get("end_date")
	settlement_events = sorted(
		(event for row in related for event in events.get(row.name, ())), key=lambda item: item[0],
	)

	projections: list[dict] = []
	for cs_name in sorted(net_by_cs.keys()):
		if net_by_cs[cs_name] < quantum:
			continue

		st_name, cat_name = meta_by_cs.get(cs_name, (None, None))
		if not st_name:
			st_name, cat_name = service_info.get(cs_name, (None, cat_name))
		if not st_name:
			continue

		policy = select_late_payment_policy(policies, st_name, due_dt, bill_end_date)
		if not policy or not cint(policy.get("enable_late_payment_charges")):
			continue

		grace_days = cint(policy.get("late_payment_grace_days") or 0)
		max_days = cint(policy.get("late_payment_max_days") or 0)
		method = policy.get("late_payment_calculation_method")
		charge_type = policy.get("late_payment_charge_type")
		if max_days <= 0 or not method or not charge_type:
			continue

		if grace_days > 0 and d_raw < grace_days:
			continue
		if grace_days == 0 and d_raw < 1:
			continue

		d_eff = min(d_raw, max_days)
		d_billed = billed_through.get((dle.name, cs_name), 0)
		if d_eff <= d_billed:
			continue

		intervals = _build_daily_balance_intervals(
			grand_total=grand_total,
			current_outstanding=current_outstanding,
			due_dt=due_dt,
			d_from_excl=d_billed,
			d_to_incl=d_eff,
			events=settlement_events,
			quantum=quantum,
		)
		if not intervals:
			continue

		raw_total = Decimal("0")
		slices: list[dict] = []
		last_rate = None

		rate_changes = set()
		for candidate in get_daily_surcharge_rate_candidates(
			rate_catalog[1].get((charge_type, method), ()), st_name, cat_name,
		):
			rate_changes.add((getdate(candidate.effective_from) - due_dt).days - 1)
			if candidate.effective_to:
				rate_changes.add((getdate(candidate.effective_to) - due_dt).days)
		rated_intervals = []
		for start, end, balance in intervals:
			bounds = [start, *sorted(day for day in rate_changes if start < day < end), end]
			rated_intervals.extend((left, right, balance) for left, right in zip(bounds, bounds[1:]))

		for u, v, rem_bill_bal in rated_intervals:
			delta_d = v - u
			if delta_d <= 0 or rem_bill_bal < quantum:
				continue
			rem_by_cs = reconcile_largest_remainder(rem_bill_bal, net_by_cs, quantum)
			r_s = rem_by_cs.get(cs_name, zero)
			if r_s < quantum:
				continue

			rate_date = add_days(due_dt, v)
			rate = resolve_service_charge_rate(
				charge_type=charge_type,
				target_date=rate_date,
				service_type=st_name,
				service_category=cat_name,
				calculation_mode=method,
				rate_catalog=rate_catalog,
			)
			last_rate = rate
			rate_val = Decimal(str(rate.amount))
			slice_raw = compute_daily_surcharge_slice(r_s, rate_val, delta_d, method)

			raw_total += slice_raw
			slices.append(
				{
					"from_day": u + 1,
					"to_day": v,
					"days": delta_d,
					"economic_total": str(grand_total),
					"bill_balance": float(rem_bill_bal),
					"service_balance": float(r_s),
					"rate_name": rate.name,
					"rate_value": float(rate_val),
					"calculation_mode": method,
					"raw_surcharge": str(slice_raw),
				}
			)

		final_amt = to_decimal(raw_total, quantum)
		if final_amt < quantum or not last_rate:
			continue

		projections.append(
			{
				"service_contract": dle.service_contract,
				"contract_service": cs_name,
				"service_type": st_name,
				"service_category": cat_name,
				"charge_type": charge_type,
				"service_charge_rate": last_rate.name,
				"calculation_mode": method,
				"source_monthly_bill": bill_name,
				"source_dle": dle.name,
				"billed_from_day": d_billed + 1,
				"billed_to_day": d_eff,
				"surcharge_days": d_eff - d_billed,
				"amount": final_amt,
				"breakdown": slices,
			}
		)

	return projections


def materialize_monthly_bill_late_surcharges(
	dle_name: str,
	evaluation_date: str | date,
	trigger_doctype: str,
	trigger_name: str,
) -> list[dict]:
	"""Atomically create and submit automatic late-payment Service Charges and DLEs for an overdue bill."""
	contract = frappe.db.get_value("Debt Ledger Entry", dle_name, "service_contract")
	if not contract:
		return []
	frappe.db.get_value("Service Contract", contract, "name", for_update=True)
	projections = project_monthly_bill_late_surcharges(dle_name, evaluation_date, lock=True)
	if not projections:
		return []

	eval_dt = getdate(evaluation_date)
	created: list[dict] = []

	for proj in projections:
		sc_doc = frappe.get_doc(
			{
				"doctype": "Service Charge",
				"posting_date": eval_dt,
				"service_contract": proj["service_contract"],
				"contract_service": proj["contract_service"],
				"charge_type": proj["charge_type"],
				"service_charge_rate": proj["service_charge_rate"],
				"default_amount": float(proj["amount"]),
				"amount": float(proj["amount"]),
				"is_automatic_late_surcharge": 1,
				"source_monthly_bill": proj["source_monthly_bill"],
				"source_dle": proj["source_dle"],
				"billed_from_day": proj["billed_from_day"],
				"billed_to_day": proj["billed_to_day"],
				"surcharge_days": proj["surcharge_days"],
				"trigger_doctype": trigger_doctype,
				"trigger_name": trigger_name,
				"calculation_breakdown_json": json.dumps(proj["breakdown"]),
				"description": _(
					"Automatic late payment surcharge for {0} (days {1}-{2}, {3} days)."
				).format(
					proj["source_monthly_bill"],
					proj["billed_from_day"],
					proj["billed_to_day"],
					proj["surcharge_days"],
				),
			}
		)
		sc_doc.flags._authorized_auto_surcharge = True
		sc_doc.insert(ignore_permissions=True)
		sc_doc.flags._authorized_auto_surcharge = True
		sc_doc.submit()

		surcharge_dle = frappe.db.get_value(
			"Debt Ledger Entry",
			{"reference_doctype": "Service Charge", "reference_name": sc_doc.name, "docstatus": ["!=", 2]},
			"name",
		)
		created.append(
			{
				"service_charge": sc_doc.name,
				"debt_ledger_entry": surcharge_dle,
				"contract_service": proj["contract_service"],
				"source_monthly_bill": proj["source_monthly_bill"],
				"source_dle": proj["source_dle"],
				"surcharge_days": proj["surcharge_days"],
				"amount": proj["amount"],
			}
		)

	return created


def on_automatic_monthly_advance_settlement(debt, method=None) -> None:
	"""Materialize overdue surcharges before the monthly principal balance changes."""
	materialize_monthly_bill_late_surcharges(debt.name, local_today(), debt.doctype, debt.name)


def reverse_triggered_late_surcharges(trigger_doctype: str, trigger_name: str) -> list[str]:
	"""Atomically cancel automatic late surcharges created by trigger_doctype/trigger_name."""
	if not trigger_doctype or not trigger_name:
		return []

	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabService Charge`
		WHERE docstatus = 1
		  AND is_automatic_late_surcharge = 1
		  AND trigger_doctype = %s
		  AND trigger_name = %s
		ORDER BY name ASC
		FOR UPDATE
		""",
		(trigger_doctype, trigger_name),
		as_dict=True,
	)
	cancelled: list[str] = []
	for row in rows:
		sc_doc = frappe.get_doc("Service Charge", row.name)
		sc_doc.flags.ignore_permissions = True
		sc_doc.cancel()
		cancelled.append(sc_doc.name)
	return cancelled


@frappe.whitelist(methods=["POST"])
def get_service_charge_preview(
	contract_service: str,
	charge_type: str,
	posting_date: str | None = None,
) -> dict:
	"""Preview service metadata and default rate for a draft Service Charge."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	if not (
		frappe.has_permission("Service Charge", "create")
		or frappe.has_permission("Service Charge", "write")
	):
		frappe.throw(_("Not permitted to access Service Charge."), frappe.PermissionError)

	cs = frappe.db.get_value(
		"Contract Service",
		contract_service,
		["service_contract", "service_type", "service_category", "status"],
		as_dict=True,
	)
	if not cs:
		frappe.throw(_("Contract Service {0} does not exist.").format(contract_service))
	frappe.has_permission("Contract Service", "read", doc=contract_service, throw=True)
	if cs.service_contract:
		frappe.has_permission("Service Contract", "read", doc=cs.service_contract, throw=True)

	resolved = resolve_and_validate_charge_amount(
		charge_type=charge_type,
		target_date=posting_date or today(),
		service_type=cs.service_type,
		service_category=category_on_date(contract_service, posting_date or today()),
	)
	return {
		"service_contract": cs.service_contract,
		"service_type": cs.service_type,
		"service_category": category_on_date(contract_service, posting_date or today()),
		"charge_category": resolved["charge_category"],
		"service_charge_rate": resolved["rate_name"],
		"default_amount": resolved["default_amount"],
		"amount": resolved["default_amount"],
		"allow_modification_applied": resolved["allow_modification_applied"],
	}


@frappe.whitelist(methods=["POST"])
def can_create_infraction_suspension(service_charge: str) -> dict:
	"""Check whether an infraction Service Status Cycle can be initiated from this Service Charge."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	frappe.has_permission("Service Charge", "read", throw=True)

	doc = frappe.get_doc("Service Charge", service_charge)
	doc.check_permission("read")
	if doc.contract_service:
		frappe.has_permission("Contract Service", "read", doc=doc.contract_service, throw=True)
	if doc.service_contract:
		frappe.has_permission("Service Contract", "read", doc=doc.service_contract, throw=True)
	if doc.docstatus != 1 or doc.charge_category != "Fine":
		return {"eligible": False}
	if not frappe.has_permission("Service Status Cycle", "create"):
		return {"eligible": False}

	allows_inf = cint(frappe.db.get_value("Service Charge Type", doc.charge_type, "allows_infraction_suspension"))
	if not allows_inf:
		return {"eligible": False}

	cs_status = frappe.db.get_value("Contract Service", doc.contract_service, "status")
	if cs_status != "Active":
		return {"eligible": False}

	policy = get_effective_policy_revision(doc.service_type, today())
	fine_reasons = [
		reason.name for row in policy.get("allowed_reasons", [])
		if (reason := available_reason(row["administrative_reason"])) and reason.requires_unpaid_fine
	]
	if not policy["is_suspendable"] or not fine_reasons:
		return {"eligible": False}

	quantum, _prec = get_currency_quantum()
	dle = frappe.db.get_value(
		"Debt Ledger Entry",
		{"reference_doctype": "Service Charge", "reference_name": doc.name},
		["name", "outstanding_amount"],
		as_dict=True,
	)
	if not dle or to_decimal(dle.outstanding_amount, quantum) < quantum:
		return {"eligible": False}

	open_cycle = frappe.db.exists(
		"Service Status Cycle",
		{
			"contract_service": doc.contract_service,
			"status": ["not in", ["Completed", "Cancelled", "Closed by Termination"]],
		},
	)
	if open_cycle:
		return {"eligible": False}

	return {
		"eligible": True,
		"service_contract": doc.service_contract,
		"contract_service": doc.contract_service,
		"service_charge": doc.name,
		"fine_reasons": fine_reasons,
	}


def get_receipt_settled_automatic_surcharges(receipt_names: list[str]) -> list[dict]:
	"""Batch-read automatic late payment surcharges materialized and settled on the given Payment Receipts."""
	receipts = sorted({r for r in (receipt_names or []) if r})
	if not receipts:
		return []
	return frappe.db.sql(
		"""
		SELECT sc.trigger_name AS receipt, sc.source_monthly_bill,
		       dle.name AS debt_ledger_entry, dle.billing_period, dle.description, dle.paid_amount
		FROM `tabService Charge` sc
		INNER JOIN `tabDebt Ledger Entry` dle
		  ON dle.reference_doctype = 'Service Charge' AND dle.reference_name = sc.name
		WHERE sc.docstatus = 1
		  AND sc.is_automatic_late_surcharge = 1
		  AND sc.trigger_doctype = 'Payment Receipt'
		  AND sc.trigger_name IN %(receipts)s
		  AND dle.docstatus != 2
		  AND dle.paid_amount > 0
		ORDER BY sc.creation ASC, sc.name ASC
		""",
		{"receipts": tuple(receipts)},
		as_dict=True,
	)


def on_debt_effect(doc, method=None) -> None:
	if doc.reference_doctype != "Service Charge" or not doc.reference_name or doc.docstatus == 2:
		return
	source = frappe.db.get_value(
		"Service Charge", doc.reference_name, ["docstatus", "status"], as_dict=True, for_update=True,
	)
	if source and source.docstatus == 1:
		status = doc.status
		if source.status != status:
			frappe.db.set_value("Service Charge", doc.reference_name, "status", status, update_modified=False)


def has_submitted_bill_surcharges(monthly_bill: str) -> bool:
	"""Owner check returning True when submitted Service Charges reference `monthly_bill`."""
	if not monthly_bill:
		return False
	return bool(frappe.db.exists("Service Charge", {"source_monthly_bill": monthly_bill, "docstatus": 1}))


def get_source_monthly_bill_for_charge(charge_name: str) -> str | None:
	"""Owner lookup returning `source_monthly_bill` for a Service Charge."""
	if not charge_name:
		return None
	return frappe.db.get_value("Service Charge", charge_name, "source_monthly_bill")


def get_triggered_automatic_surcharge_names(trigger_doctype: str, trigger_name: str) -> list[str]:
	"""Return submitted automatic late-payment Service Charge names materialized by `trigger_doctype`/`trigger_name`."""
	if not trigger_doctype or not trigger_name:
		return []
	return list(
		frappe.get_all(
			"Service Charge",
			filters={
				"docstatus": 1,
				"is_automatic_late_surcharge": 1,
				"trigger_doctype": trigger_doctype,
				"trigger_name": trigger_name,
			},
			pluck="name",
		)
		or ()
	)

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

from qota.billing.doctype.service_charge_rate.service_charge_rate import (
	resolve_and_validate_charge_amount,
	resolve_service_charge_rate,
)
from qota.billing.regularization_history import get_effective_bill_adjustments
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	assert_no_pending_contract_payment_verification,
	clear_and_delete_debt,
	get_monthly_bill_obligations,
	has_pending_contract_payment_verification,
	make_debt_ledger_entry,
)
from qota.common.dates import local_today
from qota.common.money import get_currency_quantum, reconcile_largest_remainder, to_decimal
from qota.service_management.doctype.service_type.service_type import (
	MissingPolicyRevision,
	get_effective_policy_revision,
)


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
		excl = (
			self.trigger_name
			if cint(self.is_automatic_late_surcharge) and self.trigger_doctype == "Payment Receipt"
			else None
		)
		assert_no_pending_contract_payment_verification(
			self.service_contract,
			exclude_receipt=excl,
			operation_label=_("Service Charge"),
			for_update=cint(self.docstatus) == 1,
		)
		self._validate_charge_type_and_rate()

	def on_submit(self) -> None:
		quantum, _prec = get_currency_quantum()
		if to_decimal(self.amount, quantum) >= quantum:
			self.db_set("status", "Unpaid")
			self._create_debt_ledger_entry()
		else:
			self.db_set("status", "Paid")

	def before_cancel(self) -> None:
		assert_no_pending_contract_payment_verification(
			self.service_contract,
			operation_label=_("Service Charge Cancellation"),
			for_update=True,
		)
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
		clear_and_delete_debt("Service Charge", self.name)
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
		)


def _get_chronological_settlements(dle_name: str, quantum: Decimal) -> list[tuple[date, Decimal]]:
	"""Collect recorded cash and advance settlements once for each effective date."""
	events: list[tuple[date, Decimal]] = []

	receipt_rows = frappe.db.sql(
		"""
		SELECT DATE(pr.payment_date) AS event_date, pri.amount, pri.balance, pri.cash_portion, pri.advance_portion, pri.available_credit_portion
		FROM `tabPayment Receipt Item` pri
		INNER JOIN `tabPayment Receipt` pr ON pr.name = pri.parent
		WHERE pr.docstatus = 1
		  AND pr.status = 'Paid'
		  AND pri.debt_ledger_entry = %s
		  AND pri.amount > 0
		ORDER BY pr.payment_date ASC, pri.idx ASC
		""",
		(dle_name,),
		as_dict=True,
	)
	for row in receipt_rows:
		ev_dt = getdate(row.event_date)
		amt = to_decimal(row.cash_portion, quantum)
		if amt == 0 and not row.available_credit_portion and to_decimal(row.advance_portion, quantum) == 0:
			amt = to_decimal(row.amount, quantum) - to_decimal(row.balance, quantum)
		if amt >= quantum:
			events.append((ev_dt, amt))

	if frappe.db.exists("DocType", "Advance Ledger Entry"):
		adv_rows = frappe.db.sql(
			"""
			SELECT posting_date AS event_date, amount
			FROM `tabAdvance Ledger Entry`
			WHERE debt_ledger_entry = %s
			  AND entry_kind = 'Debit'
			  AND movement_type IN ('Automatic Application', 'Manual Application', 'Credit Application')
			  AND is_reversed = 0
			  AND amount > 0
			ORDER BY posting_datetime ASC, name ASC
			""",
			(dle_name,),
			as_dict=True,
		)
		for row in adv_rows:
			ev_dt = getdate(row.event_date)
			amt = to_decimal(row.amount, quantum)
			if amt >= quantum:
				events.append((ev_dt, amt))

	events.sort(key=lambda item: item[0])
	return events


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
	dle_name: str,
	evaluation_date: str | date,
	*,
	lock: bool = False,
) -> list[dict]:
	"""Project automatic daily late payment surcharges per Contract Service on an overdue Monthly Bill.

	Strictly returns [] for any obligation whose entry_type != 'Monthly Fee' or
	reference_doctype != 'Monthly Bill'. Reconciles net bill amounts and partial-payment
	remaining balances across Contract Services using Largest Remainder without fragmenting
	the Monthly Bill into multiple ledger entries.
	"""
	if not dle_name or not evaluation_date:
		return []

	dle = frappe.db.get_value(
		"Debt Ledger Entry",
		dle_name,
		[
			"name",
			"docstatus",
			"service_contract",
			"entry_type",
			"reference_doctype",
			"reference_name",
			"due_date",
			"amount",
			"outstanding_amount",
		],
		as_dict=True,
		for_update=lock,
	)
	if (
		not dle
		or cint(dle.docstatus) == 2
		or dle.entry_type != "Monthly Fee"
		or dle.reference_doctype != "Monthly Bill"
		or not dle.due_date
	):
		return []

	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)
	grand_total = to_decimal(dle.amount, quantum)
	current_outstanding = to_decimal(dle.outstanding_amount, quantum)
	adjustments = get_effective_bill_adjustments(dle.reference_name, for_update=lock)
	related = []
	if adjustments:
		related = get_monthly_bill_obligations(dle.reference_name, operative_only=True, for_update=lock)
		current_outstanding = sum((to_decimal(entry.outstanding_amount, quantum) for entry in related), zero)
		grand_total = to_decimal(adjustments[-1].target_amount, quantum)
	if grand_total < quantum or current_outstanding < quantum:
		return []

	due_dt = getdate(dle.due_date)
	eval_dt = getdate(evaluation_date)
	d_raw = max(0, (eval_dt - due_dt).days)
	if d_raw == 0:
		return []

	bill = frappe.db.get_value(
		"Monthly Bill",
		dle.reference_name,
		["name", "docstatus", "grand_total", "end_date", "posting_date"],
		as_dict=True,
	)
	if not bill or cint(bill.docstatus) != 1:
		return []

	items = frappe.db.sql(
		"""
		SELECT contract_service, service_type, service_category, amount
		FROM `tabMonthly Bill Item`
		WHERE parent = %s
		  AND COALESCE(contract_service, '') != ''
		ORDER BY contract_service ASC, idx ASC
		""",
		(bill.name,),
		as_dict=True,
	)
	if not items:
		return []

	gross_by_cs: dict[str, Decimal] = {}
	meta_by_cs: dict[str, tuple[str | None, str | None]] = {}
	for row in items:
		cs_name = row.contract_service
		amt = max(zero, to_decimal(row.amount, quantum))
		gross_by_cs[cs_name] = (gross_by_cs.get(cs_name, zero) + amt).quantize(quantum)
		if cs_name not in meta_by_cs or not meta_by_cs[cs_name][0]:
			meta_by_cs[cs_name] = (row.service_type, row.service_category)

	if sum(gross_by_cs.values(), zero) < quantum:
		return []

	net_by_cs = reconcile_largest_remainder(grand_total, gross_by_cs, quantum)
	if adjustments:
		corrected = json.loads(adjustments[-1].details)["corrected_service_nets"]
		net_by_cs = {name: to_decimal(amount, quantum) for name, amount in corrected.items()}
	settlement_events = [
		event
		for source in list(dict.fromkeys([row.name for row in related] or [dle.name]))
		for event in _get_chronological_settlements(source, quantum)
	]

	projections: list[dict] = []
	for cs_name in sorted(net_by_cs.keys()):
		if net_by_cs[cs_name] < quantum:
			continue

		st_name, cat_name = meta_by_cs.get(cs_name, (None, None))
		if not st_name:
			cs_info = frappe.db.get_value(
				"Contract Service", cs_name, ["service_type", "service_category"], as_dict=True
			)
			if cs_info:
				st_name = st_name or cs_info.service_type
				cat_name = cat_name or cs_info.service_category
		if not st_name:
			continue

		policy_date = due_dt
		try:
			policy = get_effective_policy_revision(st_name, policy_date)
		except MissingPolicyRevision:
			if bill.end_date:
				try:
					policy = get_effective_policy_revision(st_name, getdate(bill.end_date))
				except MissingPolicyRevision:
					continue
			else:
				continue

		if not cint(policy.get("enable_late_payment_charges")):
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
		lock_clause = "FOR UPDATE" if lock else ""
		billed_rows = frappe.db.sql(
			f"""
			SELECT billed_to_day
			FROM `tabService Charge`
			WHERE docstatus = 1
			  AND is_automatic_late_surcharge = 1
			  AND source_dle = %s
			  AND contract_service = %s
			ORDER BY billed_to_day DESC
			LIMIT 1
			{lock_clause}
			""",
			(dle.name, cs_name),
			as_dict=True,
		)
		d_billed = cint(billed_rows[0].billed_to_day) if billed_rows else 0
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
		for candidate in frappe.get_all(
			"Service Charge Rate",
			filters={"charge_type": charge_type, "docstatus": 1, "calculation_mode": method},
			fields=["scope", "service_type", "service_category", "effective_from", "effective_to"],
		):
			if candidate.scope != "General" and candidate.service_type != st_name:
				continue
			if candidate.scope == "Service Category" and candidate.service_category != cat_name:
				continue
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
			)
			last_rate = rate
			rate_val = Decimal(str(rate.amount))
			if method == "Daily Percentage":
				slice_raw = r_s * (rate_val / Decimal("100")) * Decimal(delta_d)
			else:
				slice_raw = rate_val * Decimal(delta_d)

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
				"source_monthly_bill": bill.name,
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
	if has_pending_contract_payment_verification(debt.service_contract, for_update=True):
		return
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
	if not (cint(policy.get("is_suspendable")) and cint(policy.get("allow_suspension_for_infraction"))):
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
	}

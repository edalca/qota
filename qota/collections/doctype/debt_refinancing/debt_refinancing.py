# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Debt Refinancing lifecycle: reservations, 3 interest modalities, progressive generation, and restructuring."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager, nullcontext
from datetime import date
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP, localcontext

import frappe
from qota.common.transactions import authorized_execution_plan
from frappe import _
from frappe.model.document import Document
from frappe.query_builder.functions import Coalesce, Count, Sum
from frappe.utils import add_days, cint, flt, get_datetime, getdate

from qota.billing.doctype.monthly_bill.monthly_bill import get_adjustment_fingerprint_rows
from qota.billing.doctype.service_charge.service_charge import (
	materialize_monthly_bill_late_surcharges,
	project_monthly_bill_late_surcharges_batch,
	reverse_triggered_late_surcharges,
)
from qota.collections.doctype.collections_settings.collections_settings import get_collections_settings
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	apply_dle_settlement,
	get_collectible_obligations,
	get_obligation_for_refinancing,
	get_monthly_fee_sources,
	get_monthly_bill_obligations,
	get_operative_monthly_bill,
	lock_contract_obligations_and_sources,
	make_debt_ledger_entry,
	release_dles_reservation,
	reserve_dles_for_refinancing,
	void_unsettled_debt_for_refinancing_reversal,
)
from qota.common.home import can_read_fields
from qota.common.dates import (
	add_months_anchored,
	compute_validity_expiration,
	format_period_mm_yyyy,
	local_now,
	local_today,
	real_period_days,
)
from qota.common.events import queue_domain_event
from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.common.money import to_decimal
from qota.collections.doctype.refinancing_settled_debt.refinancing_settled_debt import (
	authorize_refinancing_formalization,
	is_refinancing_formalizing,
)
from qota.common.transactions import DocumentWithProtectedChildren, block_document_rename, block_finalized_document_trash, validate_child_row_provenance


INTEREST_MODALITIES = ("No Interest", "Flat Interest", "Reducing Balance")


def compute_down_payment_expiration(base_dt, validity_days: int):
	"""Compute down payment reservation expiration in inclusive local calendar days."""
	return compute_validity_expiration(base_dt, validity_days)


class StaleRefinancingProposalError(frappe.ValidationError):
	"""Raised when live obligations or accrued interest drifted materially since proposal capture."""


def compute_amortization_schedule(
	principal: Decimal | float | int | str,
	installments: int,
	modality: str,
	annual_rate: Decimal | float | int | str,
	start_date: date | str,
	installment_due_days: int = 15,
	*,
	non_capitalized_interest: Decimal | float | int | str = 0,
	start_installment_number: int = 1,
	anchor_day: int | None = None,
	period_start_anchor: date | str | None = None,
	quantum: Decimal | None = None,
	installment_target: Decimal | None = None,
) -> list[dict]:
	"""Compute an exact Decimal amortization schedule under No Interest, Flat Interest, or Reducing Balance."""
	if quantum is None:
		quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)

	n = cint(installments)
	if n < 1:
		frappe.throw(_("Number of installments must be at least 1."))
	if modality not in INTEREST_MODALITIES:
		frappe.throw(_("Invalid interest modality '{0}'.").format(modality))

	p0 = to_decimal(principal, quantum)
	nc0 = to_decimal(non_capitalized_interest, quantum)
	if p0 < zero or nc0 < zero:
		frappe.throw(_("Principal and non-capitalized interest cannot be negative."))
	if installment_target is None and p0 > zero and p0 < quantum * n:
		frappe.throw(_("Each installment principal must be at least one currency unit ({0}).").format(quantum))
	if p0 == zero and nc0 < quantum * n:
		frappe.throw(_("Financed amount must be positive for all installments."))

	rate_pct = Decimal(str(annual_rate or 0))
	if rate_pct < Decimal("0"):
		frappe.throw(_("Annual interest rate cannot be negative."))
	if modality == "No Interest":
		rate_pct = Decimal("0")

	start_dt = getdate(start_date)
	day_anchor = cint(anchor_day) if anchor_day else start_dt.day
	due_days = max(0, cint(installment_due_days))

	with localcontext() as ctx:
		ctx.prec = 28
		ctx.rounding = ROUND_HALF_UP
		monthly_rate = (rate_pct / Decimal("100")) / Decimal("12")

		# Spread non-capitalized interest evenly without generating interest on it
		nc_base = (nc0 / Decimal(n)).quantize(quantum, rounding=ROUND_HALF_UP) if nc0 > zero else zero
		nc_remaining = nc0

		p_remaining = p0
		p_base_even = (p0 / Decimal(n)).quantize(quantum, rounding=ROUND_HALF_UP) if p0 > zero else zero

		french_pmt = zero
		if modality == "Reducing Balance" and monthly_rate > Decimal("0") and p0 > zero:
			factor = (Decimal("1") + monthly_rate) ** n
			french_pmt = (p0 * (monthly_rate * factor) / (factor - Decimal("1"))).quantize(
				quantum, rounding=ROUND_HALF_UP
			)

		flat_monthly_int = (
			(p0 * monthly_rate).quantize(quantum, rounding=ROUND_HALF_UP)
			if modality == "Flat Interest" and monthly_rate > Decimal("0") and p0 > zero
			else zero
		)

		rows: list[dict] = []
		for idx in range(n):
			is_last = idx == n - 1
			remaining_after = n - 1 - idx
			opening_p = p_remaining

			sched_gen_date = add_months_anchored(start_dt, idx, day_anchor)
			if idx == 0 and period_start_anchor:
				p_start = getdate(period_start_anchor)
			else:
				p_start = add_months_anchored(start_dt, idx - 1, day_anchor)
			due_dt = add_days(sched_gen_date, due_days)

			if opening_p == zero:
				p_amt = zero
				int_amt = zero
			elif modality == "No Interest":
				if is_last:
					p_amt = p_remaining
				else:
					p_amt = min(p_base_even, p_remaining - quantum * remaining_after)
				int_amt = zero
			elif modality == "Flat Interest":
				if is_last:
					p_amt = p_remaining
				else:
					p_amt = min(p_base_even, p_remaining - quantum * remaining_after)
				int_amt = flat_monthly_int
			else:
				# Reducing Balance (French)
				if monthly_rate == Decimal("0"):
					p_amt = p_remaining if is_last else min(p_base_even, p_remaining - quantum * remaining_after)
					int_amt = zero
				else:
					int_amt = (p_remaining * monthly_rate).quantize(quantum, rounding=ROUND_HALF_UP)
					if is_last:
						p_amt = p_remaining
					else:
						raw_p = french_pmt - int_amt
						min_p = quantum
						max_p = (p_remaining - quantum * remaining_after).quantize(quantum)
						p_amt = max(min_p, min(raw_p, max_p)).quantize(quantum)

			if nc0 == zero:
				nc_amt = zero
			elif is_last:
				nc_amt = nc_remaining
			else:
				nc_amt = min(nc_base, nc_remaining).quantize(quantum)

			if installment_target is not None and not is_last:
				balance_due = opening_p + int_amt + nc_remaining
				if balance_due <= installment_target:
					p_amt = opening_p
					nc_amt = nc_remaining
				else:
					p_amt = min(opening_p, max(zero, installment_target - int_amt - nc_amt))
					nc_amt = min(nc_remaining, max(zero, installment_target - int_amt - p_amt))

			closing_p = (p_remaining - p_amt).quantize(quantum)
			total_amt = (p_amt + int_amt + nc_amt).quantize(quantum)

			rows.append(
				{
					"installment_number": start_installment_number + idx,
					"period_start_date": p_start,
					"scheduled_generation_date": sched_gen_date,
					"due_date": due_dt,
					"opening_principal": opening_p,
					"principal_amount": p_amt,
					"interest_amount": int_amt,
					"non_capitalized_interest_amount": nc_amt,
					"installment_amount": total_amt,
					"amount": total_amt,
					"closing_principal": closing_p,
					"is_early_generated": 0,
					"status": "Pending Generation",
				}
			)

			p_remaining = closing_p
			nc_remaining = (nc_remaining - nc_amt).quantize(quantum)
			if installment_target is not None and p_remaining == zero and nc_remaining == zero:
				break

		return rows


def compute_proportional_accrued_interest(
	ref_doc: Document,
	as_of_date: date | str,
	quantum: Decimal | None = None,
) -> Decimal:
	"""Compute exact proportional accrued interest for the active monthly period up to as_of_date.

	Uses actual elapsed days over the real period length (28/29/30/31 days), respects
	chronological capital-reducing revisions inside the period, caps at ordinary scheduled
	monthly interest, and never adds penalties or late interest.
	"""
	if quantum is None:
		quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)

	modality = ref_doc.interest_modality or "No Interest"
	rate_pct = Decimal(str(ref_doc.annual_interest_rate or 0))
	unissued_p = to_decimal(ref_doc.unissued_principal, quantum)
	if modality == "No Interest" or rate_pct <= Decimal("0") or unissued_p < quantum:
		return zero

	eval_dt = getdate(as_of_date)
	pending_rows = [
		row for row in (ref_doc.amortization_schedule or []) if row.status == "Pending Generation"
	]
	if not pending_rows:
		return zero

	next_row = sorted(pending_rows, key=lambda r: cint(r.installment_number))[0]
	period_end = getdate(next_row.scheduled_generation_date or next_row.due_date)
	if next_row.period_start_date:
		period_start = getdate(next_row.period_start_date)
	else:
		anchor = cint(ref_doc.anchor_day) or period_end.day
		period_start = add_months_anchored(period_end, -1, anchor)

	if eval_dt <= period_start:
		return zero

	total_period_days = real_period_days(period_start, period_end)
	if total_period_days <= 0:
		return zero

	eff_end = min(eval_dt, period_end)
	if modality == "Flat Interest":
		# The scheduled interest records the contractual flat base for this period.
		# Ordinary principal installments do not reduce that base.
		scheduled = to_decimal(next_row.interest_amount, quantum)
		return (scheduled * Decimal((eff_end - period_start).days) / Decimal(total_period_days)).quantize(
			quantum, rounding=ROUND_HALF_UP
		)

	# Reconstruct capital changes within (period_start, eff_end) in chronological order
	capital_revs = []
	for rev in (ref_doc.revisions or []):
		if rev.revision_type in (
			"Early Installment",
			"Capital Payment - Reduce Term",
			"Capital Payment - Reduce Installment",
		):
			rev_dt = getdate(rev.effective_date)
			delta_p = to_decimal(rev.principal_settled_delta, quantum)
			if period_start < rev_dt < eff_end and delta_p > zero:
				capital_revs.append((rev_dt, delta_p))
	capital_revs.sort(key=lambda item: item[0])

	# Working backward from current unissued_p gives capital active at period_start
	total_mid_reduction = sum((d for _dt, d in capital_revs), zero)
	active_principal = (unissued_p + total_mid_reduction).quantize(quantum)

	with localcontext() as ctx:
		ctx.prec = 28
		ctx.rounding = ROUND_HALF_UP
		monthly_rate = (rate_pct / Decimal("100")) / Decimal("12")

		raw_accrued = Decimal("0")
		cursor = period_start
		for rev_dt, delta_p in capital_revs:
			span_days = (rev_dt - cursor).days
			if span_days > 0 and active_principal > zero:
				raw_accrued += (active_principal * monthly_rate) * Decimal(span_days) / Decimal(total_period_days)
			active_principal = max(zero, (active_principal - delta_p).quantize(quantum))
			cursor = rev_dt

		tail_days = (eff_end - cursor).days
		if tail_days > 0 and active_principal > zero:
			raw_accrued += (active_principal * monthly_rate) * Decimal(tail_days) / Decimal(total_period_days)

		accrued = raw_accrued.quantize(quantum, rounding=ROUND_HALF_UP)

	cap_interest = to_decimal(next_row.interest_amount, quantum)
	if cap_interest > zero:
		accrued = min(accrued, cap_interest)
	return max(zero, accrued).quantize(quantum)


def _serialize_schedule(rows) -> str:
	payload = []
	for r in rows or []:
		payload.append(
			{
				"name": getattr(r, "name", None),
				"installment_number": cint(r.installment_number),
				"period_start_date": str(r.period_start_date) if r.period_start_date else None,
				"scheduled_generation_date": str(r.scheduled_generation_date) if r.scheduled_generation_date else None,
				"effective_generation_date": str(r.effective_generation_date) if r.effective_generation_date else None,
				"due_date": str(r.due_date) if r.due_date else None,
				"opening_principal": float(r.opening_principal or 0),
				"principal_amount": float(r.principal_amount or 0),
				"interest_amount": float(r.interest_amount or 0),
				"non_capitalized_interest_amount": float(r.non_capitalized_interest_amount or 0),
				"installment_amount": float(r.installment_amount or r.amount or 0),
				"closing_principal": float(r.closing_principal or 0),
				"is_early_generated": cint(r.is_early_generated),
				"status": r.status,
				"debt_ledger_entry": r.debt_ledger_entry,
			}
		)
	return json.dumps(payload)


def _compute_capture_fingerprint(
	dle_entries: list[tuple[str, Decimal]],
	projected_surcharges_total: Decimal,
	prior_unissued_principal: Decimal,
	prior_accrued_interest: Decimal,
) -> str:
	canonical = {
		"dles": sorted((name, str(amt)) for name, amt in dle_entries),
		"projected_surcharges_total": str(projected_surcharges_total),
		"prior_unissued_principal": str(prior_unissued_principal),
		"prior_accrued_interest": str(prior_accrued_interest),
	}
	return hashlib.sha256(json.dumps(canonical, sort_keys=True).encode("utf-8")).hexdigest()[:32]


def _obligation_revision(selected, *, lock=False):
	"""Identify the economic state reviewed for each selected obligation and bill."""
	if not selected:
		return ""
	rows = frappe.db.sql(
		"""
		SELECT name, amount, outstanding_amount, paid_amount, advance_applied_amount,
		       adjustment_credit_amount, waived_amount, refinanced_amount, reference_doctype,
		       reference_name, entry_type, monthly_bill, is_independent_charge, due_date, docstatus
		FROM `tabDebt Ledger Entry` WHERE name IN %s ORDER BY name
		""" + (" FOR UPDATE" if lock else ""),
		(tuple(sorted(selected)),), as_dict=True,
	)
	bills = sorted({bill for row in rows if (bill := row.get("monthly_bill") or get_operative_monthly_bill(row))})
	related = []
	for bill in bills:
		fields = ("name", "amount", "outstanding_amount", "paid_amount",
			"advance_applied_amount", "adjustment_credit_amount", "waived_amount", "refinanced_amount", "due_date")
		related.extend(tuple(row.get(field) for field in fields)
		               for row in get_monthly_bill_obligations(bill, for_update=lock))
		related.extend(get_adjustment_fingerprint_rows(bill, for_update=lock))
	payload = json.dumps([rows, related], sort_keys=True, default=str)
	return hashlib.sha256(payload.encode()).hexdigest()


def _surcharge_sources_for_debts(debt_names, quantum):
	names = sorted({name for name in debt_names if name})
	if not names:
		return []
	entries = frappe.get_all(
		"Debt Ledger Entry", filters={"name": ["in", names]},
		fields=["name", "entry_type", "reference_doctype", "reference_name", "monthly_bill", "is_independent_charge"],
	)
	bills = sorted({
		bill for entry in entries if (bill := get_operative_monthly_bill(entry))
	})
	return sorted(get_monthly_fee_sources(bills).values())


def _reverse_captured_settlement(row, quantum):
	apply_dle_settlement(
		row.debt_ledger_entry, paid_delta=-to_decimal(row.down_payment_applied, quantum),
		refinanced_delta=-to_decimal(row.refinanced_portion, quantum),
		restricted_delta=-to_decimal(row.restricted_down_payment_applied, quantum),
	)


def _check_obligation_revision(doc):
	selected = [row.debt_ledger_entry for row in doc.settled_debts]
	if _obligation_revision(selected, lock=True) != (doc.obligation_revision or ""):
		frappe.throw(_("The selected obligations have changed. Review the refinancing proposal."),
		             exc=StaleRefinancingProposalError)


def _append_revision(
	doc: Document,
	*,
	revision_type: str,
	effective_date: date | str,
	previous_schedule_json: str,
	resulting_schedule_json: str,
	principal_settled_delta: Decimal = Decimal("0"),
	accrued_interest_delta: Decimal = Decimal("0"),
	future_interest_reduced: Decimal = Decimal("0"),
	trigger_payment_receipt: str | None = None,
	reason: str | None = None,
) -> None:
	next_rev = max((cint(r.revision_number) for r in (doc.revisions or [])), default=0) + 1
	doc.append(
		"revisions",
		{
			"revision_number": next_rev,
			"effective_date": getdate(effective_date),
			"revision_type": revision_type,
			"actor_user": frappe.session.user,
			"reason": reason or "",
			"trigger_payment_receipt": trigger_payment_receipt,
			"principal_settled_delta": float(principal_settled_delta),
			"accrued_interest_delta": float(accrued_interest_delta),
			"future_interest_reduced": float(future_interest_reduced),
			"previous_schedule_json": previous_schedule_json,
			"resulting_schedule_json": resulting_schedule_json,
		},
	)


def _split_dle_principal_interest(dle_row: dict, quantum: Decimal) -> tuple[Decimal, Decimal]:
	"""Decompose a pending DLE's outstanding balance into principal and interest components."""
	zero = Decimal("0").quantize(quantum)
	out = to_decimal(dle_row.get("outstanding_amount"), quantum)
	if dle_row.get("entry_type") != "Refinancing Installment":
		return out, zero
	orig_p = to_decimal(dle_row.get("principal_component"), quantum)
	orig_i = to_decimal(dle_row.get("interest_component"), quantum)
	orig_amt = to_decimal(dle_row.get("amount"), quantum)
	if orig_i <= zero or orig_amt <= zero:
		return out, zero
	# Payments settle interest first or proportionally; remaining principal/interest capped cleanly
	settled = max(zero, (orig_amt - out).quantize(quantum))
	int_paid = min(orig_i, settled).quantize(quantum)
	rem_i = max(zero, (orig_i - int_paid).quantize(quantum))
	rem_p = max(zero, (out - rem_i).quantize(quantum))
	return rem_p, rem_i


class DebtRefinancing(DocumentWithProtectedChildren):
	_execution_issuer = object()

	"""Contract-scoped Debt Refinancing supporting reservations, 3 interest modes, and restructuring."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF
		from qota.collections.doctype.amortization_schedule_item.amortization_schedule_item import (
			AmortizationScheduleItem,
		)
		from qota.collections.doctype.debt_refinancing_revision.debt_refinancing_revision import (
			DebtRefinancingRevision,
		)
		from qota.collections.doctype.refinancing_projected_surcharge.refinancing_projected_surcharge import (
			RefinancingProjectedSurcharge,
		)
		from qota.collections.doctype.refinancing_settled_debt.refinancing_settled_debt import (
			RefinancingSettledDebt,
		)

		amended_from: DF.Link | None
		amortization_schedule: DF.Table[AmortizationScheduleItem]
		anchor_day: DF.Int
		annual_interest_rate: DF.Percent
		capitalize_interest: DF.Check
		capture_fingerprint: DF.Data | None
		captured_at: DF.Datetime | None
		captured_by: DF.Link | None
		current_total_debt: DF.Currency
		down_payment: DF.Currency
		down_payment_expires_at: DF.Datetime | None
		down_payment_paid_amount: DF.Currency
		down_payment_receipt: DF.Link | None
		down_payment_validity_days_applied: DF.Int
		formalized_at: DF.Datetime | None
		include_late_payment_surcharges: DF.Check
		installment_due_days_applied: DF.Int
		installments: DF.Int
		interest_modality: DF.Literal["No Interest", "Flat Interest", "Reducing Balance"]
		is_restructuring: DF.Check
		issued_principal_pending: DF.Currency
		last_capital_change_date: DF.Date | None
		last_interest_accrual_date: DF.Date | None
		min_down_payment_pct_applied: DF.Percent
		minimum_down_payment_amount: DF.Currency
		monthly_installment_amount: DF.Currency
		new_financed_debt: DF.Currency
		non_capitalized_interest_total: DF.Currency
		posting_date: DF.Date
		premises: DF.Link | None
		previous_refinancing: DF.Link | None
		prior_accrued_interest: DF.Currency
		prior_unissued_principal: DF.Currency
		projected_surcharges: DF.Table[RefinancingProjectedSurcharge]
		projected_surcharges_total: DF.Currency
		reason: DF.SmallText | None
		require_down_payment_applied: DF.Check
		reserved_by_restructuring: DF.Link | None
		restructured_by_refinancing: DF.Link | None
		revisions: DF.Table[DebtRefinancingRevision]
		service_contract: DF.Link
		settled_debts: DF.Table[RefinancingSettledDebt]
		start_payment_date: DF.Date
		status: DF.Literal[
			"Draft",
			"Pending Down Payment",
			"Active",
			"Completed",
			"Restructured",
			"Expired",
			"Cancelled",
		]
		subscriber: DF.Data | None
		total_interest_paid: DF.Currency
		total_payable_amount: DF.Currency
		total_principal_paid: DF.Currency
		total_scheduled_interest: DF.Currency
		unissued_non_capitalized_interest: DF.Currency
		unissued_principal: DF.Currency
	# end: auto-generated types

	def load_from_db(self):
		if self.flags.for_update and self.name:
			sc = frappe.db.get_value(self.doctype, self.name, "service_contract")
			if sc:
				lock_contract_obligations_and_sources(sc)
		return super().load_from_db()

	def load_doc_before_save(self, *, raise_exception: bool = False):
		sc = self.service_contract or (
			frappe.db.get_value(self.doctype, self.name, "service_contract") if self.name else None
		)
		if sc:
			lock_contract_obligations_and_sources(sc)
		return super().load_doc_before_save(raise_exception=raise_exception)

	def validate(self) -> None:
		validate_child_row_provenance(self, 'settled_debts', 'Refinancing Settled Debt', frozen=self.docstatus in (1, 2))
		validate_child_row_provenance(self, 'projected_surcharges', 'Refinancing Projected Surcharge', frozen=self.docstatus in (1, 2))
		validate_child_row_provenance(self, 'amortization_schedule', 'Amortization Schedule Item', frozen=False)
		validate_child_row_provenance(self, 'revisions', 'Debt Refinancing Revision', frozen=False)
		if self.docstatus == 1 and self.flags.get("_internal_refinancing_update"):
			return
		self._validate_contract()
		if self.docstatus == 0:
			self.status = "Draft"
			expire_overdue_proposals(self.service_contract)
			self._capture_and_build_proposal()

	def _validate_contract(self) -> None:
		if not self.service_contract:
			frappe.throw(_("Service Contract is required."))
		sc = frappe.db.get_value(
			"Service Contract",
			self.service_contract,
			["docstatus", "status", "full_name", "premises"],
			as_dict=True,
		)
		if not sc or cint(sc.docstatus) != 1 or sc.status != "Active":
			frappe.throw(_("Service Contract {0} must be submitted and Active.").format(self.service_contract))
		self.subscriber = sc.full_name
		self.premises = sc.premises

	def _capture_and_build_proposal(self, evaluation_date: str | date | None = None) -> None:
		quantum, _prec = get_currency_quantum()
		zero = Decimal("0").quantize(quantum)
		cfg = get_collections_settings()
		eval_dt = getdate(evaluation_date or self.posting_date or local_today())

		# Validate restructuring source if applicable
		prev_doc = None
		prior_unissued_p = zero
		prior_accrued_int = zero
		if cint(self.is_restructuring):
			if not self.previous_refinancing:
				frappe.throw(_("Previous Refinancing is required for a restructuring agreement."))
			prev_doc = frappe.get_doc("Debt Refinancing", self.previous_refinancing)
			if prev_doc.service_contract != self.service_contract:
				frappe.throw(_("Previous Refinancing must belong to the same Service Contract."))
			if cint(prev_doc.docstatus) != 1 or prev_doc.status != "Active":
				frappe.throw(_("Previous Refinancing {0} must be submitted and Active.").format(prev_doc.name))
			if prev_doc.reserved_by_restructuring and prev_doc.reserved_by_restructuring != self.name:
				frappe.throw(
					_("Previous Refinancing {0} is already reserved by proposal {1}.").format(
						prev_doc.name, prev_doc.reserved_by_restructuring
					)
				)
			prior_unissued_p = to_decimal(prev_doc.unissued_principal, quantum)
			prior_unissued_nc = to_decimal(prev_doc.unissued_non_capitalized_interest, quantum)
			prop_int = compute_proportional_accrued_interest(prev_doc, eval_dt, quantum)
			prior_accrued_int = (prop_int + prior_unissued_nc).quantize(quantum)

			# Auto-include any pending emitted installments of previous_refinancing
			existing_selected = {r.debt_ledger_entry for r in (self.settled_debts or []) if r.debt_ledger_entry}
			prev_pending_dles = frappe.get_all(
				"Debt Ledger Entry",
				filters={
					"service_contract": self.service_contract,
					"reference_doctype": "Debt Refinancing",
					"reference_name": prev_doc.name,
					"outstanding_amount": [">", 0],
					"docstatus": ["!=", 2],
				},
				pluck="name",
				order_by="due_date asc, name asc",
			)
			for dle_name in prev_pending_dles:
				if dle_name not in existing_selected:
					self.append("settled_debts", {"debt_ledger_entry": dle_name})
					existing_selected.add(dle_name)
		else:
			self.previous_refinancing = None
			self.capitalize_interest = 0
			existing_active = frappe.db.get_value(
				"Debt Refinancing",
				{
					"service_contract": self.service_contract,
					"docstatus": 1,
					"status": "Active",
					"name": ["!=", self.name or ""],
				},
				"name",
			)
			if existing_active:
				frappe.throw(
					_(
						"Service Contract {0} already has an Active Debt Refinancing ({1}). "
						"Use restructuring to replace an active agreement."
					).format(self.service_contract, existing_active)
				)

		if not self.settled_debts and prior_unissued_p < quantum:
			frappe.throw(_("Select at least one eligible pending obligation to refinance."))

		# Validate selected obligations explicitly
		seen_dles: set[str] = set()
		selected_principal_total = zero
		emitted_interest_total = zero
		fingerprint_dles: list[tuple[str, Decimal]] = []

		for row in self.settled_debts or []:
			dle_name = row.debt_ledger_entry
			if not dle_name:
				frappe.throw(_("Every row in Selected Obligations must reference a Debt Ledger Entry."))
			if dle_name in seen_dles:
				frappe.throw(_("Duplicate obligation {0} in Selected Obligations.").format(dle_name))
			seen_dles.add(dle_name)

			dle = get_obligation_for_refinancing(dle_name, self.service_contract, self.name, quantum)
			if dle.entry_type == "Reconnection Fee":
				frappe.throw(_("Reconnection Fee obligations ({0}) cannot be refinanced.").format(dle_name))
			out_dec = to_decimal(dle.outstanding_amount, quantum)
			p_part, i_part = _split_dle_principal_interest(dle, quantum)
			row.entry_type = dle.entry_type
			row.billing_period = dle.billing_period
			row.due_date = dle.due_date
			row.original_amount = float(to_decimal(dle.amount, quantum))
			row.captured_outstanding_amount = float(out_dec)
			row.settled_amount = float(out_dec)
			row.principal_portion = float(p_part)
			row.interest_portion = float(i_part)
			row.reference_doctype = dle.reference_doctype
			row.reference_name = dle.reference_name
			if dle.reference_doctype == "Debt Refinancing":
				row.source_refinancing = dle.reference_name

			selected_principal_total = (selected_principal_total + p_part).quantize(quantum)
			emitted_interest_total = (emitted_interest_total + i_part).quantize(quantum)
			fingerprint_dles.append((dle.name, out_dec))

		# Project automatic late payment surcharges on selected Monthly Fee DLEs
		self.projected_surcharges = []
		surcharges_total = zero
		if cint(self.include_late_payment_surcharges):
			sources = _surcharge_sources_for_debts(
				(row.debt_ledger_entry for row in self.settled_debts or []), quantum
			)
			quotes = project_monthly_bill_late_surcharges_batch(sources, eval_dt)
			for source in sources:
				projs = quotes.get(source, [])
				for proj in projs:
					proj_amt = to_decimal(proj["amount"], quantum)
					if proj_amt < quantum:
						continue
					self.append(
						"projected_surcharges",
						{
							"service_charge_type": proj["charge_type"],
							"contract_service": proj["contract_service"],
							"source_monthly_bill": proj["source_monthly_bill"],
							"source_dle": proj["source_dle"],
							"surcharge_days": proj["surcharge_days"],
							"projected_amount": float(proj_amt),
						},
					)
					surcharges_total = (surcharges_total + proj_amt).quantize(quantum)

		total_accrued_interest = (prior_accrued_int + emitted_interest_total).quantize(quantum)
		self.prior_unissued_principal = float(prior_unissued_p)
		self.prior_accrued_interest = float(total_accrued_interest)
		self.projected_surcharges_total = float(surcharges_total)

		# Interest capitalization rules (Req 15.2 - 15.3)
		if cint(self.capitalize_interest) and total_accrued_interest > zero:
			if not (
				cint(cfg.allow_interest_refinancing)
				and cint(cfg.allow_interest_capitalization_on_restructuring)
			):
				frappe.throw(
					_("Interest capitalization on restructuring is disabled in Collections Settings.")
				)
			capitalized_int = total_accrued_interest
			non_cap_int = zero
		else:
			self.capitalize_interest = 0
			capitalized_int = zero
			non_cap_int = total_accrued_interest

		self.non_capitalized_interest_total = float(non_cap_int)

		gross_capital = (
			selected_principal_total + prior_unissued_p + surcharges_total + capitalized_int
		).quantize(quantum)
		if gross_capital < quantum:
			frappe.throw(_("Total capital to refinance must be greater than zero."))
		self.current_total_debt = float(gross_capital)

		# Capture Collections Settings policy snapshot
		self.installment_due_days_applied = (
			cint(cfg.installment_due_days) if cfg.installment_due_days is not None else 15
		)
		self.require_down_payment_applied = cint(cfg.require_down_payment)
		self.min_down_payment_pct_applied = flt(cfg.minimum_down_payment_percentage)
		self.down_payment_validity_days_applied = cint(cfg.down_payment_validity_days or 0)
		self.captured_at = local_now()
		self.captured_by = frappe.session.user
		self.obligation_revision = _obligation_revision(seen_dles)
		self.capture_fingerprint = _compute_capture_fingerprint(
			fingerprint_dles, surcharges_total, prior_unissued_p, total_accrued_interest
		)

		# Validate down payment using ROUND_CEILING for minimum threshold (Req 9.1)
		if cint(cfg.require_down_payment):
			min_pct = Decimal(str(cfg.minimum_down_payment_percentage or 0))
			if min_pct > Decimal("0"):
				min_dp = (gross_capital * min_pct / Decimal("100")).quantize(quantum, rounding=ROUND_CEILING)
			else:
				min_dp = quantum
		else:
			min_dp = zero
		self.minimum_down_payment_amount = float(min_dp)

		dp_dec = to_decimal(self.down_payment or 0, quantum)
		if dp_dec < zero:
			frappe.throw(_("Down payment cannot be negative."))
		if dp_dec < min_dp:
			frappe.throw(
				_("Down payment ({0}) cannot be lower than the required minimum ({1}).").format(dp_dec, min_dp)
			)
		if dp_dec >= gross_capital:
			frappe.throw(
				_("Down payment ({0}) covers the entire selected capital ({1}). Use Payment Receipt instead.").format(
					dp_dec, gross_capital
				)
			)
		self.down_payment = float(dp_dec)

		financed = (gross_capital - dp_dec).quantize(quantum)
		self.new_financed_debt = float(financed)

		# Validate interest modality against Collections Settings
		modality = self.interest_modality or "No Interest"
		self.interest_modality = modality
		if modality not in INTEREST_MODALITIES:
			frappe.throw(_("Invalid Interest Modality '{0}'.").format(modality))
		if modality == "No Interest":
			self.annual_interest_rate = 0.0
		elif modality == "Flat Interest":
			if not (cint(cfg.allow_interest_refinancing) and cint(cfg.allow_flat_interest)):
				frappe.throw(_("Flat Interest refinancing is disabled in Collections Settings."))
			if flt(self.annual_interest_rate) < 0:
				frappe.throw(_("Annual Interest Rate cannot be negative."))
		elif modality == "Reducing Balance":
			if not (cint(cfg.allow_interest_refinancing) and cint(cfg.allow_reducing_balance_interest)):
				frappe.throw(_("Reducing Balance refinancing is disabled in Collections Settings."))
			if flt(self.annual_interest_rate) < 0:
				frappe.throw(_("Annual Interest Rate cannot be negative."))

		if cint(self.installments) < 1:
			frappe.throw(_("Number of Installments must be at least 1."))

		start_dt = getdate(self.start_payment_date or eval_dt)
		self.start_payment_date = start_dt
		self.anchor_day = start_dt.day

		schedule = compute_amortization_schedule(
			principal=financed,
			installments=cint(self.installments),
			modality=modality,
			annual_rate=self.annual_interest_rate,
			start_date=start_dt,
			installment_due_days=self.installment_due_days_applied,
			non_capitalized_interest=non_cap_int,
			anchor_day=self.anchor_day,
			period_start_anchor=eval_dt,
			quantum=quantum,
		)

		self.amortization_schedule = []
		total_int = zero
		total_pay = zero
		for row in schedule:
			self.append(
				"amortization_schedule",
				{
					"installment_number": row["installment_number"],
					"period_start_date": row["period_start_date"],
					"scheduled_generation_date": row["scheduled_generation_date"],
					"due_date": row["due_date"],
					"opening_principal": float(row["opening_principal"]),
					"principal_amount": float(row["principal_amount"]),
					"interest_amount": float(row["interest_amount"]),
					"non_capitalized_interest_amount": float(row["non_capitalized_interest_amount"]),
					"installment_amount": float(row["installment_amount"]),
					"amount": float(row["installment_amount"]),
					"closing_principal": float(row["closing_principal"]),
					"is_early_generated": 0,
					"status": "Pending Generation",
				},
			)
			total_int = (total_int + row["interest_amount"]).quantize(quantum)
			total_pay = (total_pay + row["installment_amount"]).quantize(quantum)

		self.monthly_installment_amount = float(schedule[0]["installment_amount"]) if schedule else 0.0
		self.total_scheduled_interest = float(total_int)
		self.total_payable_amount = float(total_pay)

	def on_submit(self) -> None:
		quantum, _prec = get_currency_quantum()
		# Canonical lock order: Service Contract -> Debt Refinancing -> Debt Ledger Entry
		contract_status = frappe.db.get_value("Service Contract", self.service_contract, "status", for_update=True)
		if contract_status in ("Closed", "Cancelled"):
			frappe.throw(_("Service Contract {0} must be open to submit a refinancing.").format(self.service_contract))
		expire_overdue_proposals(self.service_contract)
		_check_obligation_revision(self)

		# Enforce uniqueness: max 1 Active (except previous_refinancing if restructuring) & max 1 Pending Down Payment
		other_pending = frappe.db.sql(
			"""
			SELECT name FROM `tabDebt Refinancing`
			WHERE service_contract = %s
			  AND docstatus = 1
			  AND status = 'Pending Down Payment'
			  AND name != %s
			LIMIT 1
			FOR UPDATE
			""",
			(self.service_contract, self.name),
		)
		if other_pending:
			frappe.throw(
				_("Contract {0} already has a Pending Down Payment refinancing proposal ({1}).").format(
					self.service_contract, other_pending[0][0]
				)
			)

		active_refs = frappe.db.sql(
			"""
			SELECT name FROM `tabDebt Refinancing`
			WHERE service_contract = %s
			  AND docstatus = 1
			  AND status = 'Active'
			  AND name != %s
			ORDER BY name ASC
			FOR UPDATE
			""",
			(self.service_contract, self.name),
			as_dict=True,
		)
		if cint(self.is_restructuring):
			if not any(r.name == self.previous_refinancing for r in active_refs):
				frappe.throw(
					_("Previous Refinancing {0} is no longer Active.").format(self.previous_refinancing)
				)
			if len(active_refs) > 1:
				frappe.throw(_("Contract {0} has multiple active refinancing agreements.").format(self.service_contract))
		elif active_refs:
			frappe.throw(
				_("Contract {0} already has an Active Debt Refinancing ({1}). Use restructuring instead.").format(
					self.service_contract, active_refs[0].name
				)
			)

		dp_dec = to_decimal(self.down_payment or 0, quantum)
		if dp_dec >= quantum:
			expires_at = compute_down_payment_expiration(local_now(), self.down_payment_validity_days_applied)
			dle_names = [row.debt_ledger_entry for row in (self.settled_debts or []) if row.debt_ledger_entry]
			reserve_dles_for_refinancing(dle_names, self.name, expires_at)

			if cint(self.is_restructuring) and self.previous_refinancing:
				frappe.db.set_value(
					"Debt Refinancing",
					self.previous_refinancing,
					"reserved_by_restructuring",
					self.name,
					update_modified=False,
				)

			self.db_set("status", "Pending Down Payment")
			self.db_set("down_payment_expires_at", expires_at)

			queue_domain_event(
				"reservation_created",
				{
					"service_contract": self.service_contract,
					"debt_refinancing": self.name,
					"down_payment": float(dp_dec),
					"expires_at": str(expires_at),
					"reserved_dles": dle_names,
				},
				source_doctype="Debt Refinancing",
				source_name=self.name,
				verify_state={"docstatus": 1, "status": "Pending Down Payment"},
			)
		else:
			_formalize_refinancing_internal(
				self,
				payment_receipt_name=None,
				cash_amount=Decimal("0").quantize(quantum),
				payment_date=self.posting_date or local_today(),
			)

	def before_cancel(self) -> None:
		if self.status in ("Restructured", "Completed"):
			frappe.throw(
				_("Debt Refinancing {0} in status '{1}' cannot be cancelled.").format(self.name, _(self.status))
			)
		if self.status == "Active":
			has_emitted = frappe.db.exists(
				"Debt Ledger Entry",
				{
					"reference_doctype": "Debt Refinancing",
					"reference_name": self.name,
					"docstatus": ["!=", 2],
				},
			)
			if has_emitted or self.down_payment_receipt:
				frappe.throw(
					_(
						"Cannot cancel Active Debt Refinancing {0} because it has a formalization receipt or emitted obligations."
					).format(self.name)
				)
			if self.reserved_by_restructuring:
				frappe.throw(
					_("Cannot cancel Debt Refinancing {0} while restructuring proposal {1} references it.").format(
						self.name, self.reserved_by_restructuring
					)
				)

	def on_cancel(self) -> None:
		frappe.db.sql(
			"SELECT name FROM `tabService Contract` WHERE name = %s FOR UPDATE",
			(self.service_contract,),
		)
		released = release_dles_reservation(self.name)
		if cint(self.is_restructuring) and self.previous_refinancing:
			prev_res = frappe.db.get_value(
				"Debt Refinancing", self.previous_refinancing, "reserved_by_restructuring"
			)
			if prev_res == self.name:
				frappe.db.set_value(
					"Debt Refinancing",
					self.previous_refinancing,
					"reserved_by_restructuring",
					None,
					update_modified=False,
				)
		if self.status == "Active":
			# Reverse refinanced_amount on settled debts when cancelling a zero-down-payment agreement with zero emitted DLEs
			quantum, _prec = get_currency_quantum()
			for row in self.settled_debts or []:
				ref_part = to_decimal(row.refinanced_portion, quantum)
				if row.debt_ledger_entry and ref_part >= quantum:
					_reverse_captured_settlement(row, quantum)
			reverse_triggered_late_surcharges("Debt Refinancing", self.name)

		self.db_set("status", "Cancelled")
		if released:
			queue_domain_event(
				"reservation_released",
				{
					"service_contract": self.service_contract,
					"debt_refinancing": self.name,
					"reason": "Cancelled",
					"released_dles": released,
				},
				source_doctype="Debt Refinancing",
				source_name=self.name,
				verify_state={"docstatus": 2, "status": "Cancelled"},
			)

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def on_trash(self):
		block_finalized_document_trash(self)

	def before_update_after_submit(self):
		formalizing = is_refinancing_formalizing(self)
		validate_child_row_provenance(
			self, "settled_debts", "Refinancing Settled Debt", frozen=self.docstatus in (1, 2) and not formalizing
		)
		validate_child_row_provenance(
			self,
			"projected_surcharges",
			"Refinancing Projected Surcharge",
			frozen=self.docstatus in (1, 2) and not formalizing,
		)
		validate_child_row_provenance(self, "amortization_schedule", "Amortization Schedule Item", frozen=False)
		validate_child_row_provenance(self, "revisions", "Debt Refinancing Revision", frozen=False)


def _formalize_refinancing_internal(
	ref_doc: DebtRefinancing,
	*,
	payment_receipt_name: str | None,
	cash_amount: Decimal,
	payment_date: date | str,
	restricted_amount: Decimal = Decimal(0),
) -> dict:
	"""Atomically formalize a Draft/Pending Down Payment Debt Refinancing under locks."""
	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)
	pay_dt = getdate(payment_date or local_today())
	_check_obligation_revision(ref_doc)
	expected_dp = to_decimal(ref_doc.down_payment or 0, quantum)

	if not zero <= restricted_amount <= cash_amount or cash_amount != expected_dp:
		frappe.throw(
			_("Down payment settlement ({0}) must match the agreed down payment ({1}) exactly.").format(
				cash_amount, expected_dp
			)
		)

	prev_doc = None
	if cint(ref_doc.is_restructuring) and ref_doc.previous_refinancing:
		frappe.db.sql(
			"SELECT name FROM `tabDebt Refinancing` WHERE name = %s FOR UPDATE",
			(ref_doc.previous_refinancing,),
		)
		prev_doc = frappe.get_doc("Debt Refinancing", ref_doc.previous_refinancing, for_update=True)
		if cint(prev_doc.docstatus) != 1 or prev_doc.status != "Active":
			frappe.throw(_("Previous Refinancing {0} is no longer Active.").format(prev_doc.name))

		# Reconcile live state vs captured proposal (Req 15.5)
		live_prev_dles = frappe.db.sql(
			"""
			SELECT name, entry_type, billing_period, due_date, amount, outstanding_amount,
			       principal_component, interest_component, reference_doctype, reference_name
			FROM `tabDebt Ledger Entry`
			WHERE service_contract = %s
			  AND reference_doctype = 'Debt Refinancing'
			  AND reference_name = %s
			  AND outstanding_amount > 0
			  AND docstatus != 2
			ORDER BY due_date ASC, creation ASC, name ASC
			FOR UPDATE
			""",
			(ref_doc.service_contract, prev_doc.name),
			as_dict=True,
		)
		captured_set = {r.debt_ledger_entry for r in (ref_doc.settled_debts or []) if r.debt_ledger_entry}
		live_emitted_p = zero
		live_emitted_i = zero
		newly_emitted_rows = []
		for d in live_prev_dles:
			p_part, i_part = _split_dle_principal_interest(d, quantum)
			live_emitted_p = (live_emitted_p + p_part).quantize(quantum)
			live_emitted_i = (live_emitted_i + i_part).quantize(quantum)
			if d.name not in captured_set:
				newly_emitted_rows.append((d, p_part, i_part))

		live_unissued_p = to_decimal(prev_doc.unissued_principal, quantum)
		live_unissued_nc = to_decimal(prev_doc.unissued_non_capitalized_interest, quantum)
		live_prop_int = compute_proportional_accrued_interest(prev_doc, pay_dt, quantum)
		live_total_prev_principal = (live_emitted_p + live_unissued_p).quantize(quantum)
		live_total_prev_interest = (live_emitted_i + live_prop_int + live_unissued_nc).quantize(quantum)

		cap_prev_emitted_p = sum(
			(
				to_decimal(r.principal_portion, quantum)
				for r in (ref_doc.settled_debts or [])
				if r.source_refinancing == prev_doc.name
			),
			zero,
		).quantize(quantum)
		cap_total_prev_principal = (
			cap_prev_emitted_p + to_decimal(ref_doc.prior_unissued_principal, quantum)
		).quantize(quantum)
		cap_total_prev_interest = to_decimal(ref_doc.prior_accrued_interest, quantum)

		if (
			abs(live_total_prev_principal - cap_total_prev_principal) >= quantum
			or abs(live_total_prev_interest - cap_total_prev_interest) >= quantum
		):
			frappe.throw(
				_(
					"Restructuring proposal {0} is stale because principal or accrued interest changed since capture "
					"(captured principal {1} / interest {2}, live principal {3} / interest {4}). "
					"Please revalidate the proposal before formalizing."
				).format(
					ref_doc.name,
					cap_total_prev_principal,
					cap_total_prev_interest,
					live_total_prev_principal,
					live_total_prev_interest,
				),
				exc=StaleRefinancingProposalError,
			)

		# Absorb any newly emitted ordinary installment that preserves exact total principal & interest
		for d, p_part, i_part in newly_emitted_rows:
			ref_doc.append(
				"settled_debts",
				{
					"debt_ledger_entry": d.name,
					"entry_type": d.entry_type,
					"billing_period": d.billing_period,
					"due_date": d.due_date,
					"original_amount": float(to_decimal(d.amount, quantum)),
					"captured_outstanding_amount": float(to_decimal(d.outstanding_amount, quantum)),
					"settled_amount": float(to_decimal(d.outstanding_amount, quantum)),
					"principal_portion": float(p_part),
					"interest_portion": float(i_part),
					"reference_doctype": d.reference_doctype,
					"reference_name": d.reference_name,
					"source_refinancing": prev_doc.name,
				},
			)
		ref_doc.prior_unissued_principal = float(live_unissued_p)

	# Verify non-restructuring selected DLEs did not drift materially
	dle_names = sorted({r.debt_ledger_entry for r in (ref_doc.settled_debts or []) if r.debt_ledger_entry})
	if dle_names:
		live_dles = frappe.db.sql(
			"""
			SELECT name, outstanding_amount, due_date, creation, entry_type, billing_period,
			       reference_doctype, reference_name
			FROM `tabDebt Ledger Entry`
			WHERE name IN %s
			ORDER BY due_date ASC, creation ASC, name ASC
			FOR UPDATE
			""",
			(tuple(dle_names),),
			as_dict=True,
		)
		live_by_name = {d.name: d for d in live_dles}
		for row in ref_doc.settled_debts or []:
			live = live_by_name.get(row.debt_ledger_entry)
			if not live:
				frappe.throw(
					_("Captured obligation {0} no longer exists.").format(row.debt_ledger_entry),
					exc=StaleRefinancingProposalError,
				)
			if abs(to_decimal(live.outstanding_amount, quantum) - to_decimal(row.captured_outstanding_amount, quantum)) >= quantum:
				frappe.throw(
					_(
						"Obligation {0} balance changed since proposal capture ({1} -> {2}). Please revalidate the proposal."
					).format(row.debt_ledger_entry, row.captured_outstanding_amount, live.outstanding_amount),
					exc=StaleRefinancingProposalError,
				)

	# Re-verify projected late surcharges did not drift materially, then materialize atomically
	materialized_surcharge_dles: list[dict] = []
	if cint(ref_doc.include_late_payment_surcharges):
		live_proj_total = zero
		surcharge_sources = _surcharge_sources_for_debts(
			(row.debt_ledger_entry for row in ref_doc.settled_debts or []), quantum
		)
		quotes = project_monthly_bill_late_surcharges_batch(surcharge_sources, pay_dt)
		for source in surcharge_sources:
			for proj in quotes.get(source, []):
				live_proj_total = (live_proj_total + to_decimal(proj["amount"], quantum)).quantize(quantum)

		if abs(live_proj_total - to_decimal(ref_doc.projected_surcharges_total, quantum)) >= quantum:
			frappe.throw(
				_(
					"Projected late payment surcharges changed since proposal capture ({0} -> {1}). Please revalidate."
				).format(ref_doc.projected_surcharges_total, live_proj_total),
				exc=StaleRefinancingProposalError,
			)

		proj_map = {
			(p.source_dle, p.contract_service): p for p in (ref_doc.projected_surcharges or [])
		}
		for source in surcharge_sources:
			created_list = materialize_monthly_bill_late_surcharges(
				source, pay_dt, "Debt Refinancing", ref_doc.name
			)
			for item in created_list:
				p_row = proj_map.get((item["source_dle"], item["contract_service"]))
				if p_row:
					p_row.materialized_service_charge = item["service_charge"]
					p_row.materialized_dle = item["debt_ledger_entry"]
				if item.get("debt_ledger_entry"):
					materialized_surcharge_dles.append(item)

	# Release reservations BEFORE settling obligations
	release_dles_reservation(ref_doc.name)

	# Deterministically allocate down_payment (paid_amount) then settle remainder via refinanced_amount
	ordered_settlement_targets = []
	targets = [(row.debt_ledger_entry, row) for row in ref_doc.settled_debts or []]
	targets.extend((item["debt_ledger_entry"], None) for item in materialized_surcharge_dles)
	for debt_name, settled_row in targets:
		live_row = frappe.db.get_value(
			"Debt Ledger Entry", debt_name,
			["name", "entry_type", "due_date", "creation", "outstanding_amount"], as_dict=True,
			for_update=True,
		)
		if live_row:
			ordered_settlement_targets.append((
				getdate(live_row.due_date or pay_dt), str(live_row.creation), debt_name,
				to_decimal(live_row.outstanding_amount, quantum), settled_row,
			))

	ordered_settlement_targets.sort(key=lambda target: target[:3])
	for row in ref_doc.settled_debts or []:
		row.down_payment_applied = 0
		row.restricted_down_payment_applied = 0
		row.refinanced_portion = 0

	dp_remaining = cash_amount
	trigger = (
		{"doctype": "Payment Receipt", "name": payment_receipt_name}
		if payment_receipt_name
		else {"doctype": "Debt Refinancing", "name": ref_doc.name}
	)

	sync_guard = _suppress_refinancing_sync(prev_doc.name) if prev_doc is not None else nullcontext()
	with sync_guard:
		for _due, _cr, dle_name, out_dec, settled_row in ordered_settlement_targets:
			if out_dec < quantum:
				continue
			paid_part = min(dp_remaining, out_dec).quantize(quantum)
			ref_part = (out_dec - paid_part).quantize(quantum)
			restricted_part = min(paid_part, restricted_amount)
			restricted_amount -= restricted_part
			dp_remaining = (dp_remaining - paid_part).quantize(quantum)

			apply_dle_settlement(
				dle_name,
				paid_delta=paid_part,
				restricted_delta=restricted_part,
				refinanced_delta=ref_part,
				trigger=trigger,
			)
			if settled_row is not None:
				settled_row.down_payment_applied = float(to_decimal(settled_row.down_payment_applied, quantum) + paid_part)
				settled_row.restricted_down_payment_applied = float(
					to_decimal(settled_row.restricted_down_payment_applied, quantum) + restricted_part
				)
				settled_row.refinanced_portion = float(to_decimal(settled_row.refinanced_portion, quantum) + ref_part)

	# Transition previous_refinancing to Restructured atomically (docstatus stays 1)
	if prev_doc is not None:
		prev_doc.reload()
		for srow in prev_doc.amortization_schedule or []:
			if srow.status == "Pending Generation":
				srow.status = "Refinanced"
			elif srow.status in ("Pending Payment", "Partially Paid"):
				srow.status = "Refinanced"
		prev_doc.status = "Restructured"
		prev_doc.restructured_by_refinancing = ref_doc.name
		prev_doc.reserved_by_restructuring = None
		prev_doc.unissued_principal = 0.0
		prev_doc.issued_principal_pending = 0.0
		prev_doc.unissued_non_capitalized_interest = 0.0
		prev_doc.flags._internal_refinancing_update = True
		prev_doc.flags.ignore_validate_update_after_submit = True
		prev_doc.save(ignore_permissions=True)

	# Initialize pool on ref_doc
	ref_doc.status = "Active"
	ref_doc.formalized_at = local_now()
	ref_doc.down_payment_paid_amount = float(cash_amount)
	ref_doc.down_payment_receipt = payment_receipt_name
	ref_doc.unissued_principal = float(to_decimal(ref_doc.new_financed_debt, quantum))
	ref_doc.issued_principal_pending = 0.0
	ref_doc.unissued_non_capitalized_interest = float(to_decimal(ref_doc.non_capitalized_interest_total, quantum))
	ref_doc.total_principal_paid = 0.0
	ref_doc.total_interest_paid = 0.0
	ref_doc.last_interest_accrual_date = pay_dt
	ref_doc.last_capital_change_date = pay_dt

	_append_revision(
		ref_doc,
		revision_type="Restructuring" if prev_doc else "Initial",
		effective_date=pay_dt,
		previous_schedule_json="[]",
		resulting_schedule_json=_serialize_schedule(ref_doc.amortization_schedule),
		principal_settled_delta=cash_amount,
		trigger_payment_receipt=payment_receipt_name,
		reason=ref_doc.reason or _("Agreement formalized"),
	)

	ref_doc.flags._internal_refinancing_update = True
	ref_doc.flags.ignore_validate_update_after_submit = True
	with authorize_refinancing_formalization(ref_doc):
		ref_doc.save(ignore_permissions=True)

	queue_domain_event(
		"refinancing_formalized",
		{
			"service_contract": ref_doc.service_contract,
			"debt_refinancing": ref_doc.name,
			"down_payment_paid": float(cash_amount),
			"unissued_principal": float(ref_doc.unissued_principal),
			"payment_receipt": payment_receipt_name,
		},
		source_doctype="Debt Refinancing",
		source_name=ref_doc.name,
		verify_state={"docstatus": 1, "status": "Active"},
	)

	if prev_doc:
		queue_domain_event(
			"refinancing_restructured",
			{
				"service_contract": ref_doc.service_contract,
				"previous_refinancing": prev_doc.name,
				"new_refinancing": ref_doc.name,
				"payment_receipt": payment_receipt_name,
			},
			source_doctype="Debt Refinancing",
			source_name=ref_doc.name,
			verify_state={"docstatus": 1, "status": "Active"},
		)

	return {
		"debt_refinancing": ref_doc.name,
		"status": ref_doc.status,
		"down_payment_paid": float(cash_amount),
		"unissued_principal": float(ref_doc.unissued_principal),
	}


def expire_overdue_proposals(service_contract: str | None = None) -> list[str]:
	"""Synchronously (and via scheduler) expire Pending Down Payment proposals past down_payment_expires_at."""
	if not frappe.db.exists("DocType", "Debt Refinancing"):
		return []

	now_ts = local_now()
	params = [now_ts]
	contract_filter = ""
	if service_contract:
		contract_filter = " AND service_contract = %s"
		params.append(service_contract)

	candidates = frappe.db.sql(
		f"""
		SELECT name, service_contract, is_restructuring, previous_refinancing
		FROM `tabDebt Refinancing`
		WHERE docstatus = 1
		  AND status = 'Pending Down Payment'
		  AND down_payment_expires_at IS NOT NULL
		  AND down_payment_expires_at < %s
		  {contract_filter}
		ORDER BY name ASC
		""",
		tuple(params),
		as_dict=True,
	)
	if not candidates:
		return []

	expired_names: list[str] = []
	for cand in sorted(candidates, key=lambda row: (row.service_contract, row.name)):
		lock_contract_obligations_and_sources(cand.service_contract)
		frappe.db.sql(
			"SELECT name FROM `tabService Contract` WHERE name = %s FOR UPDATE",
			(cand.service_contract,),
		)
		locked = frappe.db.sql(
			"""
			SELECT name, status, down_payment_expires_at
			FROM `tabDebt Refinancing`
			WHERE name = %s
			FOR UPDATE
			""",
			(cand.name,),
			as_dict=True,
		)
		if not locked or locked[0].status != "Pending Down Payment":
			continue
		if get_datetime(locked[0].down_payment_expires_at) >= now_ts:
			continue
		released = release_dles_reservation(cand.name)
		if cint(cand.is_restructuring) and cand.previous_refinancing:
			prev_res = frappe.db.get_value(
				"Debt Refinancing", cand.previous_refinancing, "reserved_by_restructuring"
			)
			if prev_res == cand.name:
				frappe.db.set_value(
					"Debt Refinancing",
					cand.previous_refinancing,
					"reserved_by_restructuring",
					None,
					update_modified=False,
				)

		frappe.db.set_value("Debt Refinancing", cand.name, "status", "Expired", update_modified=False)
		expired_names.append(cand.name)

		queue_domain_event(
			"reservation_released",
			{
				"service_contract": cand.service_contract,
				"debt_refinancing": cand.name,
				"reason": "Expired",
				"released_dles": released,
			},
			source_doctype="Debt Refinancing",
			source_name=cand.name,
			verify_state={"docstatus": 1, "status": "Expired"},
		)

	return expired_names


def formalize_refinancing_from_receipt(
	refinancing_name: str,
	payment_receipt_name: str,
	cash_amount: Decimal | float | int | str,
	payment_date: date | str,
	*,
	restricted_amount: Decimal = Decimal(0),
) -> dict:
	"""Formalize a Pending Down Payment Debt Refinancing upon full settlement of its down payment in Payment Receipt."""
	quantum, _prec = get_currency_quantum()
	sc = frappe.db.get_value("Debt Refinancing", refinancing_name, "service_contract")
	if not sc:
		frappe.throw(_("Debt Refinancing {0} does not exist.").format(refinancing_name))

	lock_contract_obligations_and_sources(sc)
	expire_overdue_proposals(sc)

	frappe.db.sql("SELECT name FROM `tabDebt Refinancing` WHERE name = %s FOR UPDATE", (refinancing_name,))
	ref_doc = frappe.get_doc("Debt Refinancing", refinancing_name, for_update=True)
	if cint(ref_doc.docstatus) != 1 or ref_doc.status != "Pending Down Payment":
		frappe.throw(
			_("Debt Refinancing {0} is in status '{1}' and cannot be formalized.").format(
				ref_doc.name, _(ref_doc.status)
			)
		)

	return _formalize_refinancing_internal(
		ref_doc,
		payment_receipt_name=payment_receipt_name,
		cash_amount=to_decimal(cash_amount, quantum),
		payment_date=payment_date,
		restricted_amount=to_decimal(restricted_amount, quantum),
	)


def reverse_refinancing_formalization(
	refinancing_name: str,
	payment_receipt_name: str,
	reason: str | None = None,
) -> None:
	"""Reverse down payment formalization when the formalizing Payment Receipt is cancelled."""
	quantum, _prec = get_currency_quantum()
	sc = frappe.db.get_value("Debt Refinancing", refinancing_name, "service_contract")
	if not sc:
		return

	lock_contract_obligations_and_sources(sc)
	frappe.db.sql("SELECT name FROM `tabDebt Refinancing` WHERE name = %s FOR UPDATE", (refinancing_name,))
	ref_doc = frappe.get_doc("Debt Refinancing", refinancing_name, for_update=True)

	if ref_doc.down_payment_receipt != payment_receipt_name:
		frappe.throw(
			_("Payment Receipt {0} is not the formalization receipt for Debt Refinancing {1}.").format(
				payment_receipt_name, refinancing_name
			)
		)
	if ref_doc.status != "Active":
		frappe.throw(
			_("Cannot reverse formalization of Debt Refinancing {0} in status '{1}'.").format(
				refinancing_name, _(ref_doc.status)
			)
		)

	emitted_dles = frappe.db.exists(
		"Debt Ledger Entry",
		{"reference_doctype": "Debt Refinancing", "reference_name": refinancing_name, "docstatus": ["!=", 2]},
	)
	if emitted_dles or len(ref_doc.revisions or []) > 1:
		frappe.throw(
			_(
				"Cannot reverse Payment Receipt {0} because Debt Refinancing {1} already has emitted installments or later operations."
			).format(payment_receipt_name, refinancing_name)
		)

	# Reverse settlements on captured debts
	rev_guard = (
		_suppress_refinancing_sync(ref_doc.previous_refinancing)
		if cint(ref_doc.is_restructuring) and ref_doc.previous_refinancing
		else nullcontext()
	)
	with rev_guard:
		for row in ref_doc.settled_debts or []:
			paid_part = to_decimal(row.down_payment_applied, quantum)
			ref_part = to_decimal(row.refinanced_portion, quantum)
			if row.debt_ledger_entry and (paid_part > 0 or ref_part > 0):
				_reverse_captured_settlement(row, quantum)
				row.down_payment_applied = 0.0
				row.restricted_down_payment_applied = 0.0
				row.refinanced_portion = 0.0

	# Reverse materialized surcharges
	for p_row in ref_doc.projected_surcharges or []:
		if p_row.materialized_dle:
			dle = frappe.db.get_value(
				"Debt Ledger Entry", p_row.materialized_dle, ["paid_amount", "refinanced_amount"], as_dict=True
			)
			if dle:
				apply_dle_settlement(
					p_row.materialized_dle,
					paid_delta=-to_decimal(dle.paid_amount, quantum),
					refinanced_delta=-to_decimal(dle.refinanced_amount, quantum),
				)
		p_row.materialized_service_charge = None
		p_row.materialized_dle = None
	reverse_triggered_late_surcharges("Debt Refinancing", ref_doc.name)

	# Restore previous_refinancing if this was a restructuring
	if cint(ref_doc.is_restructuring) and ref_doc.previous_refinancing:
		prev_doc = frappe.get_doc("Debt Refinancing", ref_doc.previous_refinancing, for_update=True)
		prev_doc.status = "Active"
		prev_doc.restructured_by_refinancing = None
		prev_doc.reserved_by_restructuring = None
		unissued_p = Decimal("0").quantize(quantum)
		unissued_nc = Decimal("0").quantize(quantum)
		for srow in prev_doc.amortization_schedule or []:
			if not srow.debt_ledger_entry and srow.status == "Refinanced":
				srow.status = "Pending Generation"
				unissued_p += to_decimal(srow.principal_amount, quantum)
				unissued_nc += to_decimal(srow.non_capitalized_interest_amount, quantum)
			elif srow.debt_ledger_entry and srow.status == "Refinanced":
				dle_status = frappe.db.get_value("Debt Ledger Entry", srow.debt_ledger_entry, "status")
				srow.status = "Partially Paid" if dle_status == "Partially Paid" else "Pending Payment"
		prev_doc.unissued_principal = float(unissued_p)
		prev_doc.unissued_non_capitalized_interest = float(unissued_nc)
		prev_doc.flags._internal_refinancing_update = True
		prev_doc.flags.ignore_validate_update_after_submit = True
		prev_doc.save(ignore_permissions=True)

	# Return refinancing to Pending Down Payment (or Expired if expiration already passed)
	now_ts = local_now()
	if ref_doc.down_payment_expires_at and get_datetime(ref_doc.down_payment_expires_at) >= now_ts:
		ref_doc.status = "Pending Down Payment"
		dle_names = [r.debt_ledger_entry for r in (ref_doc.settled_debts or []) if r.debt_ledger_entry]
		reserve_dles_for_refinancing(dle_names, ref_doc.name, ref_doc.down_payment_expires_at)
		if cint(ref_doc.is_restructuring) and ref_doc.previous_refinancing:
			frappe.db.set_value(
				"Debt Refinancing",
				ref_doc.previous_refinancing,
				"reserved_by_restructuring",
				ref_doc.name,
				update_modified=False,
			)
	else:
		ref_doc.status = "Expired"

	ref_doc.down_payment_paid_amount = 0.0
	ref_doc.down_payment_receipt = None
	ref_doc.formalized_at = None
	ref_doc.unissued_principal = 0.0
	ref_doc.unissued_non_capitalized_interest = 0.0
	ref_doc.revisions = []
	ref_doc.flags._internal_refinancing_update = True
	ref_doc.flags.ignore_validate_update_after_submit = True
	with authorize_refinancing_formalization(ref_doc):
		ref_doc.save(ignore_permissions=True)


def _assert_no_pending_emitted_installments(ref_doc: DebtRefinancing, quantum: Decimal) -> None:
	"""Req 13.5: Early operations require settling pending emitted installments of the same refinancing first."""
	pending = frappe.db.sql(
		"""
		SELECT name, installment_number, outstanding_amount
		FROM `tabDebt Ledger Entry`
		WHERE reference_doctype = 'Debt Refinancing'
		  AND reference_name = %s
		  AND entry_type = 'Refinancing Installment'
		  AND outstanding_amount > 0
		  AND docstatus != 2
		ORDER BY due_date ASC, name ASC
		""",
		(ref_doc.name,),
		as_dict=True,
	)
	pending_real = [p for p in pending if to_decimal(p.outstanding_amount, quantum) >= quantum]
	if pending_real:
		frappe.throw(
			_(
				"Settle pending emitted installment(s) of Debt Refinancing {0} first before executing early operations ({1})."
			).format(ref_doc.name, ", ".join(p.name for p in pending_real[:3]))
		)


def _assert_not_reserved_by_restructuring(ref_doc: DebtRefinancing) -> None:
	if ref_doc.reserved_by_restructuring:
		frappe.throw(
			_(
				"Debt Refinancing {0} is currently reserved by restructuring proposal {1}. "
				"Voluntary early operations are blocked until that proposal is formalized, cancelled, or expires."
			).format(ref_doc.name, ref_doc.reserved_by_restructuring)
		)


def quote_early_installments(ref_doc, installment_numbers, payment_date, quantum: Decimal) -> list[dict]:
	"""Price the next consecutive installments on the current agreement without writing records."""
	numbers = sorted(cint(number) for number in installment_numbers)
	if not numbers or numbers[0] <= 0 or len(set(numbers)) != len(numbers):
		frappe.throw(_("Select each future installment number only once."))
	pending = sorted(
		(row for row in ref_doc.amortization_schedule or [] if row.status == "Pending Generation"),
		key=lambda row: cint(row.installment_number),
	)
	selected = pending[:len(numbers)]
	if numbers != [cint(row.installment_number) for row in selected]:
		frappe.throw(_("Early installments must be selected sequentially starting from the next pending installment."))

	accrued = compute_proportional_accrued_interest(ref_doc, payment_date, quantum)
	quote = []
	for index, row in enumerate(selected):
		principal = to_decimal(row.principal_amount, quantum)
		non_capitalized = to_decimal(row.non_capitalized_interest_amount, quantum)
		interest = accrued if index == 0 else Decimal("0").quantize(quantum)
		quote.append({
			"row": row,
			"principal": principal,
			"non_capitalized": non_capitalized,
			"ordinary_interest": interest,
			"amount": principal + interest + non_capitalized,
		})
	return quote


def execute_early_installments_from_receipt(
	refinancing_name: str,
	installment_numbers: list[int],
	payment_receipt_name: str,
	payment_date: date | str,
	*,
	restricted_amount: Decimal = Decimal(0),
) -> dict:
	"""Generate and settle selected future installments early, removing unaccrued future interest."""
	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)
	pay_dt = getdate(payment_date or local_today())
	nums = sorted(cint(number) for number in installment_numbers or [])

	sc = frappe.db.get_value("Debt Refinancing", refinancing_name, "service_contract")
	lock_contract_obligations_and_sources(sc)
	expire_overdue_proposals(sc)
	frappe.db.sql("SELECT name FROM `tabDebt Refinancing` WHERE name = %s FOR UPDATE", (refinancing_name,))

	ref_doc = frappe.get_doc("Debt Refinancing", refinancing_name, for_update=True)
	if cint(ref_doc.docstatus) != 1 or ref_doc.status != "Active":
		frappe.throw(_("Debt Refinancing {0} must be Active.").format(refinancing_name))
	_assert_not_reserved_by_restructuring(ref_doc)
	_assert_no_pending_emitted_installments(ref_doc, quantum)

	pending_gen = sorted(
		[r for r in (ref_doc.amortization_schedule or []) if r.status == "Pending Generation"],
		key=lambda r: cint(r.installment_number),
	)
	quote = quote_early_installments(ref_doc, nums, pay_dt, quantum)

	prev_sched_json = _serialize_schedule(ref_doc.amortization_schedule)
	old_future_interest = sum(
		(to_decimal(r.interest_amount, quantum) for r in pending_gen), zero
	).quantize(quantum)

	remaining_rows = pending_gen[len(nums) :]
	principal_settled = zero
	nc_settled = zero
	ordinary_interest_settled = zero
	created_dles: list[str] = []

	with _suppress_refinancing_sync(ref_doc.name):
		for item in quote:
			row = item["row"]
			p_amt = item["principal"]
			nc_amt = item["non_capitalized"]
			interest = item["ordinary_interest"]
			early_total = item["amount"]

			row.interest_amount = float(interest)
			row.installment_amount = float(early_total)
			row.amount = float(early_total)
			row.effective_generation_date = pay_dt
			row.is_early_generated = 1
			frappe.db.set_value(
				"Amortization Schedule Item",
				row.name,
				{
					"interest_amount": float(interest),
					"installment_amount": float(early_total),
					"amount": float(early_total),
					"effective_generation_date": pay_dt,
					"is_early_generated": 1,
				},
				update_modified=False,
			)

			dle = make_debt_ledger_entry(
				contract_name=ref_doc.service_contract,
				entry_type="Refinancing Installment",
				amount=early_total,
				ref_dt="Debt Refinancing",
				ref_dn=ref_doc.name,
				description=_("Early Refinancing Installment #{0} — {1}").format(row.installment_number, ref_doc.name),
				reference_date=pay_dt,
				due_date=pay_dt,
				scheduled_date=row.scheduled_generation_date,
				refinancing_installment_id=row.name,
				installment_number=row.installment_number,
				principal_component=p_amt,
				interest_component=nc_amt + interest,
			)
			apply_dle_settlement(
				dle.name,
				paid_delta=early_total,
				restricted_delta=min(early_total, restricted_amount),
				trigger={"doctype": "Payment Receipt", "name": payment_receipt_name},
			)
			restricted_amount = max(zero, restricted_amount - early_total)
			row.debt_ledger_entry = dle.name
			row.status = "Paid"
			principal_settled = (principal_settled + p_amt).quantize(quantum)
			nc_settled = (nc_settled + nc_amt).quantize(quantum)
			ordinary_interest_settled += interest
			created_dles.append(dle.name)

	new_unissued_p = max(zero, (to_decimal(ref_doc.unissued_principal, quantum) - principal_settled).quantize(quantum))
	new_unissued_nc = max(
		zero, (to_decimal(ref_doc.unissued_non_capitalized_interest, quantum) - nc_settled).quantize(quantum)
	)

	# Recalculate remaining future installments over reduced principal (eliminating interest on paid principal)
	if remaining_rows and (new_unissued_p >= quantum or new_unissued_nc >= quantum):
		next_start_num = cint(remaining_rows[0].installment_number)
		next_start_date = getdate(remaining_rows[0].scheduled_generation_date)
		recalc = compute_amortization_schedule(
			principal=new_unissued_p,
			installments=len(remaining_rows),
			modality=ref_doc.interest_modality or "No Interest",
			annual_rate=ref_doc.annual_interest_rate or 0,
			start_date=next_start_date,
			installment_due_days=cint(ref_doc.installment_due_days_applied)
			if ref_doc.installment_due_days_applied is not None
			else 15,
			non_capitalized_interest=new_unissued_nc,
			start_installment_number=next_start_num,
			anchor_day=ref_doc.anchor_day or next_start_date.day,
			period_start_anchor=pay_dt,
			quantum=quantum,
		)
		for row, new_vals in zip(remaining_rows, recalc, strict=True):
			row.period_start_date = new_vals["period_start_date"]
			row.opening_principal = float(new_vals["opening_principal"])
			row.principal_amount = float(new_vals["principal_amount"])
			row.interest_amount = float(new_vals["interest_amount"])
			row.non_capitalized_interest_amount = float(new_vals["non_capitalized_interest_amount"])
			row.installment_amount = float(new_vals["installment_amount"])
			row.amount = float(new_vals["installment_amount"])
			row.closing_principal = float(new_vals["closing_principal"])

	new_future_interest = sum(
		(to_decimal(r.interest_amount, quantum) for r in remaining_rows), zero
	).quantize(quantum)
	future_interest_reduced = max(
		zero, (old_future_interest - new_future_interest - ordinary_interest_settled).quantize(quantum)
	)

	ref_doc.unissued_principal = float(new_unissued_p)
	ref_doc.unissued_non_capitalized_interest = float(new_unissued_nc)
	ref_doc.total_principal_paid = float(
		(to_decimal(ref_doc.total_principal_paid, quantum) + principal_settled).quantize(quantum)
	)
	ref_doc.total_interest_paid = float(
		(to_decimal(ref_doc.total_interest_paid, quantum) + nc_settled + ordinary_interest_settled).quantize(quantum)
	)
	ref_doc.last_capital_change_date = pay_dt
	ref_doc.last_interest_accrual_date = pay_dt

	if new_unissued_p < quantum and new_unissued_nc < quantum and to_decimal(ref_doc.issued_principal_pending, quantum) < quantum:
		ref_doc.status = "Completed"

	_append_revision(
		ref_doc,
		revision_type="Early Installment",
		effective_date=pay_dt,
		previous_schedule_json=prev_sched_json,
		resulting_schedule_json=_serialize_schedule(ref_doc.amortization_schedule),
		principal_settled_delta=principal_settled,
		accrued_interest_delta=nc_settled + ordinary_interest_settled,
		future_interest_reduced=future_interest_reduced,
		trigger_payment_receipt=payment_receipt_name,
		reason=_("Early payment of installment(s): {0}").format(", ".join(str(n) for n in nums)),
	)

	ref_doc.flags._internal_refinancing_update = True
	ref_doc.flags.ignore_validate_update_after_submit = True
	with authorize_refinancing_formalization(ref_doc):
		ref_doc.save(ignore_permissions=True)

	if ref_doc.status == "Completed":
		queue_domain_event(
			"refinancing_settled",
			{
				"service_contract": ref_doc.service_contract,
				"debt_refinancing": ref_doc.name,
				"payment_receipt": payment_receipt_name,
			},
			source_doctype="Debt Refinancing",
			source_name=ref_doc.name,
			verify_state={"docstatus": 1, "status": "Completed"},
		)

	return {
		"created_dles": created_dles,
		"total_charged": float(principal_settled + nc_settled + ordinary_interest_settled),
		"principal_settled": float(principal_settled),
		"future_interest_reduced": float(future_interest_reduced),
		"status": ref_doc.status,
	}


def quote_capital_payment(
	ref_doc: DebtRefinancing,
	capital_amount: Decimal | float | int | str,
	recalculation_mode: str,
	payment_date: date | str,
	quantum: Decimal,
) -> tuple[Decimal, list[dict], Decimal]:
	"""Price an extraordinary principal payment and build its future schedule in memory."""
	zero = Decimal("0").quantize(quantum)
	cap_dec = to_decimal(capital_amount, quantum)
	if recalculation_mode not in ("Reduce Term", "Reduce Installment"):
		frappe.throw(_("Recalculation mode must be 'Reduce Term' or 'Reduce Installment'."))
	if cap_dec < quantum:
		frappe.throw(_("Capital payment amount must be greater than zero."))
	_assert_not_reserved_by_restructuring(ref_doc)

	unissued_p = to_decimal(ref_doc.unissued_principal, quantum)
	if cap_dec >= unissued_p:
		frappe.throw(
			_(
				"Capital payment ({0}) equals or exceeds remaining unissued principal ({1}). Use Early Full Settlement instead."
			).format(cap_dec, unissued_p)
		)

	pending_gen = sorted(
		[r for r in (ref_doc.amortization_schedule or []) if r.status == "Pending Generation"],
		key=lambda r: cint(r.installment_number),
	)
	if not pending_gen:
		frappe.throw(_("No future Pending Generation installments remain to recalculate."))

	old_future_interest = sum(
		(to_decimal(r.interest_amount, quantum) for r in pending_gen), zero
	).quantize(quantum)

	new_unissued_p = (unissued_p - cap_dec).quantize(quantum)
	unissued_nc = to_decimal(ref_doc.unissued_non_capitalized_interest, quantum)
	# Next installment date stays unchanged (extraordinary capital payment NEVER marks next installment as paid!)
	next_start_date = getdate(pending_gen[0].scheduled_generation_date)
	next_start_num = cint(pending_gen[0].installment_number)

	installment_target = None
	if recalculation_mode == "Reduce Term":
		previous_installment = to_decimal(pending_gen[0].installment_amount or ref_doc.monthly_installment_amount, quantum)
		if previous_installment > zero:
			installment_target = previous_installment

	new_rows = compute_amortization_schedule(
		principal=new_unissued_p,
		installments=len(pending_gen),
		modality=ref_doc.interest_modality or "No Interest",
		annual_rate=ref_doc.annual_interest_rate or 0,
		start_date=next_start_date,
		installment_due_days=cint(ref_doc.installment_due_days_applied)
		if ref_doc.installment_due_days_applied is not None
		else 15,
		non_capitalized_interest=unissued_nc,
		start_installment_number=next_start_num,
		anchor_day=ref_doc.anchor_day or next_start_date.day,
		period_start_anchor=getdate(payment_date),
		quantum=quantum,
		installment_target=installment_target,
	)

	new_future_interest = sum((r["interest_amount"] for r in new_rows), zero).quantize(quantum)
	return new_unissued_p, new_rows, max(zero, (old_future_interest - new_future_interest).quantize(quantum))


def execute_capital_payment_from_receipt(
	refinancing_name: str,
	capital_amount: Decimal | float | int | str,
	recalculation_mode: str,
	payment_receipt_name: str,
	payment_date: date | str,
	*,
	restricted_amount: Decimal = Decimal(0),
) -> dict:
	"""Apply an extraordinary principal payment reducing unissued_principal and recalculating schedule."""
	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)
	pay_dt = getdate(payment_date or local_today())
	cap_dec = to_decimal(capital_amount, quantum)

	sc = frappe.db.get_value("Debt Refinancing", refinancing_name, "service_contract")
	lock_contract_obligations_and_sources(sc)
	expire_overdue_proposals(sc)
	frappe.db.sql("SELECT name FROM `tabDebt Refinancing` WHERE name = %s FOR UPDATE", (refinancing_name,))

	ref_doc = frappe.get_doc("Debt Refinancing", refinancing_name, for_update=True)
	if cint(ref_doc.docstatus) != 1 or ref_doc.status != "Active":
		frappe.throw(_("Debt Refinancing {0} must be Active.").format(refinancing_name))
	_assert_no_pending_emitted_installments(ref_doc, quantum)

	new_unissued_p, new_rows, future_interest_reduced = quote_capital_payment(
		ref_doc, cap_dec, recalculation_mode, pay_dt, quantum
	)
	prev_sched_json = _serialize_schedule(ref_doc.amortization_schedule)

	with _suppress_refinancing_sync(ref_doc.name):
		dle = make_debt_ledger_entry(
			contract_name=ref_doc.service_contract,
			entry_type="Refinancing Capital Payment",
			amount=cap_dec,
			ref_dt="Debt Refinancing",
			ref_dn=ref_doc.name,
			description=_("Extraordinary Capital Payment ({0}) — {1}").format(recalculation_mode, ref_doc.name),
			reference_date=pay_dt,
			due_date=pay_dt,
			refinancing_installment_id=f"CAP-{payment_receipt_name}",
			principal_component=cap_dec,
			interest_component=zero,
		)
		apply_dle_settlement(
			dle.name,
			paid_delta=cap_dec,
			restricted_delta=restricted_amount,
			trigger={"doctype": "Payment Receipt", "name": payment_receipt_name},
		)

	# Keep non-Pending Generation historical rows intact and replace only Pending Generation rows
	preserved = [r for r in (ref_doc.amortization_schedule or []) if r.status != "Pending Generation"]
	ref_doc.amortization_schedule = []
	for p in preserved:
		ref_doc.append("amortization_schedule", p.as_dict())
	for nr in new_rows:
		ref_doc.append(
			"amortization_schedule",
			{
				"installment_number": nr["installment_number"],
				"period_start_date": nr["period_start_date"],
				"scheduled_generation_date": nr["scheduled_generation_date"],
				"due_date": nr["due_date"],
				"opening_principal": float(nr["opening_principal"]),
				"principal_amount": float(nr["principal_amount"]),
				"interest_amount": float(nr["interest_amount"]),
				"non_capitalized_interest_amount": float(nr["non_capitalized_interest_amount"]),
				"installment_amount": float(nr["installment_amount"]),
				"amount": float(nr["installment_amount"]),
				"closing_principal": float(nr["closing_principal"]),
				"is_early_generated": 0,
				"status": "Pending Generation",
			},
		)

	ref_doc.unissued_principal = float(new_unissued_p)
	ref_doc.total_principal_paid = float(
		(to_decimal(ref_doc.total_principal_paid, quantum) + cap_dec).quantize(quantum)
	)
	ref_doc.monthly_installment_amount = float(new_rows[0]["installment_amount"])
	ref_doc.last_capital_change_date = pay_dt

	rev_type = (
		"Capital Payment - Reduce Term"
		if recalculation_mode == "Reduce Term"
		else "Capital Payment - Reduce Installment"
	)
	_append_revision(
		ref_doc,
		revision_type=rev_type,
		effective_date=pay_dt,
		previous_schedule_json=prev_sched_json,
		resulting_schedule_json=_serialize_schedule(ref_doc.amortization_schedule),
		principal_settled_delta=cap_dec,
		future_interest_reduced=future_interest_reduced,
		trigger_payment_receipt=payment_receipt_name,
		reason=_("Extraordinary capital payment of {0} ({1})").format(cap_dec, recalculation_mode),
	)

	ref_doc.flags._internal_refinancing_update = True
	ref_doc.flags.ignore_validate_update_after_submit = True
	with authorize_refinancing_formalization(ref_doc):
		ref_doc.save(ignore_permissions=True)

	return {
		"debt_ledger_entry": dle.name,
		"capital_paid": float(cap_dec),
		"new_unissued_principal": float(new_unissued_p),
		"remaining_installments": len(new_rows),
		"new_installment_amount": float(new_rows[0]["installment_amount"]),
		"future_interest_reduced": float(future_interest_reduced),
	}


def execute_early_settlement_from_receipt(
	refinancing_name: str,
	payment_receipt_name: str,
	payment_date: date | str,
	*,
	restricted_amount: Decimal = Decimal(0),
) -> dict:
	"""Settle remaining unissued principal + proportional accrued interest + non-cap interest; mark Completed."""
	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)
	pay_dt = getdate(payment_date or local_today())

	sc = frappe.db.get_value("Debt Refinancing", refinancing_name, "service_contract")
	lock_contract_obligations_and_sources(sc)
	expire_overdue_proposals(sc)
	frappe.db.sql("SELECT name FROM `tabDebt Refinancing` WHERE name = %s FOR UPDATE", (refinancing_name,))

	ref_doc = frappe.get_doc("Debt Refinancing", refinancing_name, for_update=True)
	if cint(ref_doc.docstatus) != 1 or ref_doc.status != "Active":
		frappe.throw(_("Debt Refinancing {0} must be Active.").format(refinancing_name))
	_assert_not_reserved_by_restructuring(ref_doc)
	_assert_no_pending_emitted_installments(ref_doc, quantum)

	unissued_p = to_decimal(ref_doc.unissued_principal, quantum)
	unissued_nc = to_decimal(ref_doc.unissued_non_capitalized_interest, quantum)
	accrued_int = compute_proportional_accrued_interest(ref_doc, pay_dt, quantum)
	total_int_due = (accrued_int + unissued_nc).quantize(quantum)
	settlement_total = (unissued_p + total_int_due).quantize(quantum)
	if settlement_total < quantum:
		frappe.throw(_("Debt Refinancing {0} has no remaining balance to settle.").format(refinancing_name))

	prev_sched_json = _serialize_schedule(ref_doc.amortization_schedule)
	old_future_interest = sum(
		(
			to_decimal(r.interest_amount, quantum)
			for r in (ref_doc.amortization_schedule or [])
			if r.status == "Pending Generation"
		),
		zero,
	).quantize(quantum)
	future_interest_reduced = max(zero, (old_future_interest - accrued_int).quantize(quantum))

	with _suppress_refinancing_sync(ref_doc.name):
		dle = make_debt_ledger_entry(
			contract_name=ref_doc.service_contract,
			entry_type="Refinancing Early Settlement",
			amount=settlement_total,
			ref_dt="Debt Refinancing",
			ref_dn=ref_doc.name,
			description=_("Early Full Settlement — {0}").format(ref_doc.name),
			reference_date=pay_dt,
			due_date=pay_dt,
			refinancing_installment_id=f"SETTLE-{payment_receipt_name}",
			principal_component=unissued_p,
			interest_component=total_int_due,
		)
		apply_dle_settlement(
			dle.name,
			paid_delta=settlement_total,
			restricted_delta=restricted_amount,
			trigger={"doctype": "Payment Receipt", "name": payment_receipt_name},
		)

	for row in ref_doc.amortization_schedule or []:
		if row.status == "Pending Generation":
			row.status = "Replaced"

	ref_doc.unissued_principal = 0.0
	ref_doc.unissued_non_capitalized_interest = 0.0
	ref_doc.total_principal_paid = float(
		(to_decimal(ref_doc.total_principal_paid, quantum) + unissued_p).quantize(quantum)
	)
	ref_doc.total_interest_paid = float(
		(to_decimal(ref_doc.total_interest_paid, quantum) + total_int_due).quantize(quantum)
	)
	ref_doc.last_interest_accrual_date = pay_dt
	ref_doc.last_capital_change_date = pay_dt
	ref_doc.status = "Completed"

	_append_revision(
		ref_doc,
		revision_type="Early Full Settlement",
		effective_date=pay_dt,
		previous_schedule_json=prev_sched_json,
		resulting_schedule_json=_serialize_schedule(ref_doc.amortization_schedule),
		principal_settled_delta=unissued_p,
		accrued_interest_delta=total_int_due,
		future_interest_reduced=future_interest_reduced,
		trigger_payment_receipt=payment_receipt_name,
		reason=_("Early full settlement (principal {0}, proportional accrued interest {1})").format(
			unissued_p, total_int_due
		),
	)

	ref_doc.flags._internal_refinancing_update = True
	ref_doc.flags.ignore_validate_update_after_submit = True
	with authorize_refinancing_formalization(ref_doc):
		ref_doc.save(ignore_permissions=True)

	queue_domain_event(
		"refinancing_settled",
		{
			"service_contract": ref_doc.service_contract,
			"debt_refinancing": ref_doc.name,
			"payment_receipt": payment_receipt_name,
		},
		source_doctype="Debt Refinancing",
		source_name=ref_doc.name,
		verify_state={"docstatus": 1, "status": "Completed"},
	)

	return {
		"debt_ledger_entry": dle.name,
		"principal_settled": float(unissued_p),
		"accrued_interest": float(total_int_due),
		"settlement_total": float(settlement_total),
		"future_interest_reduced": float(future_interest_reduced),
		"status": ref_doc.status,
	}


def reverse_refinancing_operation_from_receipt(
	refinancing_name: str,
	payment_receipt_name: str,
	reason: str | None = None,
) -> None:
	"""Reverse the latest early operation on Debt Refinancing if no later operations occurred."""
	quantum, _prec = get_currency_quantum()
	sc = frappe.db.get_value("Debt Refinancing", refinancing_name, "service_contract")
	if not sc:
		return

	lock_contract_obligations_and_sources(sc)
	frappe.db.sql("SELECT name FROM `tabDebt Refinancing` WHERE name = %s FOR UPDATE", (refinancing_name,))
	ref_doc = frappe.get_doc("Debt Refinancing", refinancing_name, for_update=True)

	revisions = ref_doc.revisions or []
	reversed_receipts = {r.trigger_payment_receipt for r in revisions if r.revision_type == "Operation Reversal"}
	revs = sorted(
		(r for r in revisions if r.trigger_payment_receipt not in reversed_receipts),
		key=lambda r: cint(r.revision_number),
	)
	if (
		not revs
		or revs[-1].trigger_payment_receipt != payment_receipt_name
		or revs[-1].revision_type == "Operation Reversal"
		or ref_doc.reserved_by_restructuring
		or ref_doc.status == "Restructured"
	):
		frappe.throw(
			_(
				"Cannot reverse Payment Receipt {0} because later operations already exist on Debt Refinancing {1}."
			).format(payment_receipt_name, refinancing_name)
		)

	latest_rev = revs[-1]
	prev_snapshot = json.loads(latest_rev.previous_schedule_json or "[]")
	result_snapshot = json.loads(latest_rev.resulting_schedule_json or "[]")
	current_snapshot = _serialize_schedule(ref_doc.amortization_schedule)
	result_emitted = {r["debt_ledger_entry"]: r["status"] for r in result_snapshot if r.get("debt_ledger_entry")}
	current_emitted = {r.debt_ledger_entry: r.status for r in ref_doc.amortization_schedule if r.debt_ledger_entry}
	if result_emitted != current_emitted:
		frappe.throw(
			_("Cannot reverse Payment Receipt {0} because installment activity followed the refinancing operation.").format(
				payment_receipt_name
			)
		)
	prev_emitted = {r["debt_ledger_entry"] for r in prev_snapshot if r.get("debt_ledger_entry")}
	# Delete DLEs generated specifically by this receipt operation
	op_dles = frappe.get_all(
		"Debt Ledger Entry",
		filters={
			"reference_doctype": "Debt Refinancing",
			"reference_name": refinancing_name,
			"docstatus": ["!=", 2],
		},
		fields=["name", "entry_type", "refinancing_installment_id", "paid_amount"],
	)
	to_delete: list[str] = []
	for d in op_dles:
		if d.entry_type in ("Refinancing Capital Payment", "Refinancing Early Settlement") and (
			d.refinancing_installment_id in (f"CAP-{payment_receipt_name}", f"SETTLE-{payment_receipt_name}")
		):
			to_delete.append(d.name)
		elif latest_rev.revision_type == "Early Installment" and d.name in result_emitted and d.name not in prev_emitted:
			to_delete.append(d.name)

	# Reverse settlement on those DLEs and causally void them without physical deletion
	with _suppress_refinancing_sync(ref_doc.name):
		for dle_name in to_delete:
			dle_doc = frappe.get_doc("Debt Ledger Entry", dle_name, for_update=True)
			paid_dec = to_decimal(dle_doc.paid_amount, quantum)
			if paid_dec > 0:
				apply_dle_settlement(
					dle_name,
					paid_delta=-paid_dec,
					restricted_delta=-to_decimal(dle_doc.restricted_settled_amount, quantum),
					trigger={"doctype": "Payment Receipt", "name": payment_receipt_name},
				)
			with authorized_execution_plan(ref_doc, issuer=DebtRefinancing._execution_issuer, operation="void_obligation", action="void", payload=(dle_name, payment_receipt_name)):
				void_unsettled_debt_for_refinancing_reversal(
					dle_name, owner=ref_doc,
					refinancing_name=ref_doc.name,
					payment_receipt_name=payment_receipt_name,
					void_reason=reason,
				)

	# Restore schedule from previous_schedule_json
	ref_doc.amortization_schedule = []
	restored_unissued_p = Decimal("0").quantize(quantum)
	restored_unissued_nc = Decimal("0").quantize(quantum)
	for item in prev_snapshot:
		row_name = item.get("name")
		identity = {"name": row_name} if row_name and frappe.db.exists("Amortization Schedule Item", row_name) else {}
		ref_doc.append(
			"amortization_schedule",
			{
				**identity,
				"installment_number": item["installment_number"],
				"period_start_date": item.get("period_start_date"),
				"scheduled_generation_date": item.get("scheduled_generation_date"),
				"effective_generation_date": item.get("effective_generation_date"),
				"due_date": item.get("due_date"),
				"opening_principal": item.get("opening_principal", 0),
				"principal_amount": item.get("principal_amount", 0),
				"interest_amount": item.get("interest_amount", 0),
				"non_capitalized_interest_amount": item.get("non_capitalized_interest_amount", 0),
				"installment_amount": item.get("installment_amount", 0),
				"amount": item.get("installment_amount", 0),
				"closing_principal": item.get("closing_principal", 0),
				"is_early_generated": item.get("is_early_generated", 0),
				"status": item.get("status", "Pending Generation"),
				"debt_ledger_entry": item.get("debt_ledger_entry"),
			},
		)
		if item.get("status") == "Pending Generation":
			restored_unissued_p += to_decimal(item.get("principal_amount", 0), quantum)
			restored_unissued_nc += to_decimal(item.get("non_capitalized_interest_amount", 0), quantum)

	ref_doc.unissued_principal = float(restored_unissued_p)
	ref_doc.unissued_non_capitalized_interest = float(restored_unissued_nc)
	ref_doc.total_principal_paid = float(
		max(
			Decimal("0").quantize(quantum),
			to_decimal(ref_doc.total_principal_paid, quantum)
			- to_decimal(latest_rev.principal_settled_delta, quantum),
		)
	)
	ref_doc.total_interest_paid = float(
		max(
			Decimal("0").quantize(quantum),
			to_decimal(ref_doc.total_interest_paid, quantum)
			- to_decimal(latest_rev.accrued_interest_delta, quantum),
		)
	)
	ref_doc.status = "Active"
	_append_revision(
		ref_doc,
		revision_type="Operation Reversal",
		effective_date=local_today(),
		previous_schedule_json=current_snapshot,
		resulting_schedule_json=_serialize_schedule(ref_doc.amortization_schedule),
		principal_settled_delta=-to_decimal(latest_rev.principal_settled_delta, quantum),
		accrued_interest_delta=-to_decimal(latest_rev.accrued_interest_delta, quantum),
		trigger_payment_receipt=payment_receipt_name,
		reason=reason,
	)
	ref_doc.flags._internal_refinancing_update = True
	ref_doc.flags.ignore_validate_update_after_submit = True
	with authorize_refinancing_formalization(ref_doc):
		ref_doc.save(ignore_permissions=True)


@frappe.whitelist(methods=["POST"])
def generate_due_installments(
	as_of_date: str | date | None = None,
	refinancing_name: str | None = None,
) -> dict:
	"""Idempotently generate due Refinancing Installment DLEs for Active agreements.

	Safe under concurrency, preserves anchor_day, never penalizes due_date on late catch-up,
	and continues generating regardless of individual service suspension/termination while the
	parent Service Contract remains open.
	"""
	if frappe.session.user != "Administrator" and not frappe.flags.in_scheduler:
		if not (
			frappe.has_permission("Debt Refinancing", "write")
			or "Collections Manager" in frappe.get_roles()
			or "System Manager" in frappe.get_roles()
		):
			frappe.throw(_("Not permitted to generate refinancing installments."), frappe.PermissionError)

	return _generate_installments(as_of_date, refinancing_name)


def issue_bill_installments(doc, method=None):
	"""Catch up a due scheduled installment in the same transaction as ordinary billing."""
	if doc.docstatus != 1 or doc._action != "submit":
		return
	agreements = frappe.db.sql(
		"""SELECT name FROM `tabDebt Refinancing` WHERE service_contract=%s AND docstatus=1
		AND status='Active' ORDER BY name LOCK IN SHARE MODE""", doc.service_contract, pluck=True)
	for agreement in agreements:
		_generate_installments(local_today(), agreement, period=(getdate(doc.start_date), getdate(doc.end_date)))
	if agreements:
		doc.include_installments()


def _generate_installments(as_of_date, refinancing_name, *, period=None):
	eval_dt = getdate(as_of_date or local_today())
	filters = {"docstatus": 1, "status": "Active"}
	if refinancing_name:
		filters["name"] = refinancing_name

	ref_rows = frappe.get_all(
		"Debt Refinancing",
		filters=filters,
		fields=["name", "service_contract"],
		order_by="service_contract asc, name asc",
	)

	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)
	generated: list[dict] = []

	for rr in ref_rows:
		# Canonical lock order: L0 (SHARE) -> L2 (Service Contract) -> L4a/L4b -> L6 (Debt Refinancing)
		if frappe.db.exists("DocType", "Treasury Enablement Cycle"):
			frappe.db.sql(
				"SELECT name FROM `tabDocType` WHERE name = %s LOCK IN SHARE MODE",
				("Treasury Enablement Cycle",),
			)
		lock_contract_obligations_and_sources(rr.service_contract)
		sc_row = frappe.db.get_value(
			"Service Contract",
			rr.service_contract,
			["docstatus", "status"],
			as_dict=True,
			for_update=True,
		)
		if not sc_row or cint(sc_row.docstatus) != 1 or sc_row.status != "Active":
			continue

		frappe.db.sql(
			"SELECT name FROM `tabDebt Refinancing` WHERE name = %s FOR UPDATE",
			(rr.name,),
		)
		ref_doc = frappe.get_doc("Debt Refinancing", rr.name, for_update=True)
		if cint(ref_doc.docstatus) != 1 or ref_doc.status != "Active":
			continue

		due_days = max(
			0,
			cint(ref_doc.installment_due_days_applied)
			if ref_doc.installment_due_days_applied is not None
			else 15,
		)
		changed = False

		for row in sorted(ref_doc.amortization_schedule or [], key=lambda r: cint(r.installment_number)):
			if row.status != "Pending Generation" or row.debt_ledger_entry:
				continue
			sched_dt = getdate(row.scheduled_generation_date or row.due_date)
			if sched_dt > eval_dt or (period and not period[0] <= sched_dt <= period[1]):
				continue

			# Idempotency check in DB
			existing_dle = frappe.db.get_value(
				"Debt Ledger Entry",
				{
					"reference_doctype": "Debt Refinancing",
					"reference_name": ref_doc.name,
					"entry_type": "Refinancing Installment",
					"refinancing_installment_id": row.name,
					"docstatus": ["!=", 2],
				},
				"name",
			)
			if existing_dle:
				row.debt_ledger_entry = existing_dle
				row.status = "Pending Payment"
				changed = True
				continue

			# Never penalize subscriber on late scheduler catch-up: max(scheduled, effective) + due_days
			eff_due_date = add_days(max(sched_dt, eval_dt), due_days)
			inst_amt = to_decimal(row.installment_amount or row.amount, quantum)
			p_amt = to_decimal(row.principal_amount, quantum)
			i_amt = to_decimal(row.interest_amount, quantum)
			nc_amt = to_decimal(row.non_capitalized_interest_amount, quantum)

			with _suppress_refinancing_sync(ref_doc.name):
				dle = make_debt_ledger_entry(
					contract_name=ref_doc.service_contract,
					entry_type="Refinancing Installment",
					amount=inst_amt,
					ref_dt="Debt Refinancing",
					ref_dn=ref_doc.name,
					description=_("Refinancing Installment #{0} — {1}").format(row.installment_number, ref_doc.name),
					reference_date=eval_dt,
					due_date=eff_due_date,
					scheduled_date=sched_dt,
					scheduled_period=format_period_mm_yyyy(sched_dt),
					refinancing_installment_id=row.name,
					installment_number=row.installment_number,
					principal_component=p_amt,
					interest_component=(i_amt + nc_amt).quantize(quantum),
				)

			dle.reload()
			row.debt_ledger_entry = dle.name
			row.effective_generation_date = eval_dt
			row.due_date = eff_due_date
			if dle.status == "Paid":
				row.status = "Paid"
			elif dle.status == "Partially Paid":
				row.status = "Partially Paid"
			else:
				row.status = "Pending Payment"

			ref_doc.unissued_principal = float(
				max(zero, (to_decimal(ref_doc.unissued_principal, quantum) - p_amt).quantize(quantum))
			)
			ref_doc.unissued_non_capitalized_interest = float(
				max(zero, (to_decimal(ref_doc.unissued_non_capitalized_interest, quantum) - nc_amt).quantize(quantum))
			)
			ref_doc.last_interest_accrual_date = sched_dt
			changed = True

			generated.append(
				{
					"debt_refinancing": ref_doc.name,
					"installment_number": cint(row.installment_number),
					"debt_ledger_entry": dle.name,
					"amount": float(inst_amt),
					"due_date": str(eff_due_date),
				}
			)

			queue_domain_event(
				"installment_issued",
				{
					"service_contract": ref_doc.service_contract,
					"debt_refinancing": ref_doc.name,
					"installment_number": cint(row.installment_number),
					"debt_ledger_entry": dle.name,
					"amount": float(inst_amt),
					"due_date": str(eff_due_date),
				},
				source_doctype="Debt Ledger Entry",
				source_name=dle.name,
			)

		if changed:
			_recompute_refinancing_pool_from_emitted(ref_doc, quantum)
			ref_doc.flags._internal_refinancing_update = True
			ref_doc.flags.ignore_validate_update_after_submit = True
			ref_doc.save(ignore_permissions=True)

	return {"as_of_date": str(eval_dt), "generated_count": len(generated), "generated": generated}


def _recompute_refinancing_pool_from_emitted(ref_doc: DebtRefinancing, quantum: Decimal) -> None:
	"""Reconcile issued balances and effective payments, including ordinary installments."""
	zero = Decimal("0").quantize(quantum)
	emitted = frappe.get_all(
		"Debt Ledger Entry",
		filters={
			"reference_doctype": "Debt Refinancing",
			"reference_name": ref_doc.name,
			"docstatus": ["!=", 2],
		},
		fields=[
			"name",
			"entry_type",
			"status",
			"amount",
			"outstanding_amount",
			"principal_component",
			"interest_component",
			"paid_amount",
			"advance_applied_amount",
		],
	)
	emitted_by_name = {d.name: d for d in emitted}
	issued_p_pending = zero
	total_emitted_outstanding = zero
	total_principal_paid = zero
	total_interest_paid = zero

	for d in emitted:
		out = to_decimal(d.outstanding_amount, quantum)
		total_emitted_outstanding = (total_emitted_outstanding + out).quantize(quantum)
		p_rem, _i_rem = _split_dle_principal_interest(d, quantum)
		issued_p_pending = (issued_p_pending + p_rem).quantize(quantum)
		if d.entry_type in ("Refinancing Installment", "Refinancing Capital Payment", "Refinancing Early Settlement"):
			paid = to_decimal(d.paid_amount, quantum) + to_decimal(d.advance_applied_amount, quantum)
			interest = to_decimal(d.interest_component, quantum)
			paid_interest = min(paid, interest)
			principal = to_decimal(d.principal_component, quantum) or to_decimal(d.amount, quantum) - interest
			total_interest_paid += paid_interest
			total_principal_paid += min(principal, paid - paid_interest)

	for row in ref_doc.amortization_schedule or []:
		if row.debt_ledger_entry and row.debt_ledger_entry in emitted_by_name:
			dle = emitted_by_name[row.debt_ledger_entry]
			if row.status not in ("Refinanced", "Replaced"):
				if dle.status == "Paid":
					row.status = "Paid"
				elif dle.status == "Partially Paid":
					row.status = "Partially Paid"
				else:
					row.status = "Pending Payment"

	ref_doc.issued_principal_pending = float(issued_p_pending)
	ref_doc.total_principal_paid = float(total_principal_paid)
	ref_doc.total_interest_paid = float(total_interest_paid)
	unissued_p = to_decimal(ref_doc.unissued_principal, quantum)
	unissued_nc = to_decimal(ref_doc.unissued_non_capitalized_interest, quantum)

	if (
		ref_doc.status == "Active"
		and unissued_p < quantum
		and unissued_nc < quantum
		and total_emitted_outstanding < quantum
	):
		ref_doc.status = "Completed"
		queue_domain_event(
			"refinancing_settled",
			{
				"service_contract": ref_doc.service_contract,
				"debt_refinancing": ref_doc.name,
			},
			source_doctype="Debt Refinancing",
			source_name=ref_doc.name,
			verify_state={"docstatus": 1, "status": "Completed"},
		)


@contextmanager
def _suppress_refinancing_sync(refinancing_name: str):
	"""Suppress re-entrant DLE on_update sync while this controller mutates and saves ref_doc."""
	suppressed = frappe.flags.get("_suppress_refinancing_dle_sync")
	if suppressed is None:
		suppressed = set()
		frappe.flags._suppress_refinancing_dle_sync = suppressed
	already = refinancing_name in suppressed
	if not already:
		suppressed.add(refinancing_name)
	try:
		yield
	finally:
		if not already:
			suppressed.discard(refinancing_name)


def sync_refinancing_on_dle_update(doc, method=None) -> None:
	"""Doc event hook keeping Debt Refinancing schedule and pool synced with DLE settlements."""
	if doc.reference_doctype != "Debt Refinancing" or not doc.reference_name:
		return
	if doc.reference_name in (frappe.flags.get("_suppress_refinancing_dle_sync") or ()):
		return
	if doc.entry_type not in (
		"Refinancing Installment",
		"Refinancing Capital Payment",
		"Refinancing Early Settlement",
	):
		return
	if not frappe.db.exists("Debt Refinancing", doc.reference_name):
		return

	# Canonical lock order: L4b (caller holds DLE) -> L6 (Debt Refinancing FOR UPDATE)
	locked_ref = frappe.db.sql(
		"""
		SELECT name, docstatus, status
		FROM `tabDebt Refinancing`
		WHERE name = %s
		FOR UPDATE
		""",
		(doc.reference_name,),
		as_dict=True,
	)
	if not locked_ref or cint(locked_ref[0].docstatus) != 1 or locked_ref[0].status not in ("Active", "Completed"):
		return

	quantum, _prec = get_currency_quantum()
	ref_doc = frappe.get_doc("Debt Refinancing", doc.reference_name, for_update=True)
	if cint(ref_doc.docstatus) != 1 or ref_doc.status not in ("Active", "Completed"):
		return
	was_completed = ref_doc.status == "Completed"
	_recompute_refinancing_pool_from_emitted(ref_doc, quantum)
	# Reopen to Active if a payment on an emitted installment was reversed and balance > 0
	if was_completed and (
		to_decimal(ref_doc.issued_principal_pending, quantum) >= quantum
		or to_decimal(doc.outstanding_amount, quantum) >= quantum
	):
		ref_doc.status = "Active"

	ref_doc.flags._internal_refinancing_update = True
	ref_doc.flags.ignore_validate_update_after_submit = True
	with authorize_refinancing_formalization(ref_doc):
		ref_doc.save(ignore_permissions=True)


def run_scheduled_refinancing_maintenance() -> dict:
	"""Daily scheduler task: expire overdue reservations and generate due refinancing installments."""
	frappe.flags.in_scheduler = True
	try:
		expired = expire_overdue_proposals()
		generated = generate_due_installments(as_of_date=local_today())
		return {"expired": expired, "generated": generated}
	finally:
		frappe.flags.in_scheduler = False


@frappe.whitelist(methods=["POST"])
def revalidate_proposal(refinancing_name: str, evaluation_date: str | None = None) -> dict:
	"""Re-capture live balances/surcharges on a Draft or stale Pending Down Payment proposal."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	doc = frappe.get_doc("Debt Refinancing", refinancing_name)
	doc.check_permission("write")

	eval_dt = getdate(evaluation_date or local_today())

	if cint(doc.docstatus) == 0:
		doc._capture_and_build_proposal(evaluation_date=eval_dt)
		doc.save()
		return {"debt_refinancing": doc.name, "status": doc.status, "current_total_debt": doc.current_total_debt}

	if cint(doc.docstatus) != 1 or doc.status != "Pending Down Payment":
		frappe.throw(_("Only Draft or Pending Down Payment proposals can be revalidated."))

	frappe.db.sql("SELECT name FROM `tabService Contract` WHERE name = %s FOR UPDATE", (doc.service_contract,))
	doc.reload()
	if doc.status != "Pending Down Payment" or not doc.down_payment_expires_at or get_datetime(doc.down_payment_expires_at) < local_now():
		frappe.throw(_("The down payment proposal is no longer valid."))
	prev_sched = _serialize_schedule(doc.amortization_schedule)
	doc._capture_and_build_proposal(evaluation_date=eval_dt)
	dle_names = [r.debt_ledger_entry for r in (doc.settled_debts or []) if r.debt_ledger_entry]
	if dle_names and doc.down_payment_expires_at:
		reserve_dles_for_refinancing(dle_names, doc.name, doc.down_payment_expires_at)
	_append_revision(
		doc,
		revision_type="Proposal Revalidation",
		effective_date=eval_dt,
		previous_schedule_json=prev_sched,
		resulting_schedule_json=_serialize_schedule(doc.amortization_schedule),
		reason=_("Proposal revalidated against current balances and accrued interest"),
	)
	doc.flags._internal_refinancing_update = True
	doc.flags.ignore_validate_update_after_submit = True
	with authorize_refinancing_formalization(doc, revalidate=True):
		doc.save(ignore_permissions=True)
	return {
		"debt_refinancing": doc.name,
		"status": doc.status,
		"current_total_debt": doc.current_total_debt,
		"projected_surcharges_total": doc.projected_surcharges_total,
		"new_financed_debt": doc.new_financed_debt,
	}


@frappe.whitelist(methods=["GET", "POST"])
def get_eligible_obligations_for_refinancing(
	service_contract: str,
	include_late_surcharges: int | str = 1,
	evaluation_date: str | None = None,
) -> dict:
	"""Return eligible pending obligations (excluding Reconnection Fee and reserved DLEs) plus projected surcharges."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	frappe.has_permission("Service Contract", "read", doc=service_contract, throw=True)
	frappe.has_permission("Debt Refinancing", "read", throw=True)

	expire_overdue_proposals(service_contract)
	eval_dt = getdate(evaluation_date or local_today())
	quantum, _prec = get_currency_quantum()

	fields = ("name", "entry_type", "billing_period", "due_date", "amount", "outstanding_amount", "reference_doctype", "reference_name")
	dles = [
		frappe._dict({field: row[field] for field in fields})
		for row in get_collectible_obligations(service_contract) if row.entry_type != "Reconnection Fee"
	]

	by_debt = {row.name: row for row in dles}
	surcharges = []
	if cint(include_late_surcharges):
		sources = _surcharge_sources_for_debts(by_debt, quantum)
		quotes = project_monthly_bill_late_surcharges_batch(sources, eval_dt)
		for source in sources:
			for part in quotes.get(source, []):
				surcharges.append({**part, "amount": float(to_decimal(part["amount"], quantum))})

	active_ref = frappe.db.get_value(
		"Debt Refinancing",
		{"service_contract": service_contract, "docstatus": 1, "status": "Active"},
		["name", "unissued_principal", "interest_modality", "annual_interest_rate"],
		as_dict=True,
	)

	return {
		"service_contract": service_contract,
		"obligations": dles,
		"projected_surcharges": surcharges,
		"total_obligations": float(sum((to_decimal(d.outstanding_amount, quantum) for d in dles), Decimal("0"))),
		"total_projected_surcharges": float(sum((to_decimal(s["amount"], quantum) for s in surcharges), Decimal("0"))),
		"active_refinancing": active_ref,
	}


@frappe.whitelist(methods=["GET", "POST"])
def get_current_debt(contract_id: str) -> float:
	"""Return the current refinancable outstanding balance for the given contract."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	frappe.has_permission("Service Contract", "read", doc=contract_id, throw=True)
	return get_contract_balance(contract_id)


def get_contract_balance(contract_id: str) -> float:
	"""Query the ledger and return total refinancable outstanding balance (excluding Reconnection Fee)."""
	balance = frappe.db.sql(
		"""
		SELECT COALESCE(SUM(outstanding_amount), 0)
		FROM `tabDebt Ledger Entry`
		WHERE service_contract = %s
		  AND outstanding_amount > 0
		  AND entry_type != 'Reconnection Fee'
		  AND docstatus != 2
		""",
		(contract_id,),
	)
	return flt(balance[0][0]) if balance else 0.0


def _evaluate_contract_refinancings_gate(service_contract: str, quantum: Decimal, *, lock: bool) -> tuple[str, list[str]]:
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
	refinancings = frappe.db.sql(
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
	dles = frappe.db.sql(
		f"""
		SELECT name, docstatus, status, entry_type, amount, outstanding_amount, reference_doctype, reference_name
		FROM `tabDebt Ledger Entry`
		WHERE service_contract = %s
		  AND reference_doctype = 'Debt Refinancing'
		ORDER BY name ASC
		{for_update}
		""",
		(service_contract,),
		as_dict=True,
	)

	reasons: list[str] = []
	indeterminate = False

	dle_by_ref: dict[str, list[dict]] = {}
	for dle in dles:
		if dle.reference_name and cint(dle.docstatus) != 2:
			dle_by_ref.setdefault(dle.reference_name, []).append(dle)

	for ref in refinancings:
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

		down_amt = to_decimal(ref.down_payment, quantum)
		financed_amt = to_decimal(ref.new_financed_debt, quantum)
		expected_total = down_amt + financed_amt
		actual_total = sum((to_decimal(d.amount, quantum) for d in linked_dles), Decimal("0").quantize(quantum))

		if not linked_dles or actual_total != expected_total:
			indeterminate = True
			reasons.append(
				_("Debt Refinancing {0} ledger entries ({1}) do not match agreement total ({2}).").format(
					ref.name, actual_total, expected_total
				)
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
		return "passed", []
	return ("indeterminate" if indeterminate else "impediment"), reasons


def evaluate_closure_gate_refinancings(
	contract_doc,
	method=None,
	*,
	seal,
	contract,
	closing_dt,
	quantum,
	lock: bool = False,
) -> None:
	"""Closure Gate (refinancings): verify zero active, pending, or unsettled refinancings."""
	status, reasons = _evaluate_contract_refinancings_gate(contract.name, quantum, lock=lock)
	seal.record(
		"refinancings",
		ok=(status == "passed"),
		reason="; ".join(reasons),
		summary={"status": status, "reasons": reasons, "details": {}},
	)


def on_contract_service_termination_validation(
	cs_doc,
	method=None,
	*,
	seal,
	contract,
	was_suspended: bool,
	was_active_metered: bool,
	eff_date,
	clean_reason: str,
	final_reading=None,
) -> None:
	"""Fail-closed reaction on Contract Service termination: verify suspended-service refinancings are resolved."""
	if not was_suspended:
		seal.record("Debt Refinancing", ok=True)
		return

	quantum, _prec = get_currency_quantum()
	status, _reasons = _evaluate_contract_refinancings_gate(contract.name, quantum, lock=True)
	if status != "passed":
		seal.record(
			"Debt Refinancing",
			ok=False,
			reason=_("Settlement must be verified before a suspended service can be terminated."),
		)
		return
	seal.record("Debt Refinancing", ok=True)


def get_active_refinancing_aging_summary(
	service_contract: str | None = None,
) -> tuple[dict[str, Decimal], dict[str, set[str]]]:
	"""Batch-read Active / Pending Down Payment refinancing unissued principal and statuses by contract."""
	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)
	filters = {"docstatus": 1, "status": ["in", ["Active", "Pending Down Payment"]]}
	if service_contract:
		filters["service_contract"] = service_contract
	active_refs = frappe.get_all(
		"Debt Refinancing",
		filters=filters,
		fields=["service_contract", "status", "unissued_principal"],
	)
	unissued_by_contract: dict[str, Decimal] = {}
	ref_status_by_contract: dict[str, set[str]] = {}
	for r in active_refs:
		ref_status_by_contract.setdefault(r.service_contract, set()).add(r.status)
		if r.status == "Active":
			unissued_by_contract[r.service_contract] = (
				unissued_by_contract.get(r.service_contract, zero)
				+ to_decimal(r.unissued_principal, quantum)
			).quantize(quantum)
	return unissued_by_contract, ref_status_by_contract


def get_contract_refinancing_statement_summary(contract_name: str, as_of, quantum: Decimal) -> dict:
	"""Batch-compute statement rows and interest/principal projections for a contract's Debt Refinancings."""
	zero = Decimal("0").quantize(quantum)
	now = local_now()
	refs = frappe.get_all(
		"Debt Refinancing",
		filters={"service_contract": contract_name, "docstatus": 1},
		fields=[
			"name",
			"creation",
			"posting_date",
			"status",
			"current_total_debt",
			"down_payment",
			"down_payment_receipt",
			"down_payment_expires_at",
			"new_financed_debt",
			"unissued_principal",
			"unissued_non_capitalized_interest",
			"interest_modality",
			"annual_interest_rate",
			"last_interest_accrual_date",
			"last_capital_change_date",
			"start_payment_date",
			"is_restructuring",
			"previous_refinancing",
		],
	)
	active_names = [r.name for r in refs if r.status == "Active"]
	sched_by_parent: dict[str, list] = {n: [] for n in active_names}
	if active_names:
		sched_rows = frappe.get_all(
			"Amortization Schedule Item",
			filters={"parenttype": "Debt Refinancing", "parent": ["in", active_names]},
			fields=[
				"parent",
				"idx",
				"installment_number",
				"status",
				"due_date",
				"scheduled_generation_date",
				"period_start_date",
				"principal_amount",
				"interest_amount",
			],
			order_by="parent asc, idx asc",
		)
		for row in sched_rows:
			sched_by_parent.setdefault(row.parent, []).append(row)

	statement_entries: list[dict] = []
	unissued_principal_total = zero
	accrued_interest_total = zero
	future_interest_total = zero
	pending_down_payment_total = zero

	for ref in refs:
		if ref.status == "Pending Down Payment":
			if ref.down_payment_expires_at and get_datetime(ref.down_payment_expires_at) >= now:
				pending_down_payment_total = (
					pending_down_payment_total + to_decimal(ref.down_payment, quantum)
				).quantize(quantum)
			continue
		if ref.status in ("Expired", "Cancelled"):
			continue
		credit_amt = (
			to_decimal(ref.new_financed_debt, quantum)
			if ref.down_payment_receipt
			else to_decimal(ref.current_total_debt, quantum)
		)
		if credit_amt >= quantum:
			statement_entries.append(
				{
					"ref": ref,
					"credit_amt": credit_amt,
				}
			)
		if ref.status == "Active":
			ref_proxy = frappe._dict(ref)
			ref_proxy.amortization_schedule = sched_by_parent.get(ref.name, [])
			unissued_principal_total = (
				unissued_principal_total + to_decimal(ref.unissued_principal, quantum)
			).quantize(quantum)
			accrued_now = compute_proportional_accrued_interest(ref_proxy, as_of, quantum)
			accrued_interest_total = (
				accrued_interest_total
				+ accrued_now
				+ to_decimal(ref.unissued_non_capitalized_interest, quantum)
			).quantize(quantum)
			sched_future_int = sum(
				(
					to_decimal(r.interest_amount, quantum)
					for r in ref_proxy.amortization_schedule
					if r.status == "Pending Generation"
				),
				zero,
			).quantize(quantum)
			future_interest_total = (future_interest_total + max(zero, sched_future_int - accrued_now)).quantize(quantum)

	return {
		"statement_entries": statement_entries,
		"unissued_principal_total": unissued_principal_total,
		"accrued_interest_total": accrued_interest_total,
		"future_interest_total": future_interest_total,
		"pending_down_payment_total": pending_down_payment_total,
	}


def get_active_refinancing_totals() -> dict:
	"""Return active agreement count and principal under the viewer's permissions."""
	doctype = "Debt Refinancing"
	if not can_read_fields(doctype, ("docstatus", "status")):
		return {}
	principal_fields = ("unissued_principal", "issued_principal_pending")
	can_read_principal = can_read_fields(doctype, principal_fields)
	fields = ["name", *principal_fields] if can_read_principal else ["name"]
	scope = frappe.get_list(
		doctype, fields=fields, filters={"docstatus": 1, "status": "Active"}, order_by=None, run=False,
	).as_("active")
	query = frappe.qb.from_(scope).select(Count(scope.name).as_("active_refinancings"))
	if can_read_principal:
		query = query.select((
			Coalesce(Sum(scope.unissued_principal), 0) + Coalesce(Sum(scope.issued_principal_pending), 0)
		).as_("refinanced_principal"))
	return query.run(as_dict=True)[0]


def get_receipt_refinancing(contract, purpose, fields, *, for_update=False):
	"""Resolve the uniquely available agreement for the receipt's operation."""
	status = {"down_payment": "Pending Down Payment", "active": "Active"}[purpose]
	filters = {"service_contract": contract, "docstatus": 1, "status": status}
	if status == "Pending Down Payment":
		filters["down_payment_expires_at"] = [">=", local_now()]
	agreements = frappe.get_all("Debt Refinancing", filters=filters, fields=fields, limit=2)
	if len(agreements) > 1:
		frappe.throw(
			_("Service Contract {0} has multiple refinancing agreements in status {1}.").format(contract, _(status))
		)
	if not agreements:
		return None
	if for_update:
		return frappe.db.get_value(
			"Debt Refinancing", {**filters, "name": agreements[0].name}, fields,
			as_dict=True, for_update=True,
		)
	return agreements[0]


def on_regularization_dependency_validation(
	doc,
	method=None,
	*,
	seal=None,
	check_mode: str = "bill_replacement",
	debt_names=(),
	monthly_bill: str | None = None,
	lock: bool = False,
) -> None:
	"""Owner dependency gate for Billing Regularization bill replacement and reversal."""
	message = regularization_blocker(debt_names, monthly_bill, check_mode=check_mode, lock=lock)
	seal.record("Debt Refinancing", ok=not message, reason=message or "")


def regularization_blocker(debt_names, monthly_bill, *, check_mode="bill_replacement", lock=False):
	names = tuple(sorted({str(d).strip() for d in (debt_names or ()) if d and str(d).strip()}))
	if not names:
		return None
	lock_clause = " LOCK IN SHARE MODE" if lock else ""
	rows = frappe.db.sql(
		f"""
		SELECT DISTINCT agreement.name, agreement.status
		FROM `tabRefinancing Settled Debt` item
		JOIN `tabDebt Refinancing` agreement ON agreement.name = item.parent
		WHERE item.debt_ledger_entry IN %(debts)s AND agreement.docstatus = 1
		ORDER BY agreement.name{lock_clause}
		""",
		{"debts": names},
		as_dict=True,
	)
	if check_mode == "bill_replacement" and rows:
		msg = _("Monthly Bill {0} has refinancing or operational dependencies.").format(
			monthly_bill or names[0]
		)
		return msg
	if check_mode == "reversal" and any(item.status != "Pending Down Payment" for item in rows):
		msg = _("A formalized refinancing prevents reversal of this regularization.")
		return msg
	return None



def assert_emitted_installments_covered(
	refinancing_name: str,
	selected_payments: dict[str, Decimal],
	operation_label: str,
	quantum: Decimal,
) -> None:
	"""Owner check ensuring any emitted pending Refinancing Installment is covered before extraordinary operations."""
	zero = Decimal("0").quantize(quantum)
	pending_emitted = frappe.get_all(
		"Debt Ledger Entry",
		filters={
			"reference_doctype": "Debt Refinancing",
			"reference_name": refinancing_name,
			"entry_type": "Refinancing Installment",
			"outstanding_amount": [">", 0],
			"docstatus": ["!=", 2],
		},
		fields=["name", "outstanding_amount"],
	)
	unpaid = next(
		(
			row
			for row in pending_emitted
			if selected_payments.get(row.name, zero) < to_decimal(row.outstanding_amount, quantum)
		),
		None,
	)
	if unpaid:
		frappe.throw(
			_("Settle pending emitted Refinancing Installment ({0}) before executing '{1}' on {2}.").format(
				unpaid.name, operation_label, refinancing_name
			)
		)


def quote_early_full_settlement(ref_doc, payment_date, quantum: Decimal) -> dict:
	"""Owner calculation of Early Full Settlement payoff breakdown."""
	zero = Decimal("0").quantize(quantum)
	pending = sorted(
		(row for row in (ref_doc.amortization_schedule or []) if row.status == "Pending Generation"),
		key=lambda row: cint(row.installment_number),
	)
	ordinary_interest = compute_proportional_accrued_interest(ref_doc, payment_date, quantum)
	principal = to_decimal(ref_doc.unissued_principal, quantum)
	non_capitalized = to_decimal(ref_doc.unissued_non_capitalized_interest, quantum)
	total_settle = (principal + ordinary_interest + non_capitalized).quantize(quantum)
	return {
		"unissued_principal": float(principal),
		"accrued_interest": float(ordinary_interest),
		"non_capitalized_interest": float(non_capitalized),
		"excluded_future_interest": float(
			max(sum((to_decimal(row.interest_amount, quantum) for row in pending), zero) - ordinary_interest, zero)
		),
		"unissued_total": float(total_settle),
		"unissued_total_decimal": total_settle,
	}


def get_receipt_active_refinancing_context(
	active_ref: dict | None,
	debts: list[dict],
	payment_date,
	quantum: Decimal,
) -> dict:
	"""Owner read-only projection of future installments and settlement payoff for Payment Receipt context."""
	result = {
		"future_installments": [],
		"refinancing_installment_debts": [],
		"settlement_quote": None,
	}
	if not active_ref:
		return result
	agreement = frappe.get_doc("Debt Refinancing", active_ref.name)
	active_ref["reserved_by_restructuring"] = agreement.reserved_by_restructuring
	if agreement.reserved_by_restructuring:
		return result
	pay_dt = getdate(payment_date or local_today())
	pending = sorted(
		(row for row in (agreement.amortization_schedule or []) if row.status == "Pending Generation"),
		key=lambda row: cint(row.installment_number),
	)
	if not pending:
		return result
	quote = quote_early_installments(agreement, [row.installment_number for row in pending], pay_dt, quantum)
	for item in quote:
		row = item["row"]
		result["future_installments"].append(
			{
				"installment_number": row.installment_number,
				"scheduled_date": row.scheduled_generation_date,
				"due_date": row.due_date,
				"principal": float(item["principal"]),
				"interest": float(item["ordinary_interest"] + item["non_capitalized"]),
				"amount": float(item["amount"]),
			}
		)
	emitted = set(
		frappe.get_all(
			"Debt Ledger Entry",
			filters={
				"reference_doctype": "Debt Refinancing",
				"reference_name": active_ref.name,
				"entry_type": "Refinancing Installment",
				"docstatus": ["!=", 2],
				"outstanding_amount": [">", 0],
			},
			pluck="name",
		)
	)
	result["refinancing_installment_debts"] = [row for row in debts if row.get("debt_id") in emitted]
	sq = quote_early_full_settlement(agreement, pay_dt, quantum)
	sq.pop("unissued_total_decimal", None)
	result["settlement_quote"] = sq
	return result

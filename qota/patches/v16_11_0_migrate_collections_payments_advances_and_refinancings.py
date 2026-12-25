"""Reconcile historical receipts, obligations, available advances, and refinancing."""

import json
from collections import defaultdict
from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import cint, getdate

from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import record_advance_credit
from qota.common.dates import format_period_mm_yyyy
from qota.common.money import to_decimal
from qota.patches.v16_11_0_advance_release import release_proven_misapplications
from qota.patches.v16_11_0_legacy_history import get_source_context, pending, require

_METHODS = {"Cash", "Bank Transfer", "Bank Deposit", "Card", "Check"}


def execute():
	if not pending():
		return
	quantum, _precision = get_currency_quantum()
	# A completed historical identity can coexist with still-linked legacy items.
	# Only the recorded misapplication is evidence for a new release.
	release_proven_misapplications()
	normalize_receipts_and_obligations(quantum)
	migrate_historical_advances(quantum)
	_migrate_historical_refinancings(quantum)
	_normalize_missing_dle_billing_periods()


def normalize_receipts_and_obligations(quantum):
	debts = {
		d.name: d
		for d in frappe.db.sql(
			"""
			SELECT name, service_contract, entry_type, amount, paid_amount, outstanding_amount,
			       refinance.refinanced_amount, advance_applied_amount, creation, docstatus,
			       reference_doctype, reference_name
			FROM `tabDebt Ledger Entry` refinance
			WHERE docstatus <> 2
			""",
			as_dict=True,
		)
	}
	for debt in debts.values():
		for field in (
			"amount",
			"paid_amount",
			"outstanding_amount",
			"refinanced_amount",
			"advance_applied_amount",
		):
			debt[field] = to_decimal(debt[field], quantum)

	receipts = {
		r.name: r
		for r in frappe.db.sql(
			"""
			SELECT name, service_contract, docstatus, payment_date, creation, mode_of_payment, total_to_pay, unallocated_amount, status
			FROM `tabPayment Receipt`
			ORDER BY name
			""",
			as_dict=True,
		)
	}

	cutoff = get_source_context()["receipt_cutoff"]
	frappe.defaults.set_global_default("qota_historical_receipt_cutoff", cutoff)
	restricted = defaultdict(Decimal)
	facts = defaultdict(list)
	refinanced = defaultdict(Decimal)
	for row in frappe.db.sql(
		"""
		SELECT s.debt_ledger_entry, s.settled_amount, r.service_contract
		FROM `tabRefinancing Settled Debt` s
		JOIN `tabDebt Refinancing` r ON r.name = s.parent AND r.docstatus = 1
		""",
		as_dict=True,
	):
		debt = debts.get(row.debt_ledger_entry)
		require(
			debt and debt.service_contract == row.service_contract and row.settled_amount > 0,
			"Incompatible refinancing settlement detected.",
		)
		refinanced[debt.name] += to_decimal(row.settled_amount, quantum)

	advances, cash = defaultdict(Decimal), defaultdict(Decimal)
	totals, remaining, applied, prepaid = (defaultdict(Decimal) for _ in range(4))
	items = frappe.db.sql(
		"""
		SELECT i.name, i.parent, i.amount,
		       COALESCE(a.amount, i.balance) AS balance, i.debt_ledger_entry, i.payment_concept
		FROM `tabPayment Receipt Item` i
		JOIN `tabPayment Receipt` r ON r.name = i.parent
		LEFT JOIN `tabAdvance Ledger Entry` a ON a.origin_item = i.name
		     AND a.origin_payment_receipt = r.name AND a.entry_kind = 'Credit' AND a.is_reversed = 0
		WHERE i.parenttype = 'Payment Receipt' AND i.parentfield = 'payment_items' AND r.docstatus = 1
		ORDER BY i.parent, i.idx, i.name
		""",
		as_dict=True,
	)
	item_updates, debt_updates, source_updates = {}, {}, defaultdict(dict)
	for row in items:
		receipt = receipts[row.parent]
		row.amount = to_decimal(row.amount, quantum)
		row.balance = to_decimal(row.balance, quantum)
		require(
			receipt.payment_date and 0 <= row.balance <= row.amount,
			f"Inconsistent historical receipt item {row.name}.",
		)
		totals[row.parent] += row.amount
		remaining[row.parent] += row.balance
		if not row.debt_ledger_entry:
			require(row.amount == row.balance, f"Receipt application {row.name} has no obligation.")
			continue
		debt = debts.get(row.debt_ledger_entry)
		require(
			debt and debt.service_contract == receipt.service_contract,
			f"Receipt item {row.name} links to an incompatible obligation.",
		)
		# An advance already applied in the legacy schema is represented by the original receipt item.
		# Require both recorded dates to precede issuance; effective-only backdating is insufficient.
		was_advance = (
			debt.entry_type == "Monthly Fee"
			and receipt.payment_date < debt.creation
			and receipt.creation < debt.creation
		)
		require(
			not row.balance or (was_advance and row.balance < row.amount),
			f"Receipt item {row.name} links to an incompatible obligation.",
		)
		settled_amount = row.amount - row.balance
		is_card = receipt.mode_of_payment in ("Card", "Credit Card")
		if is_card:
			restricted[debt.name] += settled_amount
		if settled_amount:
			facts[debt.name].append(
				{
					"date": str(getdate(debt.creation if was_advance else receipt.payment_date)),
					"amount": str(settled_amount),
					"kind": "advance" if was_advance else "paid",
					"trigger_doctype": "Payment Receipt",
					"trigger_name": receipt.name,
				}
			)
		if was_advance:
			advances[debt.name] += settled_amount
			prepaid[row.parent] += settled_amount
		else:
			cash[debt.name] += settled_amount
		applied[row.parent] += settled_amount
		item_updates[row.name] = {
			"restricted_settled_portion": settled_amount if is_card else 0,
			"cash_portion": 0 if was_advance else settled_amount,
			"advance_portion": settled_amount if was_advance else 0,
		}

	# Read each source family once. Replaying submit would recreate the obligations.
	sources = {}
	for doctype in {d.reference_doctype for d in debts.values()}:
		require(
			doctype
			in (
				"Monthly Bill",
				"Connection Bill",
				"Service Fine",
				"Service Reconnection",
				"Debt Refinancing",
			),
			"Unsupported historical obligation source.",
		)
		fields = ["name", "docstatus", "service_contract"]
		if doctype in ("Monthly Bill", "Connection Bill", "Service Fine"):
			fields.append("grand_total" if doctype == "Monthly Bill" else "amount")
		sources[doctype] = {r.name: r for r in frappe.get_all(doctype, fields=fields)}
	for debt in debts.values():
		collected, advanced, settled = cash[debt.name], advances[debt.name], refinanced[debt.name]
		require(
			debt.amount == collected + advanced + settled + debt.outstanding_amount
			and debt.paid_amount + (debt.refinanced_amount or 0) + (debt.advance_applied_amount or 0)
			== collected + advanced + settled,
			f"Unexplained settlement on obligation {debt.name}.",
		)
		source = sources[debt.reference_doctype].get(debt.reference_name)
		require(
			source and source.docstatus == 1 and source.service_contract == debt.service_contract,
			f"Incompatible obligation source on {debt.name}.",
		)
		status = (
			"Paid"
			if debt.outstanding_amount == 0
			else "Unpaid"
			if debt.outstanding_amount == debt.amount
			else "Partially Paid"
		)
		debt_updates[debt.name] = {
			"paid_amount": collected,
			"restricted_settled_amount": restricted[debt.name],
			"settlement_facts_json": json.dumps(facts[debt.name]) if facts[debt.name] else None,
			"advance_applied_amount": advanced,
			"refinanced_amount": settled,
			"status": status,
		}
		if debt.reference_doctype in ("Monthly Bill", "Connection Bill", "Service Fine"):
			field = "grand_total" if debt.reference_doctype == "Monthly Bill" else "amount"
			require(
				to_decimal(source[field], quantum) == debt.amount,
				f"Obligation amount disagrees with source on {debt.name}.",
			)
			source_updates[debt.reference_doctype][debt.reference_name] = {"status": status}

	for doctype, changes in (
		("Payment Receipt Item", item_updates),
		("Debt Ledger Entry", debt_updates),
		*source_updates.items(),
	):
		if changes:
			frappe.db.bulk_update(doctype, changes, update_modified=False)

	for row in receipts.values():
		method = "Card" if row.mode_of_payment == "Credit Card" else row.mode_of_payment
		fields = {"registered_at": row.creation}
		if row.docstatus == 0:
			if method:
				require(method in _METHODS, f"Unsupported historical tender on draft receipt {row.name}.")
				fields["mode_of_payment"] = method
			fields["status"] = "Draft"
		else:
			require(method in _METHODS, f"Unsupported historical tender on {row.name}.")
			require(
				row.payment_date and (row.docstatus == 2 or row.status == "Paid"),
				f"Unverified historical receipt state on {row.name}.",
			)
			fields["mode_of_payment"] = method
			# The cutover attests the observed document state, never bank clearance
			# or an inferred historical submission timestamp.
			fields.update(
				is_historical_migrated=1,
				legacy_mode_of_payment=row.mode_of_payment,
				receipt_operation_type="Collection",
				legacy_origin_evidence=json.dumps(
					{
						"receipt": row.name,
						"contract": row.service_contract,
						"mode": row.mode_of_payment,
						"docstatus": row.docstatus,
						"status": row.status,
						"cutoff": cutoff,
						"formalized_at": cutoff if row.docstatus == 1 else None,
						"amount": str(to_decimal(row.total_to_pay, quantum)),
						"unallocated_at_source": str(row.unallocated_amount),
					}
				),
				card_amount=row.total_to_pay if method == "Card" else 0,
				cash_portion_total=row.total_to_pay if method == "Cash" else 0,
				non_cash_portion_total=row.total_to_pay if method != "Cash" else 0,
				net_cash_retained=row.total_to_pay if method == "Cash" else 0,
			)
			if row.docstatus == 1:
				row.total_to_pay = to_decimal(row.total_to_pay, quantum)
				require(
					row.total_to_pay == totals[row.name],
					f"Receipt total disagrees with its items on {row.name}.",
				)
				fields.update(
					status="Paid",
					unallocated_amount=remaining[row.name],
					new_advance_total=remaining[row.name] + prepaid[row.name],
					advance_deposit_amount=remaining[row.name] + prepaid[row.name],
					total_settled=applied[row.name] - prepaid[row.name],
					selected_obligations_total=applied[row.name] - prepaid[row.name],
				)
			elif row.docstatus == 2:
				fields["status"] = "Cancelled"
		frappe.db.set_value("Payment Receipt", row.name, fields, update_modified=False)


def migrate_historical_advances(quantum: Decimal, *, released_only: bool = False) -> tuple[int, Decimal]:
	"""Migrate submitted Payment Receipt Items with balance > 0 into Advance Ledger Entry lots idempotently."""
	zero = Decimal("0").quantize(quantum)
	if not frappe.db.exists("DocType", "Advance Ledger Entry"):
		return 0, zero

	items = frappe.db.sql(
		"""
		SELECT pri.name AS item_name, pri.parent AS receipt_name, pri.billing_period,
		       pri.amount, pri.balance, pri.payment_concept, pri.debt_ledger_entry, pri.advance_portion,
		       pr.service_contract, pr.payment_date, pr.creation, pr.owner, pr.mode_of_payment
		FROM `tabPayment Receipt Item` pri
		INNER JOIN `tabPayment Receipt` pr ON pr.name = pri.parent
		WHERE pr.docstatus = 1
		  AND pri.parenttype = 'Payment Receipt'
		  AND pri.parentfield = 'payment_items'
		  AND pri.balance > 0
		  AND (%s = 0 OR pri.legacy_advance_release_from IS NOT NULL)
		ORDER BY pr.service_contract ASC, pr.payment_date ASC, pr.name ASC, pri.idx ASC, pri.name ASC
		""",
		(int(released_only),),
		as_dict=True,
	)
	migrated_count = 0
	migrated_total = zero

	for item in items:
		bal = to_decimal(item.balance, quantum)
		if bal < quantum:
			continue
		already_applied = to_decimal(item.advance_portion, quantum) if item.debt_ledger_entry else 0
		if item.payment_concept != "Monthly Fee" or bal + already_applied != to_decimal(item.amount, quantum):
			frappe.throw(
				_(
					"Historical receipt item {0} has an advance that requires individual reconciliation."
				).format(item.item_name),
				frappe.modules.patch_handler.PatchError,
			)

		existing = frappe.db.get_value(
			"Advance Ledger Entry",
			{"origin_item": item.item_name, "entry_kind": "Credit", "is_reversed": 0},
			["origin_payment_receipt", "service_contract", "remaining_amount"],
			as_dict=True,
		)
		if existing:
			require(
				existing.origin_payment_receipt == item.receipt_name
				and existing.service_contract == item.service_contract
				and to_decimal(existing.remaining_amount, quantum) == bal,
				f"Conflicting advance origin on receipt item {item.item_name}.",
			)
			frappe.db.set_value("Payment Receipt Item", item.item_name, "balance", 0, update_modified=False)
			continue

		require(
			item.payment_date and item.billing_period,
			f"Available advance {item.item_name} lacks date or period.",
		)
		record_advance_credit(
			item.service_contract,
			bal,
			movement_type="Receipt Deposit",
			reference_doctype="Payment Receipt",
			reference_name=item.receipt_name,
			estimated_periods=[item.billing_period],
			origin_item=item.item_name,
			cash_refund_prohibited=item.mode_of_payment == "Card",
			posting_datetime=item.payment_date,
			actor_user=item.owner,
			reason="Available monthly advance carried forward from historical receipt.",
		)
		frappe.db.set_value("Payment Receipt Item", item.item_name, "balance", 0, update_modified=False)
		migrated_count += 1
		migrated_total = (migrated_total + bal).quantize(quantum)

	return migrated_count, migrated_total


def _store_changed_migration_values(doctype: str, name: str, values: dict) -> bool:
	current = frappe.db.get_value(doctype, name, list(values), as_dict=True)
	changes = {field: value for field, value in values.items() if current[field] != value}
	if changes:
		frappe.db.set_value(doctype, name, changes, update_modified=False)
	return bool(changes)


def _migrate_historical_refinancings(quantum: Decimal) -> dict:
	"""Migrate legacy Debt Refinancing records idempotently."""
	zero = Decimal("0").quantize(quantum)
	stats = {
		"refinancings_migrated": 0,
		"schedule_rows_linked": 0,
		"settled_dles_reclassified": 0,
		"audit_warnings": [],
	}

	for cancelled_name in frappe.get_all(
		"Debt Refinancing",
		filters={"docstatus": 2, "status": ["!=", "Cancelled"]},
		pluck="name",
	):
		frappe.db.set_value("Debt Refinancing", cancelled_name, "status", "Cancelled", update_modified=False)

	refs = frappe.get_all(
		"Debt Refinancing",
		filters={"docstatus": 1, "captured_at": ["is", "not set"]},
		fields=[
			"name",
			"service_contract",
			"posting_date",
			"start_payment_date",
			"current_total_debt",
			"down_payment",
			"new_financed_debt",
			"status",
			"interest_modality",
		],
		order_by="creation asc, name asc",
	)

	for ref in refs:
		changed = False
		modality = ref.interest_modality or "No Interest"
		start_dt = getdate(ref.start_payment_date or ref.posting_date)
		anchor_day = start_dt.day

		settled_rows = frappe.get_all(
			"Refinancing Settled Debt",
			filters={"parent": ref.name, "parenttype": "Debt Refinancing"},
			fields=["name", "settled_amount", "captured_outstanding_amount", "refinanced_portion"],
		)
		require(
			sum((to_decimal(r.settled_amount, quantum) for r in settled_rows), zero)
			== to_decimal(ref.current_total_debt, quantum),
			"Incomplete historical refinancing composition.",
		)
		for sdebt in settled_rows:
			settled_amt = to_decimal(sdebt.settled_amount, quantum)
			updates = {"docstatus": 1, "principal_portion": settled_amt}
			if to_decimal(sdebt.captured_outstanding_amount, quantum) == zero and settled_amt > zero:
				updates["captured_outstanding_amount"] = float(settled_amt)
			if to_decimal(sdebt.refinanced_portion, quantum) == zero and settled_amt > zero:
				updates["refinanced_portion"] = float(settled_amt)
			if updates:
				frappe.db.set_value("Refinancing Settled Debt", sdebt.name, updates, update_modified=False)
				changed = True

		sched_rows = frappe.get_all(
			"Amortization Schedule Item",
			filters={"parent": ref.name, "parenttype": "Debt Refinancing"},
			fields=[
				"name",
				"idx",
				"installment_number",
				"due_date",
				"scheduled_generation_date",
				"amount",
				"installment_amount",
				"principal_amount",
				"debt_ledger_entry",
				"status",
			],
			order_by="idx asc",
		)
		emitted_dles = frappe.get_all(
			"Debt Ledger Entry",
			filters={
				"reference_doctype": "Debt Refinancing",
				"reference_name": ref.name,
				"docstatus": ["!=", 2],
			},
			fields=[
				"name",
				"entry_type",
				"billing_period",
				"due_date",
				"amount",
				"paid_amount",
				"advance_applied_amount",
				"outstanding_amount",
				"status",
				"refinancing_installment_id",
				"principal_component",
			],
			order_by="due_date asc, creation asc, name asc",
		)

		down_payment_dles = [d for d in emitted_dles if d.entry_type == "Refinancing Down Payment"]
		down_payment_paid = zero
		for dp_dle in down_payment_dles:
			dp_amt = to_decimal(dp_dle.amount, quantum)
			dp_out = to_decimal(dp_dle.outstanding_amount, quantum)
			down_payment_paid = (down_payment_paid + max(zero, dp_amt - dp_out)).quantize(quantum)
			if to_decimal(dp_dle.principal_component, quantum) == zero and dp_amt > zero:
				frappe.db.set_value(
					"Debt Ledger Entry",
					dp_dle.name,
					{"principal_component": float(dp_amt), "interest_component": 0.0},
					update_modified=False,
				)

		installment_dles = [d for d in emitted_dles if d.entry_type == "Refinancing Installment"]
		used_dles: set[str] = {r.debt_ledger_entry for r in sched_rows if r.debt_ledger_entry}

		unissued_p = zero
		issued_p_pending = zero
		total_p_paid = zero

		for idx_pos, srow in enumerate(sched_rows, start=1):
			inst_num = cint(srow.installment_number) or idx_pos
			inst_amt = to_decimal(srow.installment_amount or srow.amount, quantum)
			linked_dle_name = srow.debt_ledger_entry

			if not linked_dle_name:
				candidates = [
					d
					for d in installment_dles
					if d.name not in used_dles
					and d.due_date
					and srow.due_date
					and getdate(d.due_date) == getdate(srow.due_date)
					and to_decimal(d.amount, quantum) == inst_amt
				]
				if len(candidates) == 1:
					linked_dle_name = candidates[0].name
					used_dles.add(linked_dle_name)
					stats["schedule_rows_linked"] += 1
				elif len(candidates) > 1:
					frappe.throw(
						_(
							"Historical refinancing installment {0} matches more than one issued obligation."
						).format(srow.name),
						frappe.modules.patch_handler.PatchError,
					)

			if linked_dle_name:
				dle_obj = next((d for d in installment_dles if d.name == linked_dle_name), None)
				if dle_obj:
					out = to_decimal(dle_obj.outstanding_amount, quantum)
					settled_p = max(zero, (inst_amt - out).quantize(quantum))
					issued_p_pending = (issued_p_pending + out).quantize(quantum)
					total_p_paid = (total_p_paid + settled_p).quantize(quantum)
					new_row_status = (
						"Paid"
						if out < quantum
						else ("Partially Paid" if settled_p >= quantum else "Pending Payment")
					)
					if not dle_obj.refinancing_installment_id:
						frappe.db.set_value(
							"Debt Ledger Entry",
							dle_obj.name,
							{
								"refinancing_installment_id": srow.name,
								"installment_number": inst_num,
								"scheduled_date": srow.due_date,
								"scheduled_period": dle_obj.billing_period,
								"principal_component": float(inst_amt),
								"interest_component": 0.0,
							},
							update_modified=False,
						)
				else:
					frappe.throw(
						_(
							"Historical refinancing installment {0} links to an invalid issued obligation."
						).format(srow.name),
						frappe.modules.patch_handler.PatchError,
					)
			else:
				unissued_p = (unissued_p + inst_amt).quantize(quantum)
				new_row_status = "Pending Generation"

			row_changed = _store_changed_migration_values(
				"Amortization Schedule Item",
				srow.name,
				{
					"installment_number": inst_num,
					"scheduled_generation_date": srow.scheduled_generation_date or srow.due_date,
					"principal_amount": float(inst_amt),
					"interest_amount": 0.0,
					"non_capitalized_interest_amount": 0.0,
					"installment_amount": float(inst_amt),
					"amount": float(inst_amt),
					"debt_ledger_entry": linked_dle_name,
					"status": new_row_status,
				},
			)
			changed = changed or row_changed

		require(
			used_dles == {d.name for d in installment_dles},
			f"Unmatched issued installments on refinancing {ref.name}.",
		)

		require(
			sum((to_decimal(r.amount, quantum) for r in down_payment_dles), zero)
			== to_decimal(ref.down_payment, quantum)
			and issued_p_pending + unissued_p + total_p_paid == to_decimal(ref.new_financed_debt, quantum)
			and to_decimal(ref.down_payment, quantum) + to_decimal(ref.new_financed_debt, quantum)
			== to_decimal(ref.current_total_debt, quantum),
			"Historical refinancing principal does not reconcile.",
		)
		emitted_total_outstanding = sum(
			(to_decimal(d.outstanding_amount, quantum) for d in emitted_dles), zero
		).quantize(quantum)
		if ref.status in ("Restructured", "Expired", "Cancelled"):
			final_status = ref.status
		elif unissued_p < quantum and emitted_total_outstanding < quantum:
			final_status = "Completed"
		else:
			final_status = "Active"

		agreement_changed = _store_changed_migration_values(
			"Debt Refinancing",
			ref.name,
			{
				"interest_modality": modality,
				"annual_interest_rate": 0.0 if modality == "No Interest" else None,
				"anchor_day": anchor_day,
				"down_payment_paid_amount": float(down_payment_paid),
				"unissued_principal": float(unissued_p),
				"issued_principal_pending": float(issued_p_pending),
				"total_principal_paid": float(total_p_paid),
				"status": final_status,
			},
		)
		stats["refinancings_migrated"] += int(changed or agreement_changed)

	return stats


def _normalize_missing_dle_billing_periods() -> int:
	"""Fill missing MM-YYYY billing_period on historical Debt Ledger Entries from effective date."""
	rows = frappe.db.sql(
		"""
		SELECT name, due_date, creation
		FROM `tabDebt Ledger Entry`
		WHERE COALESCE(billing_period, '') = ''
		  AND docstatus != 2
		""",
		as_dict=True,
	)
	updated = 0
	for row in rows:
		eff_dt = getdate(row.due_date or row.creation)
		period = format_period_mm_yyyy(eff_dt)
		frappe.db.set_value("Debt Ledger Entry", row.name, "billing_period", period, update_modified=False)
		updated += 1
	return updated

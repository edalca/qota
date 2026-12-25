"""Capture and release evidenced legacy monthly advance misapplications."""

from decimal import Decimal

import frappe
from frappe.modules.patch_handler import PatchError

from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.common.money import to_decimal
from qota.patches.v16_11_0_legacy_history import get_source_context, require


def release_proven_misapplications():
	"""
	Release Monthly Fee advances that were applied to a different charge.

	Preserve release provenance on the original receipt item so the successor
	migration step can reapply only the released funds after conversion and
	billing reconciliation.
	"""
	quantum, _ = get_currency_quantum()
	for item, debt, amount in get_source_context().get("advance_releases", []):
		row = frappe.db.get_value(
			"Payment Receipt Item",
			item,
			["debt_ledger_entry", "amount", "balance", "parentfield", "parenttype"],
			as_dict=True,
			for_update=True,
		)
		released = to_decimal(amount, quantum)
		require(
			row
			and row.parentfield == "payment_items"
			and row.parenttype == "Payment Receipt"
			and 0 < released <= to_decimal(row.amount, quantum),
			"Invalid advance release source.",
		)
		if row.debt_ledger_entry:
			require(
				row.debt_ledger_entry == debt
				and to_decimal(row.amount, quantum) - to_decimal(row.balance, quantum) == released,
				"Advance source changed during migration.",
			)
			continue
		require(
			to_decimal(row.balance, quantum) == to_decimal(row.amount, quantum),
			"Published advance release did not restore the lot.",
		)
		frappe.db.set_value(
			"Payment Receipt Item",
			item,
			{
				"legacy_advance_release_from": debt,
				"legacy_advance_released_amount": released,
			},
			update_modified=False,
		)

	rows = frappe.db.sql(
		"""
		SELECT
			item.name AS item_name,
			item.amount AS item_amount,
			item.balance AS item_balance,
			item.billing_period,
			item.legacy_advance_release_from,
			parent.service_contract,
			dle.name AS dle_name,
			dle.amount AS dle_amount,
			dle.paid_amount,
			dle.outstanding_amount,
			dle.advance_applied_amount,
			dle.refinanced_amount,
			dle.waived_amount,
			dle.adjustment_credit_amount,
			dle.is_reserved,
			dle.service_contract AS ledger_contract,
			dle.reference_doctype,
			dle.reference_name
		FROM `tabPayment Receipt Item` item
		INNER JOIN `tabPayment Receipt` parent ON parent.name = item.parent
		INNER JOIN `tabDebt Ledger Entry` dle ON dle.name = item.debt_ledger_entry
		WHERE parent.docstatus = 1
		  AND item.parenttype = 'Payment Receipt'
		  AND item.parentfield = 'payment_items'
		  AND item.payment_concept = 'Monthly Fee'
		  AND dle.entry_type != 'Monthly Fee'
		  AND dle.docstatus != 2
		ORDER BY dle.name, item.name FOR UPDATE
		""",
		as_dict=True,
	)

	if not rows:
		return

	groups = {}
	for row in rows:
		amount, balance = (to_decimal(value, quantum) for value in (row.item_amount, row.item_balance))
		if (
			not 0 <= balance < amount
			or not row.billing_period
			or row.service_contract != row.ledger_contract
			or row.legacy_advance_release_from
		):
			raise PatchError(f"AdvanceEvidenceInvalid: {row.item_name}")
		group = groups.setdefault(row.dle_name, dict(row=row, released=Decimal(0)))
		row.released = amount - balance
		group["released"] += row.released

	for name, group in groups.items():
		row = group["row"]
		paid = to_decimal(row.paid_amount, quantum)
		outstanding = to_decimal(row.outstanding_amount, quantum)
		other_settlement = sum(
			to_decimal(row[field], quantum)
			for field in (
				"advance_applied_amount",
				"refinanced_amount",
				"waived_amount",
				"adjustment_credit_amount",
			)
		)
		if paid < group["released"] or paid + other_settlement + outstanding != to_decimal(
			row.dle_amount, quantum
		):
			raise PatchError(f"AdvanceLedgerMismatch: {name}")
		if row.is_reserved:
			raise PatchError(f"AdvanceWrongObligationReserved: {name}")
		if frappe.db.exists("Refinancing Settled Debt", {"debt_ledger_entry": name}):
			raise PatchError(f"AdvanceAlreadyRefinanced: {name}")
		remaining_paid = paid - group["released"]
		group.update(
			paid=remaining_paid,
			outstanding=outstanding + group["released"],
			settled=remaining_paid + other_settlement,
		)

	for name, group in groups.items():
		row = group["row"]
		status = "Partially Paid" if group["settled"] > 0 else "Unpaid"
		frappe.db.set_value(
			"Debt Ledger Entry",
			name,
			dict(paid_amount=group["paid"], outstanding_amount=group["outstanding"], status=status),
			update_modified=False,
		)
		_reopen_reference_if_paid(row.reference_doctype, row.reference_name)

	for row in rows:
		frappe.db.set_value(
			"Payment Receipt Item",
			row.item_name,
			dict(
				balance=row.item_amount,
				debt_ledger_entry=None,
				legacy_advance_release_from=row.dle_name,
				legacy_advance_released_amount=row.released,
			),
			update_modified=False,
		)

	frappe.logger().info(f"release_monthly_advances_applied_to_other_charges: released {len(rows)} advances")


def _reopen_reference_if_paid(doctype, name):
	"""Return a source document to Unpaid when the wrong advance had marked it Paid."""
	if not doctype or not name or not frappe.db.exists("DocType", doctype):
		return

	meta = frappe.get_meta(doctype)
	status_field = meta.get_field("status")
	if not status_field or "Unpaid" not in (status_field.options or "").split("\n"):
		return
	if frappe.db.get_value(doctype, name, "status") != "Paid":
		return

	frappe.db.set_value(doctype, name, "status", "Unpaid", update_modified=False)

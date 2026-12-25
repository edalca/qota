"""Reapply proven historical monthly advance releases after Collections and Billing migration."""

from collections import defaultdict

import frappe

from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import reapply_historical_released_advances
from qota.common.money import to_decimal
from qota.patches.v16_11_0_legacy_history import pending, require
from qota.patches.v16_11_0_migrate_collections_payments_advances_and_refinancings import (
	migrate_historical_advances,
)


def execute():
	if not pending():
		return
	if not frappe.db.has_column("Payment Receipt Item", "legacy_advance_release_from"):
		return
	if not frappe.db.exists("Payment Receipt Item", {"legacy_advance_release_from": ["is", "set"]}):
		return

	quantum, _ = get_currency_quantum()
	migrate_historical_advances(quantum, released_only=True)
	rows = frappe.db.sql(
		"""
		SELECT a.name, a.service_contract, a.amount,
		       i.name AS item_name, i.billing_period, i.legacy_advance_released_amount AS released,
		       COALESCE((SELECT SUM(d.amount) FROM `tabAdvance Ledger Entry` d
		                 WHERE d.source_credit_entry = a.name AND d.entry_kind = 'Debit'
		                   AND d.movement_type != 'Reversal' AND d.is_reversed = 0), 0) AS consumed
		FROM `tabPayment Receipt Item` i
		JOIN `tabPayment Receipt` r ON r.name = i.parent AND r.docstatus = 1
		JOIN `tabAdvance Ledger Entry` a ON a.origin_item = i.name AND a.origin_payment_receipt = r.name
		     AND a.service_contract = r.service_contract AND a.entry_kind = 'Credit'
		     AND a.movement_type = 'Receipt Deposit' AND a.is_reversed = 0
		WHERE i.legacy_advance_release_from IS NOT NULL
		  AND i.parenttype = 'Payment Receipt' AND i.parentfield = 'payment_items'
		  AND i.payment_concept = 'Monthly Fee' AND a.remaining_amount > 0
		""",
		as_dict=True,
	)
	lots = defaultdict(dict)
	seen = set()
	for row in rows:
		require(row.item_name not in seen, f"AdvanceReleaseOriginAmbiguous: {row.item_name}")
		seen.add(row.item_name)
		released = to_decimal(row.released, quantum)
		require(0 < released <= to_decimal(row.amount, quantum), f"AdvanceReleaseInvalid: {row.item_name}")
		remaining_release = released - to_decimal(row.consumed, quantum)
		if remaining_release >= quantum:
			lots[row.service_contract, row.billing_period][row.name] = remaining_release

	targets = []
	for contract, period in sorted(lots):
		bills = frappe.db.sql(
			"""
			SELECT d.name, d.due_date, d.creation
			FROM `tabDebt Ledger Entry` d
			JOIN `tabMonthly Bill` b ON b.name = d.reference_name AND b.docstatus = 1
			     AND b.service_contract = d.service_contract
			WHERE d.service_contract = %s AND d.billing_period = %s
			  AND d.entry_type = 'Monthly Fee' AND d.reference_doctype = 'Monthly Bill' AND d.docstatus != 2
			""",
			(contract, period),
			as_dict=True,
		)
		require(len(bills) <= 1, f"AdvanceMonthlyTargetAmbiguous: {contract} {period}")
		if bills:
			targets.append((contract, bills[0], lots[contract, period]))

	for _, bill, limits in sorted(
		targets,
		key=lambda row: (
			row[0],
			row[1].due_date is not None,
			row[1].due_date,
			row[1].creation,
			row[1].name,
		),
	):
		reapply_historical_released_advances(bill.name, limits)

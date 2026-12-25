"""Capture legacy schema metadata before Frappe synchronizes DocType definitions."""

import frappe
from frappe.utils import cint, now_datetime

from qota.patches.v16_11_0_legacy_history import (
	STAGE_KEY,
	require,
	set_source_context,
	stage,
)

_SETTINGS = (
	"water_service_label",
	"default_connection_fee",
	"reconnection_fee_item",
	"cycle_start_day",
	"default_currency",
	"max_discounts_per_connection",
	"max_discounts_per_subscriber",
	"contract_discount_selection_priority",
	"benefit_selection_priority",
	"connection_debt_deadline_days",
	"suspension_months_limit",
	"min_debt_for_suspension",
	"grace_period",
	"reading_window_days",
	"separate_cistern_fee",
)

_PRIMARY_SERVICE_DEPENDENT_DOCTYPES = (
	"Service Contract",
	"Service Rate",
	"Connection Bill",
	"Service Suspension",
	"Service Fine",
)


def execute():
	# A completed cutover cannot be repeated under another patch identity.
	previous = frappe.get_all("Patch Log", filters={"patch": ["like", "qota.patches.%"]}, pluck="patch")
	require(
		not any(name != __name__ and name.endswith("_capture_legacy_history") for name in previous),
		"Another historical cutover is already registered. Restore the original database.",
	)
	if stage():
		require(stage() == "pending", "Unknown historical migration state.")
		return
	if not frappe.db.has_table("Service Contract"):
		return
	module = frappe.db.get_value("DocType", "Payment Receipt", "module")
	require(module, "Missing Payment Receipt metadata.")
	if module == "Collections":
		return
	require(module == "Billing", "Unsupported legacy Payment Receipt metadata.")

	for doctype, fields in {
		"Service Contract": {"service_category", "has_cistern", "billing_basis"},
		"Service Rate": {"cistern_fee"},
		"Payment Receipt": {"total_to_pay", "payment_date", "unallocated_amount"},
		"Payment Receipt Item": {"amount", "balance", "billing_period", "debt_ledger_entry"},
		"Debt Ledger Entry": {"reference_doctype", "reference_name", "paid_amount"},
	}.items():
		require(
			fields <= set(frappe.db.get_table_columns(doctype)),
			f"Invalid source schema for {doctype}.",
		)

	from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum

	quantum, precision = get_currency_quantum()
	require(
		get_currency_quantum(current=True) == (quantum, precision),
		"Inconsistent currency precision in system settings and defaults.",
	)
	for doctype, field in (
		("Payment Receipt", "total_to_pay"),
		("Payment Receipt Item", "amount"),
		("Payment Receipt Item", "balance"),
		("Debt Ledger Entry", "amount"),
		("Debt Ledger Entry", "paid_amount"),
		("Debt Ledger Entry", "outstanding_amount"),
	):
		require(
			not frappe.db.sql(
				f"SELECT 1 FROM `tab{doctype}` WHERE `{field}` != ROUND(`{field}`, %s) LIMIT 1",
				(precision,),
			),
			f"Historical {doctype}.{field} exceeds the configured currency precision.",
		)

	# Use the database collation, including its case and trailing-space semantics.
	for doctype, field in (
		("Service Category", "service_name"),
		("Expense Category", "category_name"),
		("Billing Year", "year_name"),
	):
		if frappe.db.has_table(doctype) and frappe.db.has_column(doctype, field):
			require(
				not frappe.db.sql(
					f"SELECT 1 FROM `tab{doctype}` WHERE `{field}` IS NOT NULL "
					f"GROUP BY `{field}` HAVING COUNT(*) > 1 LIMIT 1"
				),
				f"Conflicting historical unique values in {doctype}.",
			)
	settings = frappe.db.get_singles_dict("Billing Settings")
	if not (settings.get("water_service_label") or "").strip():
		has_dependent_rows = any(
			frappe.db.has_table(dt) and frappe.db.count(dt) for dt in _PRIMARY_SERVICE_DEPENDENT_DOCTYPES
		)
		require(
			not has_dependent_rows, "Historical primary service label is unspecified in Billing Settings."
		)

	category_allow_discounts = {}
	if frappe.db.has_table("Service Category") and frappe.db.has_column(
		"Service Category", "allow_discounts"
	):
		rows = frappe.db.sql(
			"SELECT name, allow_discounts FROM `tabService Category`",
			as_dict=True,
		)
		category_allow_discounts = {row.name: cint(row.allow_discounts) for row in rows}

	# A still-pending published patch can unlink the original item during post-sync.
	# Keep just those source links until their released balances have been verified.
	releases = frappe.db.sql(
		"""
		SELECT i.name, d.name, CAST(i.amount-i.balance AS CHAR)
		FROM `tabPayment Receipt Item` i
		JOIN `tabPayment Receipt` p ON p.name=i.parent AND p.docstatus=1
		JOIN `tabDebt Ledger Entry` d ON d.name=i.debt_ledger_entry
		WHERE i.payment_concept='Monthly Fee' AND d.entry_type!='Monthly Fee' AND d.docstatus!=2
		"""
	)
	require(
		not frappe.defaults.get_global_default("qota_historical_receipt_cutoff"),
		"Historical receipt cutoff already exists.",
	)
	set_source_context(
		{
			**{key: settings.get(key) for key in _SETTINGS},
			"category_allow_discounts": category_allow_discounts,
			"receipt_cutoff": str(now_datetime()),
			"advance_releases": releases,
		}
	)
	frappe.defaults.set_global_default(STAGE_KEY, "pending")

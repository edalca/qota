"""Import historical Expense Vouchers into Expense Receipt without posting Treasury entries."""

import frappe
from frappe.utils import cint, get_datetime

from qota.billing.doctype.billing_settings.billing_settings import (
	get_currency_quantum,
	get_institutional_currency,
)
from qota.common.money import to_decimal
from qota.patches.v16_11_0_legacy_history import insert_history, pending, require, stable_id
from qota.patches.v16_11_0_migrate_contracts_to_contract_services import source_settings

_STATUS_MAP = {0: "Draft", 1: "Submitted", 2: "Cancelled"}
_METHODS = {"Cash", "Bank Transfer", "Bank Deposit", "Card", "Check"}


def _resolve_currency() -> str:
	return (
		(source_settings().get("default_currency") or "").strip()
		or (frappe.db.get_single_value("Billing Settings", "default_currency") or "").strip()
		or (frappe.db.get_single_value("System Settings", "currency") or "").strip()
		or get_institutional_currency()
	)


def execute():
	if not pending() or not frappe.db.has_table("Expense Voucher"):
		return
	currency = _resolve_currency()
	quantum, precision = get_currency_quantum()

	for row in frappe.db.sql(
		"""
		SELECT name, posting_date, docstatus, status, expense_category, payee, mode_of_payment, amount,
		       remarks, reference_no, amended_from, creation, modified, owner, modified_by
		FROM `tabExpense Voucher`
		ORDER BY creation, name
		""",
		as_dict=True,
	):
		docstatus = cint(row.docstatus)
		require(docstatus in _STATUS_MAP, f"Unsupported docstatus on Expense Voucher {row.name}.")
		amount_dec = to_decimal(row.amount, quantum)

		if docstatus == 1:
			require(
				row.status == "Paid"
				and row.posting_date
				and amount_dec > 0
				and (row.payee or "").strip()
				and frappe.db.exists("Expense Category", row.expense_category),
				f"Incompatible submitted Expense Voucher {row.name}.",
			)

		files = frappe.get_all(
			"File",
			filters={"attached_to_doctype": "Expense Voucher", "attached_to_name": row.name},
			fields=[
				"name",
				"file_name",
				"file_size",
				"file_type",
				"file_url",
				"content_hash",
				"folder",
				"is_private",
				"creation",
				"modified",
				"owner",
				"modified_by",
			],
			order_by="creation, name",
		)

		name = stable_id("ERC", row.name)
		posting_dt = row.posting_date or row.creation
		values = {
			"is_historical_migrated": 1,
			"legacy_expense_voucher": row.name,
			"legacy_payee": row.payee,
			"legacy_payment_method": row.mode_of_payment,
			"legacy_posting_datetime": row.posting_date,
			"payment_method": row.mode_of_payment if row.mode_of_payment in _METHODS else None,
			"posting_date": get_datetime(posting_dt).date(),
			"docstatus": docstatus,
			"status": _STATUS_MAP[docstatus],
			"expense_category": row.expense_category
			if row.expense_category and frappe.db.exists("Expense Category", row.expense_category)
			else None,
			"amount": float(amount_dec),
			"currency": currency,
			"currency_precision": precision,
			"reference_no": row.reference_no,
			"description": row.remarks,
			"funding_source_type": None,
			"supporting_attachment": files[0].file_url if files else None,
			"amended_from": stable_id("ERC", row.amended_from) if row.amended_from else None,
		}

		existing = frappe.db.get_value(
			"Expense Receipt", name, ["legacy_expense_voucher", "docstatus", "amount"], as_dict=True
		)
		if existing:
			require(
				existing.legacy_expense_voucher == row.name
				and cint(existing.docstatus) == docstatus
				and to_decimal(existing.amount, quantum) == amount_dec,
				f"Conflicting historical Expense Receipt {name}.",
			)
		else:
			insert_history("Expense Receipt", name, values, row)

		for file in files:
			copy = stable_id("FILE", file.name, name)
			if not frappe.db.exists("File", copy):
				insert_history(
					"File",
					copy,
					{
						**{
							key: file[key]
							for key in (
								"file_name",
								"file_size",
								"file_type",
								"file_url",
								"content_hash",
								"folder",
								"is_private",
							)
						},
						"attached_to_doctype": "Expense Receipt",
						"attached_to_name": name,
					},
					file,
				)

# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Read-only historical Expense Voucher retained pending migration to Expense Receipt."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document


def _throw_retired_voucher_error() -> None:
	frappe.throw(
		_(
			"Expense Voucher is retired from ordinary operations. Register new expenses using Expense Receipt; historical Expense Vouchers remain available for read-only consultation and printing."
		)
	)


class ExpenseVoucher(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		amended_from: DF.Link | None
		amount: DF.Currency
		expense_category: DF.Link
		mode_of_payment: DF.Literal["Cash", "Bank Transfer", "Check", "Other"]
		payee: DF.Data
		posting_date: DF.Datetime
		reference_no: DF.Data | None
		remarks: DF.SmallText | None
		status: DF.Literal["Draft", "Paid", "Cancelled"]
	# end: auto-generated types

	def db_insert(self, *args, **kwargs) -> None:
		_throw_retired_voucher_error()

	def validate(self) -> None:
		_throw_retired_voucher_error()

	def before_submit(self) -> None:
		_throw_retired_voucher_error()

	def before_cancel(self) -> None:
		_throw_retired_voucher_error()

	def before_update_after_submit(self) -> None:
		_throw_retired_voucher_error()

	def before_rename(self, *args, **kwargs) -> None:
		_throw_retired_voucher_error()

	def on_trash(self) -> None:
		_throw_retired_voucher_error()

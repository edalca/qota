# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Institutional catalog of suppliers, payees, and external grantors for Treasury operations."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import validate_email_address


class TreasuryBeneficiary(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		address: DF.SmallText | None
		beneficiary_name: DF.Data
		beneficiary_type: DF.Literal["Individual", "Legal Entity"]
		email: DF.Data | None
		enabled: DF.Check
		notes: DF.SmallText | None
		phone: DF.Data | None
		tax_id: DF.Data | None
	# end: auto-generated types

	def validate(self) -> None:
		self.beneficiary_name = (self.beneficiary_name or "").strip()
		if not self.beneficiary_name:
			frappe.throw(_("Beneficiary Name is required."))
		if self.beneficiary_type not in ("Individual", "Legal Entity"):
			frappe.throw(_("Beneficiary Type must be Individual or Legal Entity."))
		self.tax_id = (self.tax_id or "").strip() or None
		self.phone = (self.phone or "").strip() or None
		self.email = (self.email or "").strip() or None
		if self.email:
			validate_email_address(self.email, throw=True)

	def on_trash(self) -> None:
		for dt in ("Expense Receipt", "Income Receipt"):
			if frappe.db.exists("DocType", dt) and frappe.db.exists(dt, {"treasury_beneficiary": self.name}):
				frappe.throw(
					_("Cannot delete Treasury Beneficiary {0} because {1} records reference it.").format(
						self.name, _(dt)
					)
				)


@frappe.whitelist(methods=["GET"])
def get_beneficiary_financial_history(beneficiary: str) -> dict:
	"""Return submitted Income Receipt and Expense Receipt summaries for a Treasury Beneficiary."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	doc = frappe.get_doc("Treasury Beneficiary", beneficiary)
	doc.check_permission("read")

	expenses = []
	if frappe.db.exists("DocType", "Expense Receipt") and frappe.has_permission("Expense Receipt", "read"):
		expenses = frappe.get_list(
			"Expense Receipt",
			filters={"treasury_beneficiary": doc.name, "docstatus": 1},
			fields=["name", "posting_date", "expense_category", "treasury_account", "payment_method", "amount", "status"],
			order_by="posting_date desc, name desc",
			limit_page_length=100,
		)

	incomes = []
	if frappe.db.exists("DocType", "Income Receipt") and frappe.has_permission("Income Receipt", "read"):
		incomes = frappe.get_list(
			"Income Receipt",
			filters={"treasury_beneficiary": doc.name, "docstatus": 1},
			fields=["name", "posting_date", "income_category", "treasury_account", "payment_method", "amount", "status"],
			order_by="posting_date desc, name desc",
			limit_page_length=100,
		)

	return {
		"beneficiary": doc.name,
		"beneficiary_name": doc.beneficiary_name,
		"expenses": expenses,
		"incomes": incomes,
	}

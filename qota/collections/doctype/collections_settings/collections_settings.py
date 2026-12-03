# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Institutional Collections policies for payments and debt refinancing."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt

from qota.treasury.doctype.treasury_settings.treasury_settings import is_treasury_enabled


class CollectionsSettings(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF
		allow_flat_interest: DF.Check
		allow_interest_capitalization_on_restructuring: DF.Check
		allow_interest_refinancing: DF.Check
		allow_partial_payments: DF.Check
		allow_reducing_balance_interest: DF.Check
		default_annual_interest_rate: DF.Percent
		down_payment_validity_days: DF.Int
		enable_change_calculation: DF.Check
		enable_payment_verification: DF.Check
		installment_due_days: DF.Int
		minimum_down_payment_percentage: DF.Percent
		require_down_payment: DF.Check
	# end: auto-generated types

	def validate(self) -> None:
		self._validate_payment_policies()
		self._validate_refinancing_policies()

	def _validate_payment_policies(self) -> None:
		self.available_credit_application = self.available_credit_application or "Automatic"
		if self.available_credit_application not in ("Automatic", "Manual"):
			frappe.throw(_("Invalid available credit application mode."))
		if not cint(self.allow_balance_transfer):
			self.allow_own_contract_transfer = 0
			self.allow_third_party_transfer = 0
			self.allow_partial_balance_transfer = 0
		elif not (cint(self.allow_own_contract_transfer) or cint(self.allow_third_party_transfer)):
			self.allow_partial_balance_transfer = 0
			frappe.throw(_("Select at least one allowed destination for balance transfers."))

	def _validate_refinancing_policies(self) -> None:
		if cint(self.installment_due_days) < 0:
			frappe.throw(_("Days Until Installment Due Date cannot be negative."))
		if cint(self.down_payment_validity_days) < 0:
			frappe.throw(_("Down Payment Validity Days cannot be negative."))

		min_dp_pct = flt(self.minimum_down_payment_percentage)
		if min_dp_pct < 0 or min_dp_pct >= 100:
			frappe.throw(_("Minimum Down Payment Percentage must be at least 0 and less than 100."))

		default_rate = flt(self.default_annual_interest_rate)
		if default_rate < 0:
			frappe.throw(_("Default Annual Interest Rate cannot be negative."))


def get_collections_settings() -> CollectionsSettings:
	"""Return the Collections Settings Single with deterministic defaults when uninitialized."""
	doc = frappe.get_single("Collections Settings")
	doc.available_credit_application = doc.available_credit_application or "Automatic"
	has_saved_rows = frappe.db.sql(
		"SELECT 1 FROM `tabSingles` WHERE doctype = %s LIMIT 1",
		("Collections Settings",),
	)
	if not has_saved_rows:
		doc.allow_partial_payments = 0
		doc.enable_change_calculation = 0
		doc.enable_payment_verification = 0
		doc.allow_balance_transfer = 0
		doc.allow_own_contract_transfer = 0
		doc.allow_third_party_transfer = 0
		doc.allow_partial_balance_transfer = 0
		doc.installment_due_days = 15
		doc.require_down_payment = 0
		doc.minimum_down_payment_percentage = 0
		doc.down_payment_validity_days = 0
		doc.allow_interest_refinancing = 0
		doc.allow_flat_interest = 0
		doc.allow_reducing_balance_interest = 0
		doc.default_annual_interest_rate = 0
		doc.allow_interest_capitalization_on_restructuring = 0
	return doc


def is_payment_verification_required(*, treasury_enabled: bool | None = None) -> bool:
	"""Return True when non-cash payment receipts require operational verification."""
	if treasury_enabled is None:
		treasury_enabled = is_treasury_enabled()
	return treasury_enabled or bool(cint(get_collections_settings().enable_payment_verification))

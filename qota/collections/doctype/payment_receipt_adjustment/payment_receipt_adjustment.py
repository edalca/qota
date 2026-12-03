# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Auditable correction of verified subscriber cash delivery differences on submitted Payment Receipts."""

from __future__ import annotations

from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, getdate

from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import (
	record_available_credit,
	reverse_advance_movements_for_reference,
)
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	assert_no_pending_contract_payment_verification,
	clear_and_delete_debt,
	make_debt_ledger_entry,
)
from qota.collections.doctype.payment_receipt.payment_receipt import get_receipt_tender_breakdown
from qota.common.dates import local_today
from qota.common.money import get_currency_quantum, to_decimal


def _assert_cash_session_not_closed(cash_session: str | None) -> None:
	"""Enforce closed cash session immutability boundary unconditionally (even for administrators)."""
	if not cash_session or not frappe.db.exists("DocType", "Cash Session"):
		return
	cs_status = frappe.db.get_value("Cash Session", cash_session, "status")
	if cs_status == "Closed":
		frappe.throw(
			_(
				"Cash Session {0} is Closed. Financial adjustments affecting closed cash sessions are prohibited."
			).format(cash_session)
		)


class PaymentReceiptAdjustment(Document):
	"""Records verified subscriber cash delivery differences without mutating the original Payment Receipt."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		actual_delivered_amount: DF.Currency
		adjustment_direction: DF.Literal["", "Underpayment", "Overpayment"]
		adjustment_type: DF.Data | None
		amended_from: DF.Link | None
		authorized_destination: DF.Literal["Monthly Fee Only", "Any Authorized Concept"]
		cash_session: DF.Data | None
		difference_amount: DF.Currency
		discrepancy_cause: DF.Literal["Subscriber Cash Delivery Difference", "Employee Cash Shortage"]
		evidence_reference: DF.Data | None
		generated_ale: DF.Link | None
		generated_dle: DF.Link | None
		payment_receipt: DF.Link
		posting_date: DF.Date
		reason: DF.SmallText
		recorded_amount: DF.Currency
		service_contract: DF.Link | None
		status: DF.Literal["Draft", "Submitted", "Cancelled"]
		subscriber: DF.Link | None
	# end: auto-generated types

	def _lock_receipt_contract(self):
		contract = frappe.db.get_value("Payment Receipt", self.payment_receipt, "service_contract")
		if contract:
			return frappe.db.get_value("Service Contract", contract, "status", for_update=True)

	def before_insert(self):
		if self.payment_receipt:
			self._lock_receipt_contract()

	def load_doc_before_save(self, *, raise_exception: bool = False):
		# Frappe locks the adjustment row here before invoking its validations.
		if cint(self.docstatus) in (1, 2) and self.payment_receipt:
			self._lock_receipt_contract()
		return super().load_doc_before_save(raise_exception=raise_exception)

	def validate(self) -> None:
		if not self.payment_receipt:
			frappe.throw(_("Payment Receipt is required."))
		if not (self.reason or "").strip():
			frappe.throw(_("Reason is required for Payment Receipt Adjustment."))

		if self.discrepancy_cause == "Employee Cash Shortage":
			frappe.throw(
				_(
					"Employee Cash Shortage cannot be recorded as a Payment Receipt Adjustment. "
					"Cashier shortages belong to Treasury and must never create subscriber debt."
				)
			)

		pr_meta = frappe.get_meta("Payment Receipt")
		fields = [
			"docstatus", "status", "service_contract", "subscriber", "total_to_pay",
			"advance_applied_total", "available_credit_applied",
		]
		fields.extend(
			field for field in (
				"net_cash_retained", "cash_session", "mode_of_payment", "settlement_snapshot",
				"cash_portion_total", "non_cash_portion_total", "custodial_portion_total", "surplus_retained_amount",
			)
			if pr_meta.has_field(field)
		)

		submitting = cint(self.docstatus) == 1
		if submitting:
			contract_status = self._lock_receipt_contract()
			if contract_status in ("Closed", "Cancelled"):
				frappe.throw(_("Cannot adjust a payment on a Closed or Cancelled Service Contract."))
		pr = frappe.db.get_value(
			"Payment Receipt", self.payment_receipt, fields, as_dict=True, for_update=submitting
		)
		if not pr or cint(pr.docstatus) != 1 or pr.status != "Paid":
			frappe.throw(_("Payment Receipt {0} must be submitted and Paid.").format(self.payment_receipt))

		self.service_contract = pr.service_contract
		self.subscriber = pr.subscriber
		self.cash_session = pr.get("cash_session")
		_assert_cash_session_not_closed(self.cash_session)
		assert_no_pending_contract_payment_verification(
			self.service_contract,
			operation_label=_("Payment Receipt Adjustment"),
			for_update=submitting,
		)

		# Prevent duplicate active adjustments for the same Payment Receipt
		dup = frappe.db.get_value(
			"Payment Receipt Adjustment",
			{
				"payment_receipt": self.payment_receipt,
				"docstatus": 1,
				"name": ["!=", self.name or ""],
			},
			"name",
			for_update=submitting,
		)
		if dup:
			frappe.throw(
				_("Payment Receipt {0} already has a submitted Payment Receipt Adjustment ({1}).").format(
					self.payment_receipt, dup
				)
			)

		quantum, _prec = get_currency_quantum()
		zero = Decimal("0").quantize(quantum)

		recorded_dec, _non_cash, _custody = get_receipt_tender_breakdown(pr, quantum)
		actual_dec = to_decimal(self.actual_delivered_amount, quantum)

		if actual_dec < zero:
			frappe.throw(_("Actual Net Amount Received cannot be negative."))
		if actual_dec == recorded_dec:
			frappe.throw(_("Actual Net Amount Received equals Recorded Cash Amount. No adjustment is needed."))

		self.recorded_amount = float(recorded_dec)
		self.actual_delivered_amount = float(actual_dec)

		if actual_dec < recorded_dec:
			self.adjustment_direction = "Underpayment"
			self.adjustment_type = "Underpayment"
			self.difference_amount = float((recorded_dec - actual_dec).quantize(quantum))
		else:
			self.adjustment_direction = "Overpayment"
			self.adjustment_type = "Overpayment"
			self.difference_amount = float((actual_dec - recorded_dec).quantize(quantum))

		if self.docstatus == 0:
			self.status = "Draft"

	def on_submit(self) -> None:
		_assert_cash_session_not_closed(self.cash_session)
		frappe.db.sql(
			"SELECT name FROM `tabService Contract` WHERE name = %s FOR UPDATE",
			(self.service_contract,),
		)
		quantum, _prec = get_currency_quantum()
		diff_dec = to_decimal(self.difference_amount, quantum)
		post_dt = getdate(self.posting_date or local_today())

		if self.adjustment_direction == "Underpayment":
			dle = make_debt_ledger_entry(
				contract_name=self.service_contract,
				entry_type="Payment Difference",
				amount=diff_dec,
				ref_dt="Payment Receipt Adjustment",
				ref_dn=self.name,
				description=_("Payment Difference from Receipt {0}: {1}").format(
					self.payment_receipt, self.reason
				),
				reference_date=post_dt,
				due_date=post_dt,
			)
			self.db_set("generated_dle", dle.name)
		else:
			ale = record_available_credit(
				self.service_contract,
				diff_dec,
				movement_type="Receipt Overpayment Adjustment",
				reference_doctype="Payment Receipt Adjustment",
				reference_name=self.name,
				origin_payment_receipt=self.payment_receipt,
				reason=_("Overpayment Adjustment from Receipt {0}: {1}").format(
					self.payment_receipt, self.reason
				),
			)
			self.db_set("generated_ale", ale.name)

		self.db_set("status", "Submitted")

	def before_cancel(self) -> None:
		_assert_cash_session_not_closed(self.cash_session)
		sc_status = frappe.db.get_value("Service Contract", self.service_contract, "status")
		if sc_status == "Closed":
			frappe.throw(_("Cannot cancel Payment Receipt Adjustment on a Closed Service Contract."))
		assert_no_pending_contract_payment_verification(
			self.service_contract,
			operation_label=_("Payment Receipt Adjustment Cancellation"),
			for_update=True,
		)

	def on_cancel(self) -> None:
		if self.adjustment_direction == "Underpayment":
			clear_and_delete_debt("Payment Receipt Adjustment", self.name)
		else:
			reverse_advance_movements_for_reference(
				"Payment Receipt Adjustment",
				self.name,
				actor_user=frappe.session.user,
				reason=_("Cancellation of Payment Receipt Adjustment {0}").format(self.name),
			)
		self.db_set("status", "Cancelled")

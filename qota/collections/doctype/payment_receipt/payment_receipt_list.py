# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Permission-scoped totals for the Payment Receipt desk list."""

from decimal import Decimal

import frappe
from frappe.model import get_permitted_fields
from frappe.query_builder import Case
from frappe.query_builder.functions import Coalesce, Count, Sum
from frappe.utils import add_days, cint

from qota.collections.doctype.collections_settings.collections_settings import is_payment_verification_required
from qota.collections.doctype.payment_receipt.payment_receipt import get_receipt_tender_breakdown
from qota.common.dates import local_today
from qota.common.money import get_currency_quantum, get_institutional_currency


_RECEIPT_DOCTYPE = "Payment Receipt"
_TENDER_BREAKDOWN_FIELDS = (
	"cash_portion_total", "non_cash_portion_total", "custodial_portion_total", "mode_of_payment",
	"net_cash_retained", "surplus_retained_amount", "settlement_snapshot",
	"advance_applied_total", "available_credit_applied", "total_to_pay",
)


def _receipt_list_scope(filters, fields):
	# Child filters can match several lines of the same receipt. Count each receipt once.
	return frappe.get_list(
		_RECEIPT_DOCTYPE, filters=filters, fields=["name", *fields], distinct=True, order_by="name", run=False
	).as_("receipts")


def _count_receipts_when(condition, alias):
	return Count(Case().when(condition, 1)).as_(alias)


def _receipt_quick_filter_counts(filters, start, end, permitted):
	scope = _receipt_list_scope(filters, [])
	rows = frappe.qb.DocType(_RECEIPT_DOCTYPE)
	query = frappe.qb.from_(scope).join(rows).on(rows.name == scope.name).select(Count(rows.name).as_("count"))
	if "creation" in permitted:
		query = query.select(_count_receipts_when((rows.creation >= start) & (rows.creation < end), "today"))
	if "docstatus" in permitted:
		query = query.select(_count_receipts_when(rows.docstatus == 0, "drafts"))
	if {"docstatus", "status"} <= permitted:
		paid = (rows.docstatus == 1) & (rows.status == "Paid")
		pending = (rows.docstatus == 1) & (rows.status == "Pending Verification")
		query = query.select(_count_receipts_when(paid, "paid"), _count_receipts_when(pending, "pending"))
	return query.run(as_dict=True)[0]


def _receipt_list_daily(start, end, quantum, permitted):
	pending_filters = [["docstatus", "=", 1], ["status", "=", "Pending Verification"]]
	daily = {"verification_required": is_payment_verification_required()}
	if "creation" in permitted:
		registered = _receipt_list_scope([["creation", ">=", start], ["creation", "<", end]], [])
		daily["registered_count"] = frappe.qb.from_(registered).select(Count(registered.name)).run()[0][0]
	if {"docstatus", "status"} <= permitted:
		fields = {"non_cash_portion_total"} & permitted
		pending = _receipt_list_scope(pending_filters, sorted(fields))
		query = frappe.qb.from_(pending).select(Count(pending.name).as_("count"))
		if fields:
			query = query.select(Coalesce(Sum(pending.non_cash_portion_total), 0).as_("amount"))
		daily["pending"] = query.run(as_dict=True)[0]
	if {"docstatus", "status", "payment_date", *_TENDER_BREAKDOWN_FIELDS} <= permitted:
		receipts = frappe.get_list(
			_RECEIPT_DOCTYPE,
			filters=[
				["docstatus", "=", 1], ["status", "=", "Paid"],
				["payment_date", ">=", start], ["payment_date", "<", end],
			],
			fields=list(_TENDER_BREAKDOWN_FIELDS), order_by=None,
		)
		confirmed = {key: {"amount": Decimal(0), "count": 0} for key in ("total", "cash", "bank")}
		for receipt in receipts:
			cash, bank, _custody = get_receipt_tender_breakdown(receipt, quantum)
			for key, amount in (("total", cash + bank), ("cash", cash), ("bank", bank)):
				if amount > 0:
					confirmed[key]["amount"] += amount
					confirmed[key]["count"] += 1
		daily.update(confirmed)
	return daily


@frappe.whitelist(methods=["POST"])
@frappe.read_only()
def get_payment_receipt_list_summary(filters=None, include_daily=False):
	"""Read the List View population and institutional daily amounts under native permissions."""
	frappe.has_permission(_RECEIPT_DOCTYPE, "read", throw=True)
	filters = frappe.parse_json(filters) if filters else []
	permitted = set(get_permitted_fields(_RECEIPT_DOCTYPE, permission_type="read", ignore_virtual=True))
	today = str(local_today())
	start, end = f"{today} 00:00:00", f"{add_days(today, 1)} 00:00:00"
	currency = get_institutional_currency()
	quantum, precision = get_currency_quantum(currency)
	result = {
		"today": today,
		"currency": currency,
		"precision": precision,
		"quick_counts": _receipt_quick_filter_counts(filters, start, end, permitted),
	}
	if cint(include_daily):
		result["daily"] = _receipt_list_daily(start, end, quantum, permitted)
	return result

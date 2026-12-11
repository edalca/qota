# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Cash-origin policy shared by the origin documents, disbursement and monitor."""

from decimal import Decimal
from typing import NamedTuple

import frappe
from frappe import _
from frappe.utils import cint

from qota.common.money import get_currency_quantum, to_decimal
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import (
	get_active_enablement_cycle,
)


class FundAdvanceCapacity(NamedTuple):
	limit: Decimal
	outstanding: Decimal
	remaining: Decimal
	utilization: Decimal | None


def validate_fund_advance_policy(doc):
	limit = Decimal(str(doc.fund_advance_limit or 0))
	if not limit.is_finite() or limit < 0:
		frappe.throw(_("The outstanding fund advance limit must be zero or greater."))
	if doc.doctype == "Treasury Account" and doc.account_type != "Main Cash":
		if cint(doc.allow_fund_advances) or cint(doc.allow_multiple_pending_fund_advances) or limit:
			frappe.throw(_("Fund advance policies apply only to cash origins."))
		return

	cycle = get_active_enablement_cycle()
	quantum = Decimal(1).scaleb(-cint(cycle.currency_precision)) if cycle else get_currency_quantum()[0]
	doc.fund_advance_limit = to_decimal(limit, quantum)
	if cint(doc.allow_fund_advances) and doc.fund_advance_limit <= 0:
		frappe.throw(_("Set a positive outstanding limit to allow fund advances."))


def calculate_fund_advance_capacity(limit, outstanding, quantum):
	limit = to_decimal(limit, quantum)
	outstanding = to_decimal(outstanding, quantum)
	zero = Decimal(0).quantize(quantum)
	return FundAdvanceCapacity(
		limit, outstanding, max(zero, limit - outstanding),
		outstanding * 100 / limit if limit > zero else None,
	)

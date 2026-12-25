# Copyright (c) 2026, Edwin Carrillo and Contributors
# For license information, please see license.txt

"""Read-only Collections Home. Sources follow Daily Collection and Aging Report."""

import frappe
from frappe.utils import add_days

from qota.collections.doctype.bank_deposit.bank_deposit import get_pending_deposit_totals
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import get_receivable_totals
from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import get_available_advance_totals
from qota.collections.doctype.debt_refinancing.debt_refinancing import get_active_refinancing_totals
from qota.collections.doctype.payment_receipt.payment_receipt import get_collection_totals
from qota.common.dates import local_today
from qota.common.home import available_reports
from qota.billing.doctype.billing_settings.billing_settings import (
	get_currency_quantum,
	get_institutional_currency,
)


@frappe.whitelist(methods=["GET"])
@frappe.read_only()
def get_home():
	today = local_today()
	month_start = today.replace(day=1)
	currency = get_institutional_currency()
	quantum, precision = get_currency_quantum(currency)
	metrics = get_collection_totals(month_start, today, quantum)

	metrics.update(get_pending_deposit_totals())
	metrics.update(get_receivable_totals(today))
	metrics.update(get_active_refinancing_totals())
	metrics.update(get_available_advance_totals(quantum))

	return {
		"today": today, "month_start": month_start, "tomorrow": add_days(today, 1),
		"currency": currency, "currency_precision": precision, "metrics": metrics,
		"reports": available_reports("Daily Collection", "Aging Report", "Advance Payments", "Advances and Surpluses"),
	}

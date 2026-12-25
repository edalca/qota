# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from frappe.utils import getdate, today

from qota.billing.doctype.billing_cycle.billing_cycle import run_scheduled_billing


def run_monthly_billing_cycle():
	run_scheduled_billing(getdate(today()))

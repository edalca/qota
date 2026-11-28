// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.query_reports["Advances and Surpluses"] = {
	"filters": [
		{
			"fieldname": "service_contract",
			"label": __("Service Contract"),
			"fieldtype": "Link",
			"options": "Service Contract"
		},
		{
			"fieldname": "movement_type",
			"label": __("Movement Type"),
			"fieldtype": "Select",
			"options": [
				"",
				{ "value": "Receipt Deposit", "label": __("Receipt Deposit") },
				{ "value": "Surplus Retained", "label": __("Surplus Retained") },
				{ "value": "Receipt Adjustment Overpayment", "label": __("Receipt Adjustment Overpayment") },
				{ "value": "Transfer In", "label": __("Transfer In") },
				{ "value": "Auto Application", "label": __("Auto Application") },
				{ "value": "Manual Application", "label": __("Manual Application") },
				{ "value": "Transfer Out", "label": __("Transfer Out") },
				{ "value": "Refund", "label": __("Refund") },
				{ "value": "Renunciation", "label": __("Renunciation") },
				{ "value": "Reversal", "label": __("Reversal") }
			]
		},
		{
			"fieldname": "only_available",
			"label": __("Only Available Balances"),
			"fieldtype": "Check",
			"default": 0
		}
	]
};

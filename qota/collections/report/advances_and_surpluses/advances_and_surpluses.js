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
			"fieldname": "balance_type",
			"label": __("Balance Type"),
			"fieldtype": "Select",
			"options": [
				"",
				{ "value": "Monthly Advance", "label": __("Monthly Advance") },
				{ "value": "Available Credit", "label": __("Available Credit") },
				{ "value": "Unclassified Historical Balance", "label": __("Unclassified Historical Balance") }
			]
		},
		{
			"fieldname": "movement_type",
			"label": __("Movement Type"),
			"fieldtype": "Select",
			"options": [
				"",
				{ "value": "Receipt Deposit", "label": __("Receipt Deposit") },
				{ "value": "Surplus Retained", "label": __("Surplus Retained") },
				{ "value": "Receipt Overpayment Adjustment", "label": __("Receipt Overpayment Adjustment") },
				{ "value": "Billing Regularization Credit", "label": __("Billing Regularization Credit") },
				{ "value": "Late Fee Credit", "label": __("Late Fee Credit") },
				{ "value": "Conversion In", "label": __("Conversion In") },
				{ "value": "Conversion Out", "label": __("Conversion Out") },
				{ "value": "Transfer In", "label": __("Transfer In") },
				{ "value": "Automatic Application", "label": __("Automatic Application") },
				{ "value": "Credit Application", "label": __("Credit Application") },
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

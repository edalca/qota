// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.query_reports["Daily Collection"] = {
	"filters": [
		{
			"fieldname": "from_date",
			"label": __("From Date"),
			"fieldtype": "Date",
			"default": frappe.datetime.nowdate()
		},
		{
			"fieldname": "to_date",
			"label": __("To Date"),
			"fieldtype": "Date",
			"default": frappe.datetime.nowdate()
		},
		{
			"fieldname": "mode_of_payment",
			"label": __("Mode of Payment"),
			"fieldtype": "Select",
			"options": [
				"",
				{ "value": "Cash", "label": __("Cash") },
				{ "value": "Available Credit", "label": __("Available Credit") },
				{ "value": "Bank Transfer", "label": __("Bank Transfer") },
				{ "value": "Bank Deposit", "label": __("Bank Deposit") },
				{ "value": "Card", "label": __("Card") },
				{ "value": "Check", "label": __("Check") },
				{ "value": "Combined", "label": __("Combined") },
				{ "value": "Credit Card", "label": __("Credit Card") }
			]
		}
	]
};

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
				{ "value": "Bank Deposit", "label": __("Bank Deposit") },
				{ "value": "Card", "label": __("Card") },
				{ "value": "Cash and Bank Deposit", "label": __("Cash and Bank Deposit") },
				{ "value": "Cash and Card", "label": __("Cash and Card") },
				{ "value": "Credit Application", "label": __("Credit Application") }
			]
		}
	]
};

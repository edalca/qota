// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.query_reports["Aging Report"] = {
	"filters": [
		{
			"fieldname": "to_date",
			"label": __("As of Date"),
			"fieldtype": "Date",
			"default": frappe.datetime.nowdate()
		},
		{
			"fieldname": "service_contract",
			"label": __("Service Contract"),
			"fieldtype": "Link",
			"options": "Service Contract"
		},
		{
			"fieldname": "premises",
			"label": __("Premises"),
			"fieldtype": "Link",
			"options": "Premises"
		},
		{
			"fieldname": "include_projected_surcharges",
			"label": __("Include Projected Late Surcharges"),
			"fieldtype": "Check",
			"default": 0
		}
	]
};

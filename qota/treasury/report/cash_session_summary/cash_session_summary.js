// Copyright (c) 2026, Edwin Carrillo and Contributors
// For license information, please see license.txt

frappe.query_reports["Cash Session Summary"] = {
	filters: [
		{
			fieldname: "collection_point",
			label: __("Collection Point"),
			fieldtype: "Link",
			options: "Collection Point",
		},
		{
			fieldname: "enablement_cycle",
			label: __("Enablement Cycle"),
			fieldtype: "Link",
			options: "Treasury Enablement Cycle",
		},
		{
			fieldname: "from_date",
			label: __("From Opening Date"),
			fieldtype: "Date",
		},
		{
			fieldname: "to_date",
			label: __("To Opening Date"),
			fieldtype: "Date",
		},
		{
			fieldname: "status",
			label: __("Status"),
			fieldtype: "Select",
			options: "\nOpen\nClosed",
		},
	],
};

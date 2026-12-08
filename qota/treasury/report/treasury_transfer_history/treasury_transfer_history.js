// Copyright (c) 2026, Edwin Carrillo and Contributors
// For license information, please see license.txt

frappe.query_reports["Treasury Transfer History"] = {
	filters: [
		{
			fieldname: "enablement_cycle",
			label: __("Enablement Cycle"),
			fieldtype: "Link",
			options: "Treasury Enablement Cycle",
		},
		{
			fieldname: "from_date",
			label: __("From Request Date"),
			fieldtype: "Date",
		},
		{
			fieldname: "to_date",
			label: __("To Request Date"),
			fieldtype: "Date",
		},
		{
			fieldname: "treasury_account",
			label: __("Treasury Account"),
			fieldtype: "Link",
			options: "Treasury Account",
		},
		{
			fieldname: "collection_point",
			label: __("Collection Point"),
			fieldtype: "Link",
			options: "Collection Point",
		},
		{
			fieldname: "status",
			label: __("Status"),
			fieldtype: "Select",
			options: "\nPending Receipt\nReceived\nRejected\nCancelled",
		},
	],
};

// Copyright (c) 2026, Edwin Carrillo and Contributors
// For license information, please see license.txt

frappe.query_reports["Treasury Fund Status"] = {
	filters: [
		{
			fieldname: "enablement_cycle",
			label: __("Enablement Cycle"),
			fieldtype: "Link",
			options: "Treasury Enablement Cycle",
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
	],
};

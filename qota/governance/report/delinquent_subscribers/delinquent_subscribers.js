// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.query_reports["Delinquent Subscribers"] = {
	filters: [
		{
			fieldname: "contract_status",
			label: __("Contract Status"),
			fieldtype: "Select",
			options: "\nActive\nSuspended",
			default: "Active",
		},
		{
			fieldname: "min_periods",
			label: __("Minimum Overdue Periods"),
			fieldtype: "Int",
			default: 0,
		},
		{
			fieldname: "premises",
			label: __("Premises"),
			fieldtype: "Link",
			options: "Premises",
		},
	],
};

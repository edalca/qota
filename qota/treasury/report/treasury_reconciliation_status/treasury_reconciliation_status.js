// Copyright (c) 2026, Edwin Carrillo and Contributors
// For license information, please see license.txt

frappe.query_reports["Treasury Reconciliation Status"] = {
	filters: [
		{
			fieldname: "enablement_cycle",
			label: __("Enablement Cycle"),
			fieldtype: "Link",
			options: "Treasury Enablement Cycle",
		},
		{
			fieldname: "from_date",
			label: __("From Posting Date"),
			fieldtype: "Date",
		},
		{
			fieldname: "to_date",
			label: __("To Posting Date"),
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
			fieldname: "record_type",
			label: __("Record Type"),
			fieldtype: "Select",
			options: "\nTreasury Reconciliation Item\nTreasury Reconciliation Operation\nTreasury Account Reconciliation",
		},
		{
			fieldname: "include_account_history",
			label: __("Include Previous Account Reconciliations"),
			fieldtype: "Check",
		},
	],
};

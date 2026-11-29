// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.query_reports["Billing Regularizations"] = {
	filters: [
		{ fieldname: "adjustment_debt", label: __("Adjustment Obligation"), fieldtype: "Link", options: "Debt Ledger Entry" },
		{ fieldname: "service_contract", label: __("Service Contract"), fieldtype: "Link", options: "Service Contract" },
		{ fieldname: "service_rate", label: __("Service Rate"), fieldtype: "Link", options: "Service Rate" },
		{ fieldname: "mode", label: __("Regularization Mode"), fieldtype: "Select", options: [
			"", "Period Exclusion", "Bill Replacement", "Billing Adjustment", "Debt Waiver",
		] },
		{ fieldname: "result", label: __("Execution Result"), fieldtype: "Select", options: [
			"", "Ready", "Processed", "No Economic Difference", "Closed Contract", "Historical Inconsistency",
			"Stale Preview", "Technical Error", "Reversed",
		] },
		{ fieldname: "from_date", label: __("From Date"), fieldtype: "Date" },
		{ fieldname: "to_date", label: __("To Date"), fieldtype: "Date" },
	],
};

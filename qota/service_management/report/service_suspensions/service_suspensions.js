// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.query_reports["Service Suspensions"] = {
	filters: [
		{
			fieldname: "status",
			label: __("Status"),
			fieldtype: "Select",
			options: [
				{ value: "All", label: __("All") },
				{ value: "Suspension Scheduled", label: __("Suspension Scheduled") },
				{ value: "Suspension Executed", label: __("Suspension Executed") },
				{ value: "Pending Reconnection Payment", label: __("Pending Reconnection Payment") },
				{ value: "Reconnection Scheduled", label: __("Reconnection Scheduled") },
				{ value: "Completed", label: __("Completed") },
				{ value: "Cancelled", label: __("Cancelled") },
				{ value: "Closed by Termination", label: __("Closed by Termination") },
				{ value: "Draft", label: __("Draft") },
			],
			default: "All",
		},
		{
			fieldname: "suspension_reason",
			label: __("Suspension Reason"),
			fieldtype: "Select",
			options: [
				"",
				{ value: "Arrears", label: __("Arrears") },
				{ value: "Subscriber Request", label: __("Subscriber Request") },
				{ value: "Infraction", label: __("Infraction") },
			],
		},
		{
			fieldname: "service_type",
			label: __("Service Type"),
			fieldtype: "Link",
			options: "Service Type",
		},
		{
			fieldname: "premises",
			label: __("Premises"),
			fieldtype: "Link",
			options: "Premises",
		},
	],

	get_datatable_options(options) {
		return { ...options, checkboxColumn: true };
	},

	onload: function (report) {
		report.page.add_inner_button(__("Print Selected"), function () {
			const checked = report.datatable?.rowmanager.getCheckedRows();
			if (!checked?.length) {
				frappe.msgprint(__("Select at least one suspension cycle to print."));
				return;
			}
			const names = checked.map((i) => report.data[i].cycle);
			names.forEach((name) => {
				const print_url = `/printview?doctype=Service+Status+Cycle&name=${encodeURIComponent(name)}&format=Service+Suspension+Notice&no_letterhead=0&_lang=es`;
				window.open(print_url, "_blank");
			});
		});
	},
};

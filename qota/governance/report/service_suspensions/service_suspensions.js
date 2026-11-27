// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.query_reports["Service Suspensions"] = {
	filters: [
		{
			fieldname: "status",
			label: __("Status"),
			fieldtype: "Select",
			options: "All\nSuspension Scheduled\nSuspension Executed\nPending Reconnection Payment\nReconnection Scheduled\nCompleted\nCancelled\nClosed by Termination\nDraft",
			default: "All",
		},
		{
			fieldname: "suspension_reason",
			label: __("Suspension Reason"),
			fieldtype: "Select",
			options: "\nArrears\nSubscriber Request\nInfraction",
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

	onload: function (report) {
		report.page.add_inner_button(__("Print Selected"), function () {
			const checked = report.datatable.rowmanager.getCheckedRows();
			if (!checked.length) {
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

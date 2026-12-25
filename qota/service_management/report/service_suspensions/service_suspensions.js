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
				{ value: "Reconnection Requested", label: __("Reconnection Requested") },
				{ value: "Pending Reconnection Payment", label: __("Pending Reconnection Payment") },
				{ value: "Reconnection Scheduled", label: __("Reconnection Scheduled") },
				{ value: "Completed", label: __("Completed") },
				{ value: "Cancelled", label: __("Cancelled", null, "Suspensions") },
				{ value: "Closed by Termination", label: __("Closed by Termination") },
			],
			default: "All",
		},
		{
			fieldname: "suspension_reason",
			label: __("Suspension Class"),
			fieldtype: "Select",
			options: [
				"",
				{ value: "Arrears", label: __("Arrears") },
				{ value: "Administrative", label: __("Administrative") },
			],
		},
		{
			fieldname: "administrative_reason", label: __("Administrative Reason"),
			fieldtype: "Link", options: "Suspension Reason",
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

	formatter(value, row, column, data, default_formatter) {
		if (value && ["cycle", "service_contract", "contract_service"].includes(column.fieldname)) {
			return frappe.format(value, column, { label: value }, data);
		}
		return default_formatter(value, row, column, data);
	},

	get_datatable_options(options) {
		return { ...options, checkboxColumn: true };
	},

	onload: function (report) {
		// Desk reuses the report instance. Limit this selection to this report's table.
		if (!report.get_validated_visible_indexes.suspension_selection) {
			const visible_indexes = report.get_validated_visible_indexes;
			report.get_validated_visible_indexes = function () {
				const visible = visible_indexes.call(this);
				if (this.report_name !== "Service Suspensions") return visible;
				const checked = this.datatable.rowmanager.getCheckedRows();
				if (!checked.length) return visible;
				const selected = new Set(checked.map(Number));
				const indexes = visible.filter((i) => selected.has(i));
				if (!indexes.length) frappe.throw(__("Select a visible suspension cycle."));
				return indexes;
			};
			report.get_validated_visible_indexes.suspension_selection = true;
		}
		report.page.add_inner_button(__("Print Selected"), function () {
			const checked = report.datatable?.rowmanager.getCheckedRows();
			if (!checked?.length) {
				frappe.msgprint(__("Select at least one suspension cycle to print."));
				return;
			}
			const selected = report.get_validated_visible_indexes().map((i) => report.data[i]);
			if (selected.some((row) => row.cancelled)) {
				frappe.msgprint(__("Remove cancelled cycles before printing suspension notices."));
				return;
			}
			const names = selected.map((row) => row.cycle);
			names.forEach((name) => {
				const print_url = `/printview?doctype=Service+Status+Cycle&name=${encodeURIComponent(name)}&format=Service+Suspension+Notice&no_letterhead=0&_lang=es`;
				window.open(print_url, "_blank");
			});
		});
	},
};

// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

function reset_customer_statement_pending_state(report) {
	if (report.last_ajax) {
		report.last_ajax.abort();
		report.last_ajax = null;
	}
	if (report.datatable) {
		report.datatable.destroy();
		report.datatable = null;
	}
	report.data = [];
	report.raw_data = null;
	report.columns = [];
	if (report.$report) report.$report.empty();
	if (report.$summary) report.$summary.empty().hide();
	if (report.$chart) report.$chart.empty().hide();
	if (report.$report_message) report.$report_message.empty().hide();
	report.toggle_report(false);
	report.hide_loading_screen();
	report.toggle_message(true, frappe.utils.escape_html(__("Service Contract is required.")));
}

frappe.query_reports["Customer Statement"] = {
	filters: [
		{
			fieldname: "service_contract",
			label: __("Service Contract"),
			fieldtype: "Link",
			options: "Service Contract",
			reqd: 1,
		},
		{
			fieldname: "from_date",
			label: __("From Date"),
			fieldtype: "Date",
		},
		{
			fieldname: "to_date",
			label: __("To Date"),
			fieldtype: "Date",
		},
	],
	onload(report) {
		if (report._qota_customer_statement_refresh_wrapped) {
			return;
		}
		const original_refresh = report.refresh.bind(report);
		report.refresh = function (...args) {
			if (this.report_name === "Customer Statement" && !this.get_filter_value("service_contract")) {
				reset_customer_statement_pending_state(this);
				return Promise.resolve();
			}
			return original_refresh(...args);
		};
		report._qota_customer_statement_refresh_wrapped = true;
	},
};

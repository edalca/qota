// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Billing Cycle", {
	onload: function (frm) {
		frappe.realtime.on("billing_cycle_finished", (data) => {
			if (data.name === frm.doc.name) {
				frm.reload_doc();
				frappe.msgprint({
					title: __("Process Completed"),
					indicator: "green",
					message: data.message,
				});
			}
		});

		if (frm.is_new() && !frm.doc.is_transition_cycle && !frm.doc.start_date) {
			frappe.call({
				method: "qota.billing.doctype.billing_cycle.billing_cycle.get_next_cycle_defaults",
				callback: function (r) {
					if (r.message) {
						frm.set_value("start_date", r.message.suggested_start_date);
						frm.set_value("end_date", r.message.suggested_end_date);
						if (!frm.doc.fiscal_month && r.message.suggested_month) {
							frm.set_value("fiscal_month", r.message.suggested_month);
						}
					}
				},
			});
		}
	},

	refresh: function (frm) {
		if (frm.doc.status === "Queue") {
			frm.set_intro(__("This cycle is currently being processed in the background."), "orange");
		}
		if (frm.doc.status === "Pending" && frm.doc.docstatus === 1) {
			frm.set_intro(__("This cycle has pending contracts. Resolve issues and click Process Pending Bills."), "blue");
			if (frm.doc.__onload && frm.doc.__onload.can_process_pending) {
				frm.add_custom_button(
					__("Process Pending Bills"),
					() => {
						frm.call({
							method: "process_pending_bills",
							doc: frm.doc,
							freeze: true,
							freeze_message: __("Processing pending contracts..."),
							callback: () => {
								frm.reload_doc();
							},
						});
					},
					__("Actions"),
				);
			}
		}

		if (!frm.is_new() && frm.doc.docstatus < 2) {
			frm.add_custom_button(
				__("Get Diagnostics"),
				function () {
					frm.events.run_diagnostics(frm);
				},
				__("Actions"),
			);
		}

		if (frm.doc.docstatus === 1 && ["Pending", "Completed"].includes(frm.doc.status)) {
			frm.add_custom_button(
				__("View Generated Bills"),
				function () {
					frappe.set_route("List", "Monthly Bill", {
						billing_cycle: frm.doc.name,
					});
				},
				__("View"),
			);
		}
	},

	after_save: function (frm) {
		if (frm.doc.docstatus === 0) {
			frm.events.run_diagnostics(frm);
		}
	},

	fiscal_month: function (frm) {
		if (!frm.doc.is_transition_cycle) {
			calculate_cycle_dates(frm);
		}
	},

	fiscal_year: function (frm) {
		if (!frm.doc.is_transition_cycle) {
			calculate_cycle_dates(frm);
		}
	},

	run_diagnostics: function (frm) {
		frappe.call({
			method: "get_billing_diagnostics",
			doc: frm.doc,
			freeze: true,
			freeze_message: __("Identifying billing gaps..."),
			callback: function () {
				frm.refresh_field("issues");
				if (frm.doc.issues && frm.doc.issues.length > 0) {
					frappe.msgprint({
						title: __("Diagnostics Finished"),
						indicator: "orange",
						message: __("Found {0} contracts with issues. Check Execution Issues.", [
							frm.doc.issues.length,
						]),
					});
				} else {
					frappe.show_alert({
						message: __("No issues detected. Ready for billing."),
						indicator: "green",
					});
				}
			},
		});
	},
});

async function calculate_cycle_dates(frm) {
	const { fiscal_year, fiscal_month } = frm.doc;
	if (!fiscal_year || !fiscal_month) return;
	const { message } = await frappe.call({
		method: "qota.billing.doctype.billing_cycle.billing_cycle.get_period_defaults",
		args: { fiscal_year, fiscal_month, use_cycle_continuity: 1 },
		type: "GET",
	});
	if (message && frm.doc.fiscal_year === fiscal_year && frm.doc.fiscal_month === fiscal_month) {
		await frm.set_value({ start_date: message.start_date, end_date: message.end_date });
	}
}

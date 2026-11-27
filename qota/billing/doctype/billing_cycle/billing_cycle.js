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
				method: "qota.billing.utils.get_next_cycle_defaults",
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
			if (
				frappe.user_roles.includes("System Manager") ||
				frappe.user_roles.includes("Billing Manager") ||
				frappe.user_roles.includes("Billing User")
			) {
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

		if (frm.doc.docstatus === 0) {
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
				frm.reload_doc();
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

function calculate_cycle_dates(frm) {
	frappe.call({
		method: "qota.billing.utils.get_next_cycle_defaults",
		callback: function (r) {
			if (r.message && r.message.has_existing_cycles) {
				frm.set_value("start_date", r.message.suggested_start_date);
				frm.set_value("end_date", r.message.suggested_end_date);
				return;
			}
			if (!frm.doc.fiscal_month || !frm.doc.fiscal_year) return;
			const start_day = (r.message && r.message.cycle_start_day) || 1;
			frappe.db.get_value("Billing Year", frm.doc.fiscal_year, "year_name").then((yr) => {
				if (!yr || !yr.message || !yr.message.year_name) return;
				const year = parseInt(yr.message.year_name, 10);
				const month_map = {
					January: 0, February: 1, March: 2, April: 3, May: 4, June: 5,
					July: 6, August: 7, September: 8, October: 9, November: 10, December: 11,
				};
				const m_idx = month_map[frm.doc.fiscal_month];
				if (m_idx === undefined) return;
				const s_dt = new Date(year, m_idx, start_day);
				const e_dt = new Date(year, m_idx + 1, start_day - 1);
				frm.set_value("start_date", frappe.datetime.obj_to_str(s_dt));
				frm.set_value("end_date", frappe.datetime.obj_to_str(e_dt));
			});
		},
	});
}

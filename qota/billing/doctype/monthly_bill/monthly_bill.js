// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Monthly Bill", {
	onload(frm) {
		frm.set_query("service_contract", function () {
			return {
				query: "qota.service_management.doctype.service_contract.service_contract.service_contract_query",
				filters: { docstatus: 1, status: ["in", ["Active", "Suspended"]] },
			};
		});
		frm.set_query("billing_cycle", function () {
			return { filters: { docstatus: ["!=", 2] } };
		});
	},

	refresh(frm) {
		if (window.qota && qota.utils && qota.utils.set_premises_description) {
			qota.utils.set_premises_description(frm);
		}
		if (frm.doc.docstatus === 0 && frm.doc.service_contract) {
			frm.add_custom_button(
				__("Calculate Breakdown"),
				() => {
					frm.save();
				},
				__("Actions"),
			);
		}
		if (frm.doc.docstatus === 1 && frappe.model.can_create("Billing Regularization")) {
			frappe.call({
				method: "qota.billing.doctype.billing_regularization.billing_regularization.contextual_actions",
				args: { doctype: frm.doctype, name: frm.doc.name },
			}).then(({ message }) => {
				for (const mode of message || []) {
					frm.add_custom_button(__(mode), () => frappe.new_doc("Billing Regularization", {
						mode, monthly_bill: frm.doc.name, service_contract: frm.doc.service_contract,
					}), __("Actions"));
				}
			});
		}
	},

	billing_cycle(frm) {
		if (!frm.doc.billing_cycle) return;
		frappe.db
			.get_value("Billing Cycle", frm.doc.billing_cycle, [
				"start_date",
				"end_date",
				"fiscal_year",
				"fiscal_month",
			])
			.then((r) => {
				if (r.message) {
					frm.set_value("fiscal_year", r.message.fiscal_year);
					frm.set_value("fiscal_month", r.message.fiscal_month);
					frm.set_value("start_date", r.message.start_date);
					frm.set_value("end_date", r.message.end_date);
				}
			});
	},

	fiscal_month(frm) {
		if (!frm.doc.billing_cycle) set_service_period(frm);
	},

	fiscal_year(frm) {
		if (!frm.doc.billing_cycle) set_service_period(frm);
	},

	premises(frm) {
		if (window.qota && qota.utils && qota.utils.set_premises_description) {
			qota.utils.set_premises_description(frm);
		}
	},
});

function set_service_period(frm) {
	if (!frm.doc.fiscal_month || !frm.doc.fiscal_year) return;
	frappe.db.get_single_value("Billing Settings", "cycle_start_day").then((start_day) => {
		const s_day = cint(start_day || 1);
		frappe.db.get_value("Billing Year", frm.doc.fiscal_year, "year_name").then((yr) => {
			if (!yr || !yr.message || !yr.message.year_name) return;
			const year = parseInt(yr.message.year_name, 10);
			const month_map = {
				January: 0, February: 1, March: 2, April: 3, May: 4, June: 5,
				July: 6, August: 7, September: 8, October: 9, November: 10, December: 11,
			};
			const month_index = month_map[frm.doc.fiscal_month];
			if (month_index === undefined) return;
			const start_date = frappe.datetime.obj_to_str(new Date(year, month_index, s_day));
			const end_date = frappe.datetime.obj_to_str(new Date(year, month_index + 1, s_day - 1));
			frm.set_value("start_date", start_date);
			frm.set_value("end_date", end_date);
		});
	});
}

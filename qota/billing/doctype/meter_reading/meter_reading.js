// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Meter Reading", {
	onload: function (frm) {
		frm.set_query("contract_service", function () {
			const filters = {
				billing_basis: "Metered",
				status: ["in", ["Active", "Suspended"]],
			};
			if (frm.doc.service_contract) {
				filters.service_contract = frm.doc.service_contract;
			}
			return { filters };
		});

		frm.set_query("billing_cycle", function () {
			return { filters: { docstatus: ["!=", 2] } };
		});
	},

	contract_service: function (frm) {
		if (!frm.doc.contract_service) return;
		frappe.db
			.get_value("Contract Service", frm.doc.contract_service, [
				"service_contract",
				"service_type",
				"meter_id",
				"initial_reading",
				"meter_max_reading",
			])
			.then((res) => {
				const cs = res.message;
				if (!cs) return;
				if (cs.service_contract && frm.doc.service_contract !== cs.service_contract) {
					frm.set_value("service_contract", cs.service_contract);
				}
				frm.set_value("service_type", cs.service_type || "");
				if (!frm.doc.meter_id) {
					frm.set_value("meter_id", cs.meter_id || "");
				}
				frm.set_value("meter_max_reading", flt(cs.meter_max_reading || 0));

				frappe.call({
					method: "frappe.client.get_value",
					args: {
						doctype: "Meter Reading",
						filters: { contract_service: frm.doc.contract_service, docstatus: 1 },
						fieldname: "current_reading",
						order_by: "reading_date desc, creation desc",
					},
					callback: function (r) {
						if (r.message && r.message.current_reading !== undefined) {
							frm.set_value("previous_reading", flt(r.message.current_reading));
						} else {
							frm.set_value("previous_reading", flt(cs.initial_reading || 0));
						}
						calculate_consumption(frm);
					},
				});
			});
	},

	current_reading: function (frm) {
		calculate_consumption(frm);
	},

	previous_reading: function (frm) {
		calculate_consumption(frm);
	},

	is_rollover: function (frm) {
		calculate_consumption(frm);
	},

	reading_type: function (frm) {
		calculate_consumption(frm);
	},

	premises: function (frm) {
		if (window.qota && qota.utils && qota.utils.set_premises_description) {
			qota.utils.set_premises_description(frm);
		}
	},
});

function calculate_consumption(frm) {
	if (frm.doc.current_reading == null || frm.doc.previous_reading == null) return;
	if (["Initial", "Meter Replacement Initial"].includes(frm.doc.reading_type)) {
		frm.set_value("consumption", 0);
		frm.set_df_property("consumption", "description", "");
		return;
	}
	const curr = flt(frm.doc.current_reading);
	const prev = flt(frm.doc.previous_reading);
	const max_val = flt(frm.doc.meter_max_reading || 0);

	if (curr >= prev) {
		frm.set_value("consumption", curr - prev);
		frm.set_df_property("consumption", "description", "");
	} else if (frm.doc.is_rollover && max_val > 0 && curr >= 0 && prev <= max_val) {
		frm.set_value("consumption", max_val - prev + curr);
		frm.set_df_property("consumption", "description", __("Calculated via odometer rollover."));
	} else {
		frm.set_value("consumption", curr - prev);
		frm.set_df_property(
			"consumption",
			"description",
			__("Decreasing reading requires Odometer Rollover with Reason or Meter Replacement."),
		);
	}
}

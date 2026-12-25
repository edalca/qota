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
		frappe.call({
			type: "GET",
			method: "qota.billing.doctype.meter_reading.meter_reading.get_meter_reading_defaults",
			args: { contract_service: frm.doc.contract_service },
			callback: function (r) {
				const defaults = r.message;
				if (!defaults) return;
				if (defaults.service_contract && frm.doc.service_contract !== defaults.service_contract) {
					frm.set_value("service_contract", defaults.service_contract);
				}
				frm.set_value("service_type", defaults.service_type || "");
				if (!frm.doc.meter_id) {
					frm.set_value("meter_id", defaults.meter_id || "");
				}
				frm.set_value("meter_max_reading", flt(defaults.meter_max_reading || 0));
				frm.set_value("previous_reading", flt(defaults.previous_reading || 0));
				calculate_consumption(frm);
			},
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

	exception_reason: calculate_consumption,

	reading_type: function (frm) {
		calculate_consumption(frm);
	},

	premises: function (frm) {
		if (window.qota && qota.utils && qota.utils.set_premises_description) {
			qota.utils.set_premises_description(frm);
		}
	},
});

async function calculate_consumption(frm) {
	const {
		current_reading, previous_reading, meter_max_reading, reading_type, is_rollover, exception_reason,
	} = frm.doc;
	if (current_reading == null || previous_reading == null) return;
	const doc = frm.doc;
	const revision = frm.meter_preview_revision = (frm.meter_preview_revision || 0) + 1;
	const { message } = await frappe.call({
		method: "qota.billing.doctype.meter_reading.meter_reading.preview_meter_consumption",
		args: { current_reading, previous_reading, meter_max_reading, reading_type, is_rollover, exception_reason },
		type: "GET",
	});
	if (frm.doc !== doc || frm.meter_preview_revision !== revision || !message) return;
	await frm.set_value("consumption", message.consumption);
	frm.set_df_property("consumption", "description", message.description);
}

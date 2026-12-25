// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

const qota_subscriber_phone = { legacy: "primary_phone", region: "primary_phone_region", national: "primary_phone", e164: "primary_phone_e164" };

frappe.ui.form.on("Subscriber", {
	onload: (frm) => qota.phone_capture.setup(frm, qota_subscriber_phone),
	primary_phone_region: (frm) => qota.phone_capture.preview(frm, qota_subscriber_phone),
	primary_phone: (frm) => qota.phone_capture.preview(frm, qota_subscriber_phone),
	refresh: function (frm) {
		qota.phone_capture.warning(frm, qota_subscriber_phone);
		frm.set_query("legal_representative", function () {
			return { filters: { subscriber_type: "Natural Person" } };
		});
		handle_id_logic(frm);
	},

	subscriber_type: function (frm) {
		handle_id_logic(frm);
	},

	id_type: function (frm) {
		handle_id_logic(frm);
	},

});

async function handle_id_logic(frm) {
	const { subscriber_type, id_type } = frm.doc;
	if (!subscriber_type) return;
	const { message } = await frappe.call({
		method: "qota.service_management.doctype.subscriber.subscriber.get_subscriber_identity_form",
		args: { subscriber_type, id_type },
		type: "GET",
	});
	if (!message || frm.doc.subscriber_type !== subscriber_type || frm.doc.id_type !== id_type) return;
	frm.set_df_property("id_type", "options", message.options);
	frm.set_df_property("id_number", "max_length", message.max_length);
	if (frm.doc.docstatus !== 0 || !frm.perm[0]?.write) return;
	if (message.id_type && message.id_type !== id_type) await frm.set_value("id_type", message.id_type);
	await frm.set_value({ is_honduran: message.is_honduran, is_resident: message.is_resident });
}

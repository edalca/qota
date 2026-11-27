// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Service Charge Type", {
	refresh(frm) {
		const isNative = Boolean(frm.doc.is_native_concept);
		frm.set_df_property("charge_category", "read_only", isNative || !frm.is_new() ? 1 : 0);
		if (isNative) {
			frm.set_df_property("is_active", "read_only", 1);
		}
	},
	charge_category(frm) {
		if (frm.doc.charge_category !== "Fine" && frm.doc.allows_infraction_suspension) {
			frm.set_value("allows_infraction_suspension", 0);
		}
	},
});

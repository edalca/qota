// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Treasury Settings", {
	refresh(frm) {
		frm.set_df_property("current_enablement_cycle", "read_only", 1);
	},
});

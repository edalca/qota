// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Premises", {
	refresh: function (frm) {
		if (!frm.is_new()) {
			["sector", "block", "house_number"].forEach((f) => {
				frm.set_df_property(f, "read_only", 1);
			});
		}
	},
});

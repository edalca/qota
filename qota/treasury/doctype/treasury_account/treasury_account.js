// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Treasury Account", {
	refresh(frm) {
		frm.set_df_property("account_type", "read_only", !frm.is_new());
	},

	account_type(frm) {
		if (frm.doc.account_type !== "Bank") {
			frm.set_value("bank_name", "");
			frm.set_value("account_reference", "");
		}
	},
});

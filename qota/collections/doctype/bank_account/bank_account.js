// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Bank Account", {
	refresh(frm) {
		const is_saved = !frm.is_new();
		frm.set_df_property("bank_name", "read_only", is_saved ? 1 : 0);
		frm.set_df_property("account_number", "read_only", is_saved ? 1 : 0);
		frm.set_df_property("currency", "read_only", 1);
	},
});

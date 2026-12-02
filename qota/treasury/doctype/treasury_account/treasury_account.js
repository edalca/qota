// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Treasury Account", {
	setup(frm) {
		frm.set_query("user", "account_permissions", () => ({
			filters: { enabled: 1 },
		}));
	},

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

frappe.ui.form.on("Treasury Account Permission", {
	can_initialize_balance(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (row && row.can_initialize_balance) {
			frappe.model.set_value(cdt, cdn, "can_view", 1);
		}
	},
});

// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("POS Terminal", {
	refresh(frm) {
		frm.set_query("bank_account", () => ({
			filters: { enabled: 1 },
		}));
	},
});

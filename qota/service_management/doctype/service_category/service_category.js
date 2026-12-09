// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Service Category", {
	setup(frm) {
		frm.set_query("service_type", "members", () => ({
			filters: { is_active: 1 },
		}));
	},
});

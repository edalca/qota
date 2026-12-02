// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Collection Point", {
	setup(frm) {
		frm.set_query("collection_user", "assigned_users", () => ({
			filters: { enabled: 1 },
		}));
	},

	access_mode(frm) {
		if (frm.doc.access_mode === "Open Access" && (frm.doc.assigned_users || []).length > 0) {
			frm.clear_table("assigned_users");
			frm.refresh_field("assigned_users");
		}
	},
});

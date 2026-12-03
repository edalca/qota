// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Collection Point", {
	setup(frm) {
		frm.set_query("collection_user", "assigned_users", () => ({
			filters: { enabled: 1 },
		}));
	},

	refresh(frm) {
		const is_persisted = !frm.is_new();
		frm.set_df_property("point_name", "read_only", is_persisted ? 1 : 0);
		frm.set_df_property("location", "read_only", is_persisted ? 1 : 0);
	},

	access_mode(frm) {
		if (frm.doc.access_mode === "Open Access" && (frm.doc.assigned_users || []).length > 0) {
			frm.clear_table("assigned_users");
			frm.refresh_field("assigned_users");
		}
	},
});

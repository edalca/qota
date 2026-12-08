// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Treasury Period Lock", {
	refresh(frm) {
		if (frm.is_new()) {
			frm.enable_save();
			return;
		}

		frm.disable_save();
		for (const field of ["from_date", "to_date", "reason"]) {
			frm.set_df_property(field, "read_only", 1);
		}
		if (frm.doc.status !== "Active" || !frm.has_perm("write")) return;

		frm.add_custom_button(__("Release Period Lock"), () => {
			frappe.prompt(
				{ fieldname: "reason", fieldtype: "Small Text", label: __("Release Reason"), reqd: 1 },
				({ reason }) =>
					frm.call("release_period_lock", { reason }).then(() => frm.reload_doc()),
				__("Release Period Lock"),
				__("Release")
			);
		});
	},
});

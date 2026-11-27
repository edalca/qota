// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Debt Ledger Entry", {
	refresh(frm) {
		frm.set_read_only();
		frm.disable_save();
		frm.page.clear_secondary_action();

		if (frm.doc.status === "Paid") {
			frm.page.set_indicator(__("Paid"), "green");
		} else if (frm.doc.status === "Partially Paid") {
			frm.page.set_indicator(__("Partially Paid"), "orange");
		} else {
			frm.page.set_indicator(__("Unpaid"), "red");
		}
	},
});

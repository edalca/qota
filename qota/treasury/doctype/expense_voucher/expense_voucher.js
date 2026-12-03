// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Expense Voucher", {
	refresh(frm) {
		frm.disable_save();
		frm.set_read_only();
	},
});

// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Advance Ledger Entry", {
	refresh(frm) {
		frm.disable_save();
		frm.set_intro(
			__("Advance Ledger Entries are immutable FIFO records managed automatically by Collections operations."),
			"blue",
		);
	},
});

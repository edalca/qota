// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Collections Settings", {
	refresh(frm) {
		frm.set_intro(
			__(
				"Configure partial payments, cash change calculation, and debt refinancing policies."
			),
			"blue",
		);
	},
});

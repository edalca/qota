// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Payment Receipt Adjustment", {
	refresh(frm) {
		frm.set_query("payment_receipt", () => ({
			filters: { docstatus: 1, status: "Paid" },
		}));
	},
});

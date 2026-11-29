// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Collections Settings", {
	refresh(frm) {
		frm.set_intro(
			__(
				"Configure payment, balance transfer, and debt refinancing policies."
			),
			"blue",
		);
	},
	allow_balance_transfer(frm) {
		if (!frm.doc.allow_balance_transfer) {
			return frm.set_value({
				allow_own_contract_transfer: 0,
				allow_third_party_transfer: 0,
				allow_partial_balance_transfer: 0,
			});
		}
	},
	allow_own_contract_transfer: clear_partial_transfer_without_destinations,
	allow_third_party_transfer: clear_partial_transfer_without_destinations,
	validate(frm) {
		if (frm.doc.allow_balance_transfer && !frm.doc.allow_own_contract_transfer && !frm.doc.allow_third_party_transfer) {
			frappe.throw(__("Select at least one allowed destination for balance transfers."));
		}
	},
});

function clear_partial_transfer_without_destinations(frm) {
	if (!frm.doc.allow_own_contract_transfer && !frm.doc.allow_third_party_transfer) {
		return frm.set_value("allow_partial_balance_transfer", 0);
	}
}

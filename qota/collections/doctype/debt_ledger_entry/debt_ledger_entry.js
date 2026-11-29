// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Debt Ledger Entry", {
	refresh(frm) {
		frm.set_read_only();
		frm.disable_save();
		frm.page.clear_secondary_action();

		if (frm.doc.status === "Cancelled") {
			frm.page.set_indicator(__("Cancelled"), "grey");
		} else if (frm.doc.status === "Paid") {
			frm.page.set_indicator(__("Paid"), "green");
		} else if (frm.doc.status === "Partially Paid") {
			frm.page.set_indicator(__("Partially Paid"), "orange");
		} else {
			frm.page.set_indicator(__("Unpaid"), "red");
		}
		if (frm.doc.entry_type === "Regularization Adjustment" && frappe.model.can_read("Billing Regularization")) {
			frm.add_custom_button(__("Billing Regularizations"), () => {
				frappe.set_route("query-report", "Billing Regularizations", { adjustment_debt: frm.doc.name });
			}, __("Actions"));
		}
		if (frm.doc.outstanding_amount > 0 && frappe.model.can_create("Billing Regularization")) {
			frappe.call({
				method: "qota.billing.doctype.billing_regularization.billing_regularization.contextual_actions",
				args: { doctype: frm.doctype, name: frm.doc.name },
			}).then(({ message }) => {
				if (message?.includes("Debt Waiver")) {
					frm.add_custom_button(__("Debt Waiver"), () => frappe.new_doc("Billing Regularization", {
						mode: "Debt Waiver", debt_ledger_entry: frm.doc.name,
						service_contract: frm.doc.service_contract,
					}), __("Actions"));
				}
			});
		}
	},
});

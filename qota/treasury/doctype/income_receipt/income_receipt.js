// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Income Receipt", {
	setup(frm) {
		frm.set_query("income_category", () => ({ filters: { is_active: 1 } }));
		frm.set_query("treasury_beneficiary", () => ({ filters: { enabled: 1 } }));
		frm.set_query("treasury_account", () => {
			const bankOnly = ["Bank Transfer", "Bank Deposit", "Card"].includes(frm.doc.payment_method);
			return {
				filters: {
					enabled: 1,
					...(bankOnly ? { account_type: "Bank" } : {}),
				},
			};
		});
	},

	before_cancel(frm) {
		frappe.validated = false;
		return new Promise((resolve) => {
			let submitted = false;
			const dialog = new frappe.ui.Dialog({
				title: __("Cancel Income Receipt"),
				fields: [
					{
						fieldname: "reason",
						fieldtype: "Small Text",
						label: __("Cancellation Reason"),
						reqd: 1,
					},
				],
				primary_action_label: __("Cancel Receipt"),
				async primary_action(values) {
					const reason = (values.reason || "").trim();
					if (!reason) {
						frappe.msgprint(__("Cancellation Reason is required."));
						return;
					}
					submitted = true;
					dialog.hide();
					try {
						await frappe.call({
							method: "qota.treasury.doctype.income_receipt.income_receipt.cancel_income_receipt_with_reason",
							type: "POST",
							args: {
								receipt_name: frm.doc.name,
								cancellation_reason: reason,
							},
							freeze: true,
						});
						await frm.reload_doc();
					} finally {
						frappe.validated = false;
						resolve();
					}
				},
				onhide() {
					if (!submitted) resolve();
				},
			});
			dialog.show();
		});
	},
});

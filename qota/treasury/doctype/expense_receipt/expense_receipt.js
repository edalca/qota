// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Expense Receipt", {
	setup(frm) {
		frm.set_query("expense_category", () => ({ filters: { is_active: 1 } }));
		frm.set_query("treasury_beneficiary", () => ({ filters: { enabled: 1 } }));
		frm.set_query("fund_advance", () => ({
			filters: { docstatus: 1, pending_amount: [">", 0] },
		}));
		frm.set_query("treasury_account", () => ({
			filters: {
				enabled: 1,
				account_type: frm.doc.payment_method === "Cash" ? "Main Cash" : "Bank",
			},
		}));
	},
	funding_source_type(frm) {
		if (frm.doc.funding_source_type === "Fund Advance") {
			frm.set_value("treasury_account", null);
		} else {
			frm.set_value("fund_advance", null);
		}
	},
	async fund_advance(frm) {
		if (!frm.doc.fund_advance || frm.doc.funding_source_type !== "Fund Advance") return;
		const name = frm.doc.fund_advance;
		const result = await frappe.db.get_value("Fund Advance", name, "treasury_beneficiary");
		if (frm.doc.fund_advance === name && result.message?.treasury_beneficiary) {
			frm.set_value("treasury_beneficiary", result.message.treasury_beneficiary);
		}
	},

	before_cancel(frm) {
		frappe.validated = false;
		return new Promise((resolve) => {
			let submitted = false;
			const dialog = new frappe.ui.Dialog({
				title: __("Cancel Expense Receipt"),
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
							method: "qota.treasury.doctype.expense_receipt.expense_receipt.cancel_expense_receipt_with_reason",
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

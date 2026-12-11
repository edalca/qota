// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Fund Advance", {
	setup(frm) {
		frm.set_query("treasury_beneficiary", () => ({ filters: { enabled: 1 } }));
		frm.set_query("origin_name", () => ({
			filters: {
				enabled: 1,
				allow_fund_advances: 1,
				...(frm.doc.origin_type === "Treasury Account" ? { account_type: "Main Cash" } : {}),
			},
		}));
	},
	origin_type(frm) {
		frm.set_value("origin_name", null);
	},
	refresh(frm) {
		frm.set_df_property("treasury_beneficiary", "read_only", !frm.is_new());
		if (frm.doc.docstatus === 1 && frm.doc.pending_amount > 0 && !frm.doc.complement_for) {
			if (frappe.model.can_create("Fund Settlement")) {
				frm.add_custom_button(__("Fund Settlement"), () => frappe.new_doc("Fund Settlement", {
					fund_advance: frm.doc.name,
				}), __("Create"));
			}
			if (frappe.model.can_create("Expense Receipt")) {
				frm.add_custom_button(__("Expense Receipt"), () => frappe.new_doc("Expense Receipt", {
					funding_source_type: "Fund Advance",
					fund_advance: frm.doc.name,
					treasury_beneficiary: frm.doc.treasury_beneficiary,
				}), __("Create"));
			}
		}
	},
	before_cancel(frm) {
		frappe.validated = false;
		frappe.prompt([{ fieldname: "reason", fieldtype: "Small Text", label: __("Cancellation Reason"), reqd: 1 }],
			async ({ reason }) => {
				await frappe.call({
					method: "qota.treasury.doctype.fund_advance.fund_advance.cancel_fund_advance",
					args: { advance_name: frm.doc.name, reason },
					freeze: true,
				});
				await frm.reload_doc();
			}, __("Cancel Fund Advance"), __("Cancel Fund Advance"));
	},
});

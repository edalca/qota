// Copyright (c) 2026, Edwin Carrillo and Contributors
// For license information, please see license.txt

const accountReconciliationReferences = [
	"Income Receipt",
	"Expense Receipt",
	"Treasury Transfer",
	"Payment Verification",
	"Treasury Reconciliation Item",
	"Treasury Reconciliation Operation",
];

async function setCountMode(frm) {
	if (frm.doc.docstatus !== 0 || !frm.doc.target_name) return;
	const { target_type, target_name } = frm.doc;
	const account = target_type === "Treasury Account"
		? await frappe.db.get_value(target_type, target_name, "account_type")
		: null;
	const mode = account?.message?.account_type === "Bank"
		? "Total Amount"
		: await frappe.db.get_single_value("Treasury Settings", "cash_count_mode");
	if (frm.doc.target_type === target_type && frm.doc.target_name === target_name) {
		await frm.set_value("count_mode", mode || "Total Amount");
	}
}

frappe.ui.form.on("Treasury Account Reconciliation", {
	setup(frm) {
		frm.set_query("reference_doctype", "items", () => ({
			filters: { name: ["in", accountReconciliationReferences] },
		}));
		frm.set_query("denomination", "denominations", () => ({
			filters: { is_active: 1, ...(frm.doc.currency ? { currency: frm.doc.currency } : {}) },
		}));
	},

	refresh(frm) {
		frm.toggle_enable("observed_balance", frm.doc.docstatus === 0 && frm.doc.count_mode !== "By Denomination");
		if (frm.is_new()) return setCountMode(frm);
	},

	target_type(frm) {
		frm.set_value("target_name", null);
	},

	target_name: setCountMode,

	count_mode(frm) {
		frm.toggle_enable("observed_balance", frm.doc.docstatus === 0 && frm.doc.count_mode !== "By Denomination");
	},

	before_cancel(frm) {
		frappe.validated = false;
		return new Promise((resolve) => {
			let submitted = false;
			const dialog = new frappe.ui.Dialog({
				title: __("Cancel Treasury Account Reconciliation"),
				fields: [
					{
						fieldname: "reason",
						fieldtype: "Small Text",
						label: __("Cancellation Reason"),
						reqd: 1,
					},
				],
				primary_action_label: __("Cancel"),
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
							method: "qota.treasury.doctype.treasury_account_reconciliation.treasury_account_reconciliation.cancel_account_reconciliation_with_reason",
							type: "POST",
							args: { reconciliation_name: frm.doc.name, cancellation_reason: reason },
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

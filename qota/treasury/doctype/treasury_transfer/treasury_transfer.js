// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

const transferMethod = "qota.treasury.doctype.treasury_transfer.treasury_transfer.";

function openTransferDecision(frm, label, method, fields) {
	frappe.prompt(
		fields,
		(values) =>
			frappe
				.call({
					method: transferMethod + method,
					args: { name: frm.doc.name, ...values },
					freeze: true,
				})
				.then(() => frm.reload_doc()),
		label,
		label
	);
}

frappe.ui.form.on("Treasury Transfer", {
	async refresh(frm) {
		if (frm.doc.docstatus !== 1) return;
		frm.page.clear_primary_action();
		if (frm.doc.status !== "Pending Receipt") return;

		const { message: actions } = await frappe.call({
			method: transferMethod + "get_transfer_actions",
			args: { name: frm.doc.name },
			type: "GET",
		});
		if (frm.doc.status !== "Pending Receipt") return;

		const reasonField = {
			fieldname: "reason",
			fieldtype: "Small Text",
			label: __("Reason"),
			reqd: 1,
		};
		if (actions?.Received) {
			frm.add_custom_button(__("Accept Receipt"), () =>
				openTransferDecision(frm, __("Accept Receipt"), "accept_transfer", [
					{
						fieldname: "received_amount",
						fieldtype: "Currency",
						options: frm.doc.currency,
						label: __("Amount Actually Received"),
						reqd: 1,
					},
				])
			);
		}
		if (actions?.Rejected) {
			frm.add_custom_button(__("Reject Transfer"), () =>
				openTransferDecision(frm, __("Reject Transfer"), "reject_transfer", [reasonField])
			);
		}
		if (actions?.Cancelled) {
			frm.add_custom_button(__("Cancel Request"), () =>
				openTransferDecision(frm, __("Cancel Request"), "cancel_pending_transfer", [
					reasonField,
					{
						fieldname: "custody_confirmed",
						fieldtype: "Check",
						label: __("The funds remain in the custody of the origin"),
						reqd: 1,
					},
				])
			);
		}
	},
});

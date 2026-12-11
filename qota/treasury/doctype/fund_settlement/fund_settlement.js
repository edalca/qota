// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

const fund_settlement_rpc = "qota.treasury.doctype.fund_settlement.fund_settlement";

frappe.ui.form.on("Fund Settlement", {
	setup(frm) {
		frm.set_query("fund_advance", () => ({
			filters: [["docstatus", "=", 1], ["pending_amount", ">", 0], ["complement_for", "is", "not set"]],
		}));
		frm.set_query("expense_receipt", "expenses", () => ({
			filters: [
				["docstatus", "=", 1],
				["funding_source_type", "=", "Fund Advance"],
				["fund_advance", "in", [frm.doc.fund_advance, frm.doc.complementary_advance].filter(Boolean)],
				["fund_settlement", "is", "not set"],
			],
		}));
		frm.set_query("return_destination_name", () => ({
			filters: {
				enabled: 1,
				...(frm.doc.return_destination_type === "Treasury Account" ? { account_type: "Main Cash" } : {}),
			},
		}));
	},
	settlement_type(frm) {
		frm.set_df_property("settlement_amount", "read_only", frm.doc.settlement_type !== "Partial");
	},
	return_destination_type(frm) {
		frm.set_value("return_destination_name", null);
	},
	refresh(frm) {
		frm.trigger("settlement_type");
		frm.set_df_property("fund_advance", "read_only", !frm.is_new());
		if (frm.is_new() || frm.doc.docstatus !== 0 || frm.is_dirty()) return;
		if (frm.doc.complement_required > 0 && frm.perm?.[0]?.write) {
			frm.add_custom_button(__("Complementary Fund Advance"), async () => {
				if (frm.is_dirty()) {
					frappe.msgprint(__("Save the Fund Settlement before requesting its complementary advance."));
					return;
				}
				const result = await frappe.call({
					method: `${fund_settlement_rpc}.request_complementary_advance`,
					args: { settlement_name: frm.doc.name },
					freeze: true,
				});
				frappe.set_route("Form", "Fund Advance", result.message);
			});
		}
		if (frm.doc.return_amount > 0 && frm.perm?.[0]?.submit) {
			frm.page.set_primary_action(__("Receive Return and Submit"), () => {
				if (frm.is_dirty()) {
					frappe.msgprint(__("Save the Fund Settlement before confirming the return."));
					return;
				}
				frappe.prompt([{
					fieldname: "received_amount", fieldtype: "Currency", label: __("Amount Received"),
					options: frm.doc.currency, reqd: 1,
					description: __("Enter the amount actually received at the selected destination."),
				}], async ({ received_amount }) => {
					await frappe.call({
						method: `${fund_settlement_rpc}.receive_return_and_submit`,
						args: { settlement_name: frm.doc.name, received_amount },
						freeze: true,
					});
					await frm.reload_doc();
				}, __("Confirm Fund Return"), __("Receive Return and Submit"));
			});
		}
	},
	before_cancel(frm) {
		frappe.validated = false;
		frappe.prompt([{ fieldname: "reason", fieldtype: "Small Text", label: __("Cancellation Reason"), reqd: 1 }],
			async ({ reason }) => {
				await frappe.call({
					method: `${fund_settlement_rpc}.cancel_fund_settlement`,
					args: { settlement_name: frm.doc.name, reason },
					freeze: true,
				});
				await frm.reload_doc();
			}, __("Cancel Fund Settlement"), __("Cancel Fund Settlement"));
	},
});

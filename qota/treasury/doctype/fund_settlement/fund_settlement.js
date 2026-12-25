// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

const fund_settlement_rpc = "qota.treasury.doctype.fund_settlement.fund_settlement";

// Monetary inputs are already in currency precision. Sum whole minor units.
function preview_settlement(frm) {
	const doc = frm.doc;
	if (doc.docstatus !== 0) return;
	const precision = doc.currency_precision ?? 2;
	const factor = 10 ** precision;
	const units = (value) => Math.round(flt(value, precision) * factor);
	const total = (doc.expenses || []).reduce((sum, row) => sum + units(row.amount), 0);
	if (doc.settlement_type === "Total") doc.settlement_amount = doc.pending_before_settlement || 0;
	const difference = units(doc.settlement_amount) - total;
	doc.expense_total = total / factor;
	doc.difference_amount = difference / factor;
	doc.return_amount = Math.max(0, difference) / factor;
	doc.complement_required = Math.max(0, -difference) / factor;
	if (!doc.return_amount) clear_return(frm);
	["settlement_amount", "expense_total", "difference_amount", "return_amount", "complement_required"].forEach((field) => frm.refresh_field(field));
	frm.layout.refresh_dependency();
}

function clear_return(frm) {
	for (const key of ["return_destination_type", "return_destination_name", "return_reference", "return_attachment"]) {
		if (frm.doc[key]) frm.set_value(key, null);
	}
}

async function load_pending_balance(frm) {
	const doc = frm.doc;
	const name = doc.fund_advance;
	if (!name) return;
	const { message } = await frappe.db.get_value("Fund Advance", name,
		["pending_amount", "currency", "currency_precision", "treasury_beneficiary"]);
	if (frm.doc !== doc || doc.fund_advance !== name || !message || doc.docstatus !== 0) return;
	doc.pending_before_settlement = message.pending_amount;
	doc.currency = message.currency;
	doc.currency_precision = message.currency_precision;
	doc.treasury_beneficiary = message.treasury_beneficiary;
	["pending_before_settlement", "currency", "currency_precision", "treasury_beneficiary"].forEach((field) => frm.refresh_field(field));
	preview_settlement(frm);
}

frappe.ui.form.on("Fund Settlement Expense", {
	async expense_receipt(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		const name = row.expense_receipt;
		row.amount = 0;
		if (name) {
			const { message } = await frappe.db.get_value("Expense Receipt", name, ["amount", "currency"]);
			if (!frm.doc.expenses.includes(row) || row.expense_receipt !== name) return;
			row.amount = message?.amount || 0;
			row.currency = message?.currency;
		}
		frm.refresh_field("expenses");
		preview_settlement(frm);
	},
	expenses_add: preview_settlement,
	expenses_remove: preview_settlement,
});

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
	fund_advance(frm) {
		frm.clear_table("expenses");
		frm.refresh_field("expenses");
		clear_return(frm);
		frm.doc.pending_before_settlement = frm.doc.settlement_amount = 0;
		frm.doc.treasury_beneficiary = null;
		["pending_before_settlement", "treasury_beneficiary"].forEach((field) => frm.refresh_field(field));
		preview_settlement(frm);
		return load_pending_balance(frm);
	},
	settlement_amount: preview_settlement,
	settlement_type(frm) {
		frm.set_df_property("settlement_amount", "read_only", frm.doc.settlement_type !== "Partial");
		preview_settlement(frm);
	},
	return_destination_type(frm) {
		frm.set_value("return_destination_name", null);
	},
	refresh(frm) {
		frm.set_df_property("settlement_amount", "read_only", frm.doc.settlement_type !== "Partial");
		if (frm.doc.docstatus === 0 && frm.doc.fund_advance) load_pending_balance(frm);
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
						args: { settlement_name: frm.doc.name, received_amount, expected_modified: frm.doc.modified },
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

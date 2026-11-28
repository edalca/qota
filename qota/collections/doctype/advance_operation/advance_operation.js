// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Advance Operation", {
	setup(frm) {
		frm.set_query("service_contract", () => ({
			filters: { docstatus: 1, status: "Active" },
		}));
		frm.set_query("destination_contract", () => ({
			filters: { docstatus: 1, status: "Active", name: ["!=", frm.doc.service_contract || ""] },
		}));
		frm.set_query("debt_ledger_entry", "allocations", () => ({
			filters: {
				service_contract: frm.doc.service_contract || "",
				docstatus: ["!=", 2],
				is_reserved: 0,
				outstanding_amount: [">", 0],
				entry_type: ["in", [
					"Connection Fee", "Reconnection Fee", "Service Fine", "Surcharge",
					"Refinancing Installment", "Payment Difference",
				]],
			},
		}));
	},

	refresh(frm) {
		frm.toggle_enable("amount", frm.doc.docstatus === 0 && frm.doc.operation_type !== "Application");
	},

	operation_type(frm) {
		frm.trigger("refresh");
		update_application_amounts(frm);
	},

	async service_contract(frm) {
		if (frm.doc.docstatus !== 0) return;
		const contract = frm.doc.service_contract;
		frm.clear_table("allocations");
		frm.refresh_field("allocations");
		await frm.set_value("available_balance_snapshot", 0);
		if (contract) {
			const { message } = await frappe.call({
				method: "qota.collections.doctype.advance_operation.advance_operation.get_advance_operation_balance",
				args: { service_contract: contract },
			});
			if (contract !== frm.doc.service_contract) return;
			await frm.set_value("available_balance_snapshot", message);
		}
		update_application_amounts(frm);
	},
});

frappe.ui.form.on("Advance Operation Allocation", {
	async debt_ledger_entry(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		const selected = row.debt_ledger_entry;
		let data = {};
		if (selected) {
			const result = await frappe.db.get_value("Debt Ledger Entry", selected, [
				"entry_type", "billing_period", "outstanding_amount",
			]);
			data = result.message || {};
		}
		if (locals[cdt]?.[cdn]?.debt_ledger_entry !== selected) return;
		await frappe.model.set_value(cdt, cdn, {
			entry_type: data.entry_type || "",
			billing_period: data.billing_period || "",
			outstanding_before: flt(data.outstanding_amount),
			applied_amount: flt(data.outstanding_amount),
		});
		update_application_amounts(frm);
	},

	applied_amount: update_application_amounts,
	allocations_remove: update_application_amounts,
});

function update_application_amounts(frm) {
	if (frm.doc.docstatus !== 0 || frm.doc.operation_type !== "Application") return;
	let amount = 0;
	for (const row of frm.doc.allocations || []) {
		amount += flt(row.applied_amount);
		frappe.model.set_value(row.doctype, row.name, "outstanding_after",
			Math.max(0, flt(row.outstanding_before) - flt(row.applied_amount)));
	}
	return frm.set_value({
		amount,
		remaining_advance_balance: Math.max(0, flt(frm.doc.available_balance_snapshot) - amount),
	});
}

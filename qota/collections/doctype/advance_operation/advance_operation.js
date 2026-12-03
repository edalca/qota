// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Advance Operation", {
	setup(frm) {
		const open_contract = { docstatus: 1, status: ["in", ["Active", "Suspended"]] };
		frm.set_query("service_contract", () => ({ filters: open_contract }));
		frm.set_query("destination_contract", () => {
			const filters = { ...open_contract, name: ["!=", frm.doc.service_contract || ""] };
			const { allow_own_contract_transfer, allow_third_party_transfer } = frm.balance_operation_context || {};
			if (frm.doc.subscriber && !allow_third_party_transfer) {
				filters.subscriber = frm.doc.subscriber;
			} else if (frm.doc.subscriber && !allow_own_contract_transfer) {
				filters.subscriber = ["!=", frm.doc.subscriber];
			}
			return { filters };
		});
	},

	async refresh(frm) {
		if (frm.doc.docstatus === 0) await load_balance_operation_context(frm);
	},

	async service_contract(frm) {
		if (frm.doc.docstatus !== 0) return;
		await frm.set_value({ destination_contract: "", destination_subscriber: "" });
		await load_balance_operation_context(frm);
	},

	operation_type: update_eligible_balance,
	source_balance_type: update_eligible_balance,
	amount: update_eligible_balance,

	async destination_contract(frm) {
		if (frm.doc.docstatus !== 0) return;
		const contract = frm.doc.destination_contract;
		const result = contract && await frappe.db.get_value("Service Contract", contract, "subscriber");
		if (frm.doc.destination_contract === contract) {
			await frm.set_value("destination_subscriber", result?.message?.subscriber || "");
		}
	},
});

async function load_balance_operation_context(frm) {
	const contract = frm.doc.service_contract;
	const { message } = await frappe.call({
		method: "qota.collections.doctype.advance_operation.advance_operation.get_advance_operation_context",
		args: { service_contract: contract },
		type: "GET",
	});
	if (contract !== frm.doc.service_contract || frm.doc.docstatus !== 0 || !message) return;
	frm.balance_operation_context = message;
	const options = ["Conversion", "Refund", "Renunciation"];
	if (message.allow_balance_transfer || frm.doc.operation_type === "Transfer") options.splice(1, 0, "Transfer");
	if (frm.doc.operation_type === "Application") options.push("Application");
	frm.set_df_property("operation_type", "options", options.join("\n"));
	await frm.set_value({
		subscriber: message.subscriber || "",
		monthly_advance_snapshot: message.monthly_advance_snapshot || 0,
		available_credit_snapshot: message.available_credit_snapshot || 0,
		unclassified_balance_snapshot: message.unclassified_balance_snapshot || 0,
	});
	frm.toggle_reqd("funding_source_type", Boolean(message.treasury_enabled && frm.doc.operation_type === "Refund"));
	frm.toggle_reqd("funding_source_name", Boolean(message.treasury_enabled && frm.doc.operation_type === "Refund"));
	if (
		message.treasury_enabled &&
		frm.doc.operation_type === "Refund" &&
		frm.doc.refund_mode === "Cash" &&
		!frm.doc.funding_source_type &&
		message.active_collection_point
	) {
		await frm.set_value({
			funding_source_type: "Collection Point",
			funding_source_name: message.active_collection_point,
		});
	}
	await update_eligible_balance(frm);
}

function update_eligible_balance(frm) {
	if (frm.doc.docstatus !== 0 || frm.doc.operation_type === "Application") return;
	const monthly = flt(frm.doc.monthly_advance_snapshot);
	const credit = flt(frm.doc.available_credit_snapshot);
	let eligible = monthly + credit;
	if (frm.doc.operation_type === "Conversion") {
		eligible = monthly;
	} else if (frm.doc.operation_type !== "Transfer") {
		if (frm.doc.source_balance_type === "Monthly Advance") eligible = monthly;
		if (frm.doc.source_balance_type === "Available Credit") eligible = credit;
	}

	const full_transfer = frm.doc.operation_type === "Transfer" &&
		frm.balance_operation_context?.allow_balance_transfer &&
		!frm.balance_operation_context.allow_partial_balance_transfer;
	frm.toggle_enable("amount", !full_transfer);
	const amount = full_transfer ? eligible : flt(frm.doc.amount);
	return frm.set_value({
		...(full_transfer && { amount }),
		available_balance_snapshot: eligible,
		remaining_advance_balance: Math.max(0, eligible - amount),
		cash_outflow: frm.doc.operation_type === "Refund" ? amount : 0,
	});
}

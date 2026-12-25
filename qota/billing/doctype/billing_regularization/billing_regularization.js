// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Billing Regularization", {
	setup(frm) {
		frm.set_query("service_contract", () => ({
			filters: { docstatus: 1, status: frm.doc.mode === "Period Exclusion" ? ["!=", "Cancelled"] : ["not in", ["Closed", "Cancelled"]] },
		}));
		for (const field of ["first_billing_cycle", "last_billing_cycle"]) {
			frm.set_query(field, () => ({ filters: { docstatus: ["!=", 2] } }));
		}
		frm.set_query("monthly_bill", () => ({
			filters: {
				docstatus: 1,
				...(frm.doc.service_contract ? { service_contract: frm.doc.service_contract } : {}),
			},
		}));
		frm.set_query("debt_ledger_entry", () => ({
			filters: {
				docstatus: ["!=", 2],
				outstanding_amount: [">", 0],
				entry_type: ["!=", "Reconnection Fee"],
				...(frm.doc.service_contract ? { service_contract: frm.doc.service_contract } : {}),
			},
		}));
	},

	refresh(frm) {
		const { service_rate, reason, evidence } = frm.doc;
		// Only the exact generated pair on a rate adjustment.
		if (service_rate && reason === "Confirmed retroactive tariff"
			&& evidence === `Service Rate ${service_rate}`) {
			if (!frm.doc.docstatus) {
				frm.set_df_property("reason", "description", __("Confirmed retroactive tariff"));
				frm.set_df_property("evidence", "description", frappe.utils.escape_html(__("Service Rate {0}", [service_rate])));
				// Keep editable historical source text visible.
			}
			frm.fields_dict.reason.$wrapper.find(".control-value").text(__("Confirmed retroactive tariff"));
			frm.fields_dict.evidence.$wrapper.find(".control-value").text(__("Service Rate {0}", [service_rate]));
		}
		const canAuthorize = frappe.user.has_role("System Manager")
			|| frappe.user.has_role(frm.doc.mode === "Debt Waiver" ? "Collections Manager" : "Billing Manager");
		if (!canAuthorize) return;
		if (frm.doc.docstatus === 0 && frm.perm[0]?.write) {
			frm.add_custom_button(__("Prepare Preview"), async () => {
				if (frm.is_new() || frm.is_dirty()) await frm.save();
				await frm.call("prepare_preview", {}, { freeze: true });
				await frm.reload_doc();
			});
		}
		if (frm.doc.docstatus !== 1 || !frm.perm[0]?.submit) return;
		if (frm.doc.service_rate && frm.doc.items.some((row) => ["Ready", "Technical Error"].includes(row.result))) {
			frm.add_custom_button(__("Retry Execution"), async () => {
				await frm.call("retry_execution");
				await frm.reload_doc();
			}, __("Actions"));
		}
		if (frm.doc.status !== "Queued" && frm.perm[0]?.cancel) {
			frm.add_custom_button(__("Reverse Regularization"), () => {
				frappe.prompt(
					[{ fieldname: "reason", fieldtype: "Small Text", label: __("Reversal Reason"), reqd: 1 }],
					async ({ reason }) => {
						await frm.call("reverse", { reason });
						await frm.reload_doc();
					},
					__("Reverse Regularization"),
					__("Reverse Regularization"),
				);
			}, __("Actions"));
		}
	},
});

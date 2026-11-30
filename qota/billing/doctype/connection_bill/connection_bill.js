// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Connection Bill", {
	setup(frm) {
		frm.set_query("premises", () => ({
			query: "qota.service_management.doctype.premises.premises.premises_search",
			filters: { status: "Active", docstatus: 0 },
		}));
		frm.set_query("service_contract", () => ({
			query: "qota.service_management.doctype.service_contract.service_contract.service_contract_query",
			filters: { status: "Active", docstatus: 1 },
		}));
		frm.set_query("contract_service", () => ({
			filters: {
				service_contract: frm.doc.service_contract || "__none__",
				status: ["in", ["Pending Activation", "Active", "Suspended"]],
			},
		}));
	},
	refresh(frm) {
		if (window.qota && qota.utils && qota.utils.set_premises_description) {
			qota.utils.set_premises_description(frm);
		}
		if (frm.doc.docstatus === 0) {
			frm.set_df_property("amount", "read_only", frm.doc.allow_modification_applied ? 0 : 1);
		}
	},
	premises(frm) {
		if (window.qota && qota.utils && qota.utils.set_premises_description) {
			qota.utils.set_premises_description(frm);
		}
	},
	service_contract(frm) {
		frm.set_value("contract_service", "");
		frm.set_value("service_type", "");
		frm.set_value("service_category", "");
		if (!frm.doc.service_contract) return;
		frappe.db.get_value(
			"Service Contract",
			frm.doc.service_contract,
			["subscriber", "full_name", "premises"],
			(r) => {
				if (!r) return;
				frm.set_value("subscriber", r.subscriber);
				frm.set_value("full_name", r.full_name);
				frm.set_value("premises", r.premises);
				if (r.premises && window.qota && qota.utils && qota.utils.set_premises_description) {
					qota.utils.set_premises_description(frm);
				}
			},
		);
	},
	contract_service(frm) {
		frm.trigger("refresh_rate_preview");
	},
	posting_date(frm) {
		frm.trigger("refresh_rate_preview");
	},
	amount(frm) {
		const modified =
			frm.doc.default_amount !== undefined &&
			flt(frm.doc.amount) !== flt(frm.doc.default_amount)
				? 1
				: 0;
		frm.set_value("is_amount_modified", modified);
	},
	refresh_rate_preview(frm) {
		if (frm.doc.docstatus !== 0 || !frm.doc.contract_service) {
			return;
		}
		frappe.call({
			method: "qota.billing.doctype.connection_bill.connection_bill.get_connection_charge_preview",
			args: {
				contract_service: frm.doc.contract_service,
				posting_date: frm.doc.posting_date,
			},
			callback(r) {
				const d = r.message || {};
				frm.set_value("service_type", d.service_type || "");
				frm.set_value("service_category", d.service_category || "");
				frm.set_value("charge_type", d.charge_type || "");
				frm.set_value("service_charge_rate", d.service_charge_rate || "");
				frm.set_value("default_amount", d.default_amount);
				frm.set_value("allow_modification_applied", d.allow_modification_applied ? 1 : 0);
				frm.set_df_property("amount", "read_only", d.allow_modification_applied ? 0 : 1);
				frm.set_value("amount", d.amount);
				frm.set_value("is_amount_modified", 0);
			},
		});
	},
});

// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Service Charge", {
	setup(frm) {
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
		frm.set_query("charge_type", () => ({
			filters: {
				is_active: 1,
				charge_category: ["in", ["Fine", "Surcharge"]],
			},
		}));
	},
	refresh(frm) {
		if (frm.doc.docstatus === 0) {
			frm.set_df_property(
				"amount",
				"read_only",
				frm.doc.allow_modification_applied ? 0 : 1,
			);
		}
		if (frm.doc.docstatus === 1 && frm.doc.charge_category === "Fine") {
			frappe.call({
				method: "qota.billing.doctype.service_charge.service_charge.can_create_infraction_suspension",
				args: { service_charge: frm.doc.name },
				callback(r) {
					const data = r.message || {};
					if (data.eligible) {
						frm.add_custom_button(__("Create Suspension Order"), () => {
							frappe.new_doc("Service Status Cycle", {
								service_contract: data.service_contract,
								contract_service: data.contract_service,
								suspension_reason: "Administrative",
								administrative_reason: data.fine_reasons.length === 1 ? data.fine_reasons[0] : "",
								source_service_charge: data.service_charge,
							});
						});
					}
				},
			});
		}
	},
	service_contract(frm) {
		frm.set_value("contract_service", "");
		frm.set_value("service_type", "");
		frm.set_value("service_category", "");
	},
	contract_service(frm) {
		frm.trigger("refresh_rate_preview");
	},
	charge_type(frm) {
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
		if (frm.doc.docstatus !== 0 || !frm.doc.contract_service || !frm.doc.charge_type) {
			return;
		}
		frappe.call({
			method: "qota.billing.doctype.service_charge.service_charge.get_service_charge_preview",
			args: {
				contract_service: frm.doc.contract_service,
				charge_type: frm.doc.charge_type,
				posting_date: frm.doc.posting_date,
			},
			callback(r) {
				const d = r.message || {};
				frm.set_value("service_type", d.service_type || "");
				frm.set_value("service_category", d.service_category || "");
				frm.set_value("charge_category", d.charge_category || "");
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

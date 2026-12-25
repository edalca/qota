// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Service Charge Rate", {
	setup(frm) {
		frm.set_query("charge_type", () => ({
			filters: { is_active: 1 },
		}));

		frm.set_query("service_category", () => ({ filters: { is_active: 1 } }));
		frm.set_query("service_type", () => frm.doc.service_category ? ({
			query: "qota.service_management.doctype.service_category.service_category.category_service_type_query",
			filters: { service_category: frm.doc.service_category },
		}) : ({ filters: { is_active: 1 } }));
	},
	suspension_reason(frm) {
		if (frm.doc.suspension_reason !== "Administrative") frm.set_value("administrative_reason", "");
	},
	charge_type(frm) {
		if (!frm.doc.charge_type) {
			frm.set_value("charge_category", "");
			frm.set_value("suspension_reason", "");
			return;
		}
		frappe.db.get_value("Service Charge Type", frm.doc.charge_type, "charge_category", (r) => {
			const category = r ? r.charge_category : "";
			frm.set_value("charge_category", category);
			if (category === "Reconnection" && frm.doc.scope === "General") {
				frm.set_value("scope", "Service Type");
			}
			if (category !== "Reconnection") {
				frm.set_value("suspension_reason", "");
			}
		});
	},
	scope(frm) {
		if (frm.doc.scope === "General") {
			frm.set_value("service_type", "");
			frm.set_value("service_category", "");
		} else if (frm.doc.scope === "Service Type") {
			frm.set_value("service_category", "");
		}
	},
	service_category(frm) {
		if (frm.doc.docstatus === 0 && frm.doc.service_category) frm.set_value("service_type", "");
	},
});

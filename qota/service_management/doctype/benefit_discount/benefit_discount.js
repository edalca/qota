// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Benefit Discount", {
	refresh(frm) {
		if (window.qota && qota.utils && qota.utils.set_premises_description) {
			qota.utils.set_premises_description(frm);
		}

		if (
			frm.doc.docstatus === 1 &&
			frm.doc.status === "Active" &&
			(frappe.user_roles.includes("System Manager") ||
				frappe.user_roles.includes("Billing Manager") ||
				frappe.user_roles.includes("Billing User"))
		) {
			frm.add_custom_button(
				__("Deactivate Benefit"),
				() => {
					const dialog = new frappe.ui.Dialog({
						title: __("Deactivate Benefit Discount"),
						fields: [
							{
								fieldname: "effective_to",
								fieldtype: "Date",
								label: __("Effective To"),
								reqd: 1,
								default: frappe.datetime.get_today(),
							},
							{
								fieldname: "reason",
								fieldtype: "Small Text",
								label: __("Reason"),
								reqd: 1,
							},
						],
						primary_action_label: __("Deactivate"),
						primary_action(values) {
							frappe.call({
								method: "qota.service_management.doctype.benefit_discount.benefit_discount.deactivate_benefit_discount",
								args: {
									benefit_name: frm.doc.name,
									effective_to: values.effective_to,
									reason: values.reason,
								},
								freeze: true,
								callback: (r) => {
									if (r.message) {
										dialog.hide();
										frappe.show_alert({
											message: __("Benefit Discount deactivated."),
											indicator: "green",
										});
										frm.reload_doc();
									}
								},
							});
						},
					});
					dialog.show();
				},
				__("Actions"),
			);
		}
	},
	premises(frm) {
		if (window.qota && qota.utils && qota.utils.set_premises_description) {
			qota.utils.set_premises_description(frm);
		}
	},
});

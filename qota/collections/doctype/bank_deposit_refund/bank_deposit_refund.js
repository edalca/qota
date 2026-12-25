// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Bank Deposit Refund", {
	refresh(frm) {
		frm.set_query("bank_deposit", () => ({
			filters: {
				docstatus: 1,
				status: "Confirmed",
				available_balance: [">", 0],
			},
		}));

		if (frm.doc.docstatus === 1 && frm.doc.status === "Executed") {
			frm.add_custom_button(__("Reverse Erroneous Registration"), () => {
				frappe.prompt(
					[
						{
							fieldname: "error_correction_type",
							fieldtype: "Select",
							label: __("Error Correction Classification"),
							options: "\nRegistration Error \u2014 No Bank Outflow Occurred",
							reqd: 1,
						},
						{
							fieldname: "reason",
							fieldtype: "Small Text",
							label: __("Detailed Error Reason"),
							reqd: 1,
						},
					],
					(values) => {
						frappe.call({
							method: "qota.collections.doctype.bank_deposit_refund.bank_deposit_refund.cancel_erroneous_bank_deposit_refund",
							args: {
								refund_name: frm.doc.name,
								error_correction_type: values.error_correction_type,
								reason: values.reason,
								expected_modified: frm.doc.modified,
								request_id: `DESK-BDR-CANCEL:${frm.doc.name}:${frappe.utils.get_random(12)}`,
							},
							callback() {
								frm.reload_doc();
							},
						});
					},
					__("Reverse Erroneous Bank Deposit Refund"),
					__("Reverse")
				);
			});
		}
	},
});

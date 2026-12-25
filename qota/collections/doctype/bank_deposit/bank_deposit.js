// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.listview_settings["Bank Deposit"] = Object.assign(
	{
		add_fields: ["status"],
		has_indicator_for_cancelled: true,
	},
	frappe.listview_settings["Bank Deposit"] || {}
);

frappe.ui.form.on("Bank Deposit", {
	refresh(frm) {
		frm.set_query("bank_account", () => ({
			filters: { enabled: 1 },
		}));

		if (frm.doc.docstatus === 1 && frm.doc.status === "Pending Verification") {
			if (frm.perm?.[1]?.write) {
				frm.add_custom_button(__("Confirm Deposit"), () => {
					frappe.call({
						method: "qota.collections.doctype.bank_deposit.bank_deposit.confirm_bank_deposit",
						args: {
							deposit_name: frm.doc.name,
							same_day_cutoff_classification: frm.doc.same_day_cutoff_classification || "",
							cutoff_determination_note: frm.doc.cutoff_determination_note || "",
							supporting_attachment: frm.doc.supporting_attachment || "",
							expected_modified: frm.doc.modified,
							request_id: `DESK-CONFIRM:${frm.doc.name}:${frappe.utils.get_random(12)}`,
						},
						callback() {
							frm.reload_doc();
						},
					});
				});

				frm.add_custom_button(__("Reject Deposit"), () => {
					frappe.prompt(
						[
							{
								fieldname: "reason",
								fieldtype: "Small Text",
								label: __("Rejection Reason"),
								reqd: 1,
							},
						],
						(values) => {
							frappe.call({
								method: "qota.collections.doctype.bank_deposit.bank_deposit.reject_bank_deposit",
								args: {
									deposit_name: frm.doc.name,
									reason: values.reason,
									expected_modified: frm.doc.modified,
									request_id: `DESK-REJECT:${frm.doc.name}:${frappe.utils.get_random(12)}`,
								},
								callback() {
									frm.reload_doc();
								},
							});
						},
						__("Reject Bank Deposit"),
						__("Reject")
					);
				});
			}
		}

		if (
			frm.doc.docstatus === 1 &&
			frm.doc.status === "Confirmed" &&
			flt(frm.doc.applied_amount) === 0 &&
			flt(frm.doc.refunded_amount) === 0 &&
			frm.perm?.[1]?.write
		) {
			frm.add_custom_button(__("Cancel Unused Deposit"), () => {
				frappe.prompt(
					[
						{
							fieldname: "reason",
							fieldtype: "Small Text",
							label: __("Cancellation Reason"),
							reqd: 1,
						},
					],
					(values) => {
						frappe.call({
							method: "qota.collections.doctype.bank_deposit.bank_deposit.cancel_bank_deposit",
							args: {
								deposit_name: frm.doc.name,
								reason: values.reason,
								expected_modified: frm.doc.modified,
								request_id: `DESK-CANCEL:${frm.doc.name}:${frappe.utils.get_random(12)}`,
							},
							callback() {
								frm.reload_doc();
							},
						});
					},
					__("Cancel Bank Deposit"),
					__("Cancel Deposit")
				);
			});
		}
	},
});

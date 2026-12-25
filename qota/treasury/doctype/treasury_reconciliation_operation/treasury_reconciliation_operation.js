// Copyright (c) 2026, Edwin Carrillo and Contributors
// For license information, please see license.txt

frappe.ui.form.on("Treasury Reconciliation Operation", {
	setup(frm) {
		frm.set_query("reconciliation_item", "allocations", () => ({
			query: "qota.treasury.doctype.treasury_reconciliation_operation.treasury_reconciliation_operation.search_allocatable_items",
			filters: {
				operation_type: frm.doc.operation_type || "",
				container_type: frm.doc.container_type || "",
				container_name: frm.doc.container_name || "",
			},
		}));
		frm.set_query("recovery_destination_name", () => ({ filters: { enabled: 1 } }));
	},

	recovery_destination_type(frm) {
		frm.set_value("recovery_destination_name", null);
	},

	container_type(frm) {
		frm.set_value("container_name", null);
	},

	async operation_type(frm) {
		if (frm.doc.operation_type !== "Recovery") {
			await frm.set_value({ recovery_destination_type: null, recovery_destination_name: null });
		}
	},

	before_cancel(frm) {
		frappe.validated = false;
		return new Promise((resolve) => {
			let submitted = false;
			const dialog = new frappe.ui.Dialog({
				title: __("Cancel Treasury Reconciliation Operation"),
				fields: [
					{
						fieldname: "reason",
						fieldtype: "Small Text",
						label: __("Cancellation Reason"),
						reqd: 1,
					},
				],
				primary_action_label: __("Cancel"),
				async primary_action(values) {
					const reason = (values.reason || "").trim();
					if (!reason) {
						frappe.msgprint(__("Cancellation Reason is required."));
						return;
					}
					submitted = true;
					dialog.hide();
					try {
						await frappe.call({
							method: "qota.treasury.doctype.treasury_reconciliation_operation.treasury_reconciliation_operation.cancel_reconciliation_operation_with_reason",
							type: "POST",
							args: { operation_name: frm.doc.name, cancellation_reason: reason },
							freeze: true,
						});
						await frm.reload_doc();
					} finally {
						frappe.validated = false;
						resolve();
					}
				},
				onhide() {
					if (!submitted) resolve();
				},
			});
			dialog.show();
		});
	},
});

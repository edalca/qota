// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Payment Verification", {
	refresh(frm) {
		frm.disable_save();
		if (frm.is_new()) return;

		frm.add_custom_button(__("Non-Cash References"), async () => {
			const { message } = await frappe.call({
				method: "qota.collections.doctype.payment_verification.payment_verification.get_payment_verification_details",
				type: "GET",
				args: { verification_name: frm.doc.name },
			});
			const lines = message.non_cash_lines.map(line =>
				[__(line.payment_method), line.reference_no, format_currency(line.amount), line.destination_account]
					.filter(Boolean)
					.map(value => frappe.utils.escape_html(value))
					.join(" · ")
			);
			frappe.msgprint({ title: __("Non-Cash References"), message: lines.join("<br>") });
		});

		if (frm.doc.status !== "Pending" || !frm.perm || !frm.perm[0] || !frm.perm[0].write) {
			return;
		}

		frm.add_custom_button(__("Approve Verification"), () => {
			frappe.call({
				method: "qota.collections.doctype.payment_verification.payment_verification.get_payment_verification_details",
				type: "GET",
				args: { verification_name: frm.doc.name },
				callback(r) {
					const info = r.message || {};
					const lines = info.non_cash_lines || [];
					const fields = [];

					lines.forEach((line, index) => {
						const allowedTypes = line.payment_method === "Check" ? ["Bank", "Main Cash"] : ["Bank"];
						fields.push({
							fieldname: `acc_${index}`,
							fieldtype: "Link",
							options: "Treasury Account",
							label: `${__(line.payment_method)} (${line.reference_no || "-"}) — ${format_currency(line.amount)}`,
							default: line.destination_account || "",
							reqd: info.treasury_enabled ? 1 : 0,
							get_query: () => ({
								filters: {
									enabled: 1,
									account_type: ["in", allowedTypes],
								},
							}),
						});
					});

					fields.push({
						fieldname: "verification_notes",
						fieldtype: "Small Text",
						label: __("Verification Notes"),
					});

					const dialog = new frappe.ui.Dialog({
						title: __("Approve Payment Verification"),
						fields,
						primary_action_label: __("Approve"),
						primary_action(values) {
							const assignments = {};
							lines.forEach((line, index) => {
								const chosen = values[`acc_${index}`];
								if (chosen) {
									assignments[line.row_name || String(line.idx)] = chosen;
								}
							});
							dialog.get_primary_btn().prop("disabled", true);
							frappe.call({
								method: "qota.collections.doctype.payment_verification.payment_verification.approve_payment_verification",
								type: "POST",
								args: {
									verification_name: frm.doc.name,
									account_assignments: JSON.stringify(assignments),
									verification_notes: values.verification_notes || "",
								},
								freeze: true,
								freeze_message: __("Approving payment verification..."),
								callback(res) {
									if (!res.exc) {
										dialog.hide();
										frm.reload_doc();
									}
								},
								always() {
									dialog.get_primary_btn().prop("disabled", false);
								},
							});
						},
					});
					dialog.show();
				},
			});
		}).addClass("btn-primary");

		frm.add_custom_button(__("Reject Verification"), () => {
			const dialog = new frappe.ui.Dialog({
				title: __("Reject Payment Verification"),
				fields: [
					{
						fieldname: "rejection_reason",
						fieldtype: "Small Text",
						label: __("Rejection Reason"),
						reqd: 1,
					},
				],
				primary_action_label: __("Reject Payment"),
				primary_action(values) {
					dialog.get_primary_btn().prop("disabled", true);
					frappe.call({
						method: "qota.collections.doctype.payment_verification.payment_verification.reject_payment_verification",
						type: "POST",
						args: {
							verification_name: frm.doc.name,
							rejection_reason: values.rejection_reason,
						},
						freeze: true,
						freeze_message: __("Rejecting payment verification..."),
						callback(res) {
							if (!res.exc) {
								dialog.hide();
								frm.reload_doc();
							}
						},
						always() {
							dialog.get_primary_btn().prop("disabled", false);
						},
					});
				},
			});
			dialog.show();
		});
	},
});

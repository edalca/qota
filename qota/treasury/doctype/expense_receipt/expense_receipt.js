// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Expense Receipt", {
	refresh(frm) {
		const workflow = frappe.workflow.workflows[frm.doctype];
		const suspended = !frm.doc.docstatus && frm.doc.approval_workflow &&
			(frm.doc.approval_workflow !== workflow?.name ||
				frm.doc.approval_state_field !== workflow?.workflow_state_field);
		if (frm.doc.rejected_at || suspended) {
			frm.dashboard.clear_headline();
			frm.disable_form();
			frm.page.clear_actions_menu();
			frm.page.clear_primary_action();
			if (!frm.doc.rejected_at) {
				if (frm.doc.approval_workflow) {
					const wfLabel = frappe.utils.escape_html(frm.doc.approval_workflow);
					const fieldLabel = frappe.utils.escape_html(frm.doc.approval_state_field || "workflow_state");
					const rawState = frm.doc.approval_state || frm.doc[frm.doc.approval_state_field || "workflow_state"] || "";
					const introMsg = rawState
						? __(
								"Restore active Workflow '{0}' with state '{1}' on field '{2}' to continue resolving this Expense Receipt.",
								[wfLabel, frappe.utils.escape_html(rawState), fieldLabel]
						  )
						: __(
								"Restore active Workflow '{0}' on field '{1}' to continue resolving this Expense Receipt.",
								[wfLabel, fieldLabel]
						  );
					frm.set_intro(introMsg, "orange");
				} else {
					frm.set_intro(__("Restore the original expense workflow and state to continue."), "orange");
				}
				return;
			}
			frm.page.set_indicator(__("Rejected", null, "Expense Receipt"), "red");
			frm.set_intro(__("A definitively rejected expense is immutable. Create a new receipt."), "red");
		}
	},
	setup(frm) {
		frm.set_query("expense_category", () => ({ filters: { is_active: 1 } }));
		frm.set_query("treasury_beneficiary", () => ({ filters: { enabled: 1 } }));
		frm.set_query("fund_advance", () => ({
			filters: { docstatus: 1, pending_amount: [">", 0] },
		}));
		frm.set_query("treasury_account", () => ({
			filters: {
				enabled: 1,
				account_type: frm.doc.payment_method === "Cash" ? "Main Cash" : "Bank",
			},
		}));
	},
	funding_source_type(frm) {
		if (frm.doc.funding_source_type === "Fund Advance") {
			frm.set_value("treasury_account", null);
		} else {
			frm.set_value("fund_advance", null);
		}
	},
	async fund_advance(frm) {
		if (!frm.doc.fund_advance || frm.doc.funding_source_type !== "Fund Advance") return;
		const name = frm.doc.fund_advance;
		const result = await frappe.db.get_value("Fund Advance", name, "treasury_beneficiary");
		if (frm.doc.fund_advance === name && result.message?.treasury_beneficiary) {
			frm.set_value("treasury_beneficiary", result.message.treasury_beneficiary);
		}
	},

	before_workflow_action(frm) {
		if (frm.doc.rejected_at) {
			frappe.throw(__("A definitively rejected expense is immutable. Create a new receipt."));
		}
		const workflow = frappe.workflow.workflows[frm.doctype];
		const transition = workflow.transitions.find((row) =>
			row.state === frappe.workflow.get_state(frm.doc) && row.action === frm.selected_workflow_action
		);
		const target = workflow.states.find((row) => row.state === transition?.next_state);
		if (target?.update_field === "status" && target.update_value === "Rejected") {
			frappe.dom.unfreeze();
			return new Promise((resolve, reject) => {
				const dialog = frappe.prompt(
					[{ fieldname: "reason", fieldtype: "Small Text", label: __("Rejection Reason") }],
					({ reason }) => {
						frm.doc.rejection_reason = reason || "";
						resolve();
					}, __("Definitively Reject Expense"), __("Confirm")
				);
				dialog.$wrapper.one("hidden.bs.modal", () => reject());
			}).finally(() => frappe.dom.freeze());
		}
		if (!workflow.states.some((row) => row.state === transition?.next_state && cint(row.doc_status) === 2)) return;
		// Native Workflow freezes Desk before firing this hook, even over dialogs.
		frappe.dom.unfreeze();
		return new Promise((resolve, reject) => {
			const dialog = frappe.prompt(
				[{ fieldname: "reason", fieldtype: "Small Text", label: __("Cancellation Reason"), reqd: 1 }],
				({ reason }) => {
					frm.doc.cancellation_reason = reason;
					resolve();
				}, __("Cancel Expense Receipt"), __("Cancel Receipt")
			);
			dialog.$wrapper.one("hidden.bs.modal", () => reject());
		}).finally(() => frappe.dom.freeze());
	},
	before_cancel(frm) {
		frappe.validated = false;
		return new Promise((resolve) => {
			let submitted = false;
			const dialog = new frappe.ui.Dialog({
				title: __("Cancel Expense Receipt"),
				fields: [
					{
						fieldname: "reason",
						fieldtype: "Small Text",
						label: __("Cancellation Reason"),
						reqd: 1,
					},
				],
				primary_action_label: __("Cancel Receipt"),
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
							method: "qota.treasury.doctype.expense_receipt.expense_receipt.cancel_expense_receipt_with_reason",
							type: "POST",
							args: {
								receipt_name: frm.doc.name,
								cancellation_reason: reason,
							},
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

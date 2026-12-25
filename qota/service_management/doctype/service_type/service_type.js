// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Service Type", {
	refresh(frm) {
		const policy_fields = [
			"policy_effective_from",
			"allow_discounts",
			"incomplete_period_policy",
			"incomplete_period_threshold_days",
			"is_suspendable",
			"allowed_reasons",
			"allow_suspension_for_arrears",
			"allow_suspension_for_refinancing_arrears",
			"requires_technical_cut",
			"requires_technical_reconnection",
			"min_overdue_monthly_count",
			"min_overdue_monthly_amount",
			"min_overdue_refinancing_count",
			"min_overdue_refinancing_amount",
			"grace_period_days",
			"min_suspension_notice_days",
			"allowed_suspension_weekdays",
			"allowed_reconnection_weekdays",
		];

		if (!frm.is_new()) {
			policy_fields.forEach((f) => frm.set_df_property(f, "read_only", 1));

			if (frm.perm && frm.perm[0] && frm.perm[0].write) {
				frm.add_custom_button(
					__("Record Policy Revision"),
					() => frm.events.open_policy_revision_dialog(frm),
					__("Actions"),
				);
			}

			frm.events.render_policy_revisions(frm);
		} else {
			const wrapper = frm.fields_dict.policy_revisions_html?.wrapper;
			if (wrapper) {
				wrapper.replaceChildren();
			}
		}
	},

	open_policy_revision_dialog(frm) {
		// Ordinary revisions follow the last effective interval, including scheduled changes.
		const policy = frm.last_policy || frm.doc;
		const today = frappe.datetime.nowdate();
		const d = new frappe.ui.Dialog({
			title: __("Record Policy Revision"),
			fields: [
				{
					fieldname: "effective_from",
					fieldtype: "Date",
					label: __("Effective From"),
					default: policy.effective_from >= today ? frappe.datetime.add_days(policy.effective_from, 1) : today,
					reqd: 1,
				},
				{
					fieldname: "allow_discounts",
					fieldtype: "Check",
					label: __("Allow Social/Legal Discounts"),
					default: policy.allow_discounts ? 1 : 0,
				},
				{
					fieldname: "incomplete_period_policy",
					fieldtype: "Select",
					label: __("Incomplete Period Policy"),
					options: [
						"Full Charge",
						"Proportional",
						"Minimum Days Threshold",
						"Proportional With Full Threshold",
					],
					default: policy.incomplete_period_policy || "Full Charge",
					reqd: 1,
					onchange() {
						const pol = d.get_value("incomplete_period_policy");
						const uses_threshold = [
							"Minimum Days Threshold",
							"Proportional With Full Threshold",
						].includes(pol);
						d.set_df_property("incomplete_period_threshold_days", "hidden", uses_threshold ? 0 : 1);
						d.set_df_property("incomplete_period_threshold_days", "reqd", uses_threshold ? 1 : 0);
						if (!uses_threshold) {
							d.set_value("incomplete_period_threshold_days", 0);
						}
					},
				},
				{
					fieldname: "incomplete_period_threshold_days",
					fieldtype: "Int",
					label: __("Minimum Threshold Days"),
					default: policy.incomplete_period_threshold_days || 0,
					hidden: [
						"Minimum Days Threshold",
						"Proportional With Full Threshold",
					].includes(policy.incomplete_period_policy)
						? 0
						: 1,
				},
				{ fieldtype: "Section Break", label: __("Suspension & Reconnection") },
				{
					fieldname: "is_suspendable",
					fieldtype: "Check",
					label: __("Is Suspendable"),
					default: policy.is_suspendable ? 1 : 0,
				},
				{
					fieldname: "arrears_section",
					fieldtype: "Section Break",
					label: __("Suspension for Arrears"),
					depends_on: "eval:doc.is_suspendable==1",
				},
				{
					fieldname: "allow_suspension_for_arrears",
					fieldtype: "Check",
					label: __("Allow Suspension for Monthly Arrears"),
					default: policy.allow_suspension_for_arrears ? 1 : 0,
					depends_on: "eval:doc.is_suspendable==1",
				},
				{
					fieldname: "min_overdue_monthly_count",
					fieldtype: "Int",
					label: __("Min Overdue Monthly Bills"),
					default: policy.min_overdue_monthly_count ?? 2,
					depends_on: "eval:doc.is_suspendable==1 && doc.allow_suspension_for_arrears==1",
				},
				{
					fieldname: "min_overdue_monthly_amount",
					fieldtype: "Currency",
					label: __("Min Overdue Monthly Amount"),
					default: policy.min_overdue_monthly_amount || 0,
					depends_on: "eval:doc.is_suspendable==1 && doc.allow_suspension_for_arrears==1",
				},
				{ fieldtype: "Column Break" },
				{
					fieldname: "allow_suspension_for_refinancing_arrears",
					fieldtype: "Check",
					label: __("Allow Suspension for Refinancing Arrears"),
					default: policy.allow_suspension_for_refinancing_arrears ? 1 : 0,
					depends_on: "eval:doc.is_suspendable==1",
				},
				{
					fieldname: "min_overdue_refinancing_count",
					fieldtype: "Int",
					label: __("Min Overdue Refinancing Installments"),
					default: policy.min_overdue_refinancing_count ?? 1,
					depends_on: "eval:doc.is_suspendable==1 && doc.allow_suspension_for_refinancing_arrears==1",
				},
				{
					fieldname: "min_overdue_refinancing_amount",
					fieldtype: "Currency",
					label: __("Min Overdue Refinancing Amount"),
					default: policy.min_overdue_refinancing_amount || 0,
					depends_on: "eval:doc.is_suspendable==1 && doc.allow_suspension_for_refinancing_arrears==1",
				},
				{
					fieldname: "other_reasons_section",
					fieldtype: "Section Break",
					label: __("Administrative Suspensions"),
					depends_on: "eval:doc.is_suspendable==1",
				},
				{
					fieldname: "allowed_reasons",
					fieldtype: "Table MultiSelect",
					label: __("Allowed Administrative Reasons"),
					options: "Service Policy Reason",
					default: (policy.allowed_reasons || []).map(({ administrative_reason }) => ({ administrative_reason })),
					depends_on: "eval:doc.is_suspendable==1",
				},
				{
					fieldname: "suspension_schedule_section",
					fieldtype: "Section Break",
					label: __("Suspension Scheduling"),
					depends_on: "eval:doc.is_suspendable==1",
				},
				{
					fieldname: "grace_period_days",
					fieldtype: "Int",
					label: __("Grace Period (Days)"),
					default: policy.grace_period_days || 0,
					depends_on: "eval:doc.is_suspendable==1",
				},
				{
					fieldname: "min_suspension_notice_days",
					fieldtype: "Int",
					label: __("Min Suspension Notice (Days)"),
					default: policy.min_suspension_notice_days || 0,
					depends_on: "eval:doc.is_suspendable==1",
				},
				{
					fieldname: "allowed_suspension_weekdays",
					fieldtype: "Table MultiSelect",
					options: "Service Policy Weekday",
					label: __("Allowed Suspension Weekdays"),
					description: __("Leave empty to allow any day of the week."),
					default: (policy.allowed_suspension_weekdays || []).map((row) => ({ weekday: row.weekday })),
					on_make: qota.service_policy_weekdays.order_options,
					depends_on: "eval:doc.is_suspendable==1",
				},
				{
					fieldname: "requires_technical_cut",
					fieldtype: "Check",
					label: __("Requires Technical Cut"),
					default: policy.requires_technical_cut ? 1 : 0,
					depends_on: "eval:doc.is_suspendable==1",
				},
				{
					fieldname: "reconnection_schedule_section",
					fieldtype: "Section Break",
					label: __("Reconnection Scheduling"),
					depends_on: "eval:doc.is_suspendable==1",
				},
				{
					fieldname: "allowed_reconnection_weekdays",
					fieldtype: "Table MultiSelect",
					options: "Service Policy Weekday",
					label: __("Allowed Reconnection Weekdays"),
					description: __("Leave empty to allow any day of the week."),
					default: (policy.allowed_reconnection_weekdays || []).map((row) => ({ weekday: row.weekday })),
					on_make: qota.service_policy_weekdays.order_options,
					depends_on: "eval:doc.is_suspendable==1",
				},
				{
					fieldname: "requires_technical_reconnection",
					fieldtype: "Check",
					label: __("Requires Technical Reconnection"),
					default: policy.requires_technical_reconnection ? 1 : 0,
					depends_on: "eval:doc.is_suspendable==1",
				},
				{ fieldtype: "Section Break" },
				{
					fieldname: "change_reason",
					fieldtype: "Small Text",
					label: __("Change Reason"),
					reqd: 1,
				},
			],
			primary_action_label: __("Save Revision"),
			primary_action(values) {
				frappe.call({
					method: "qota.service_management.doctype.service_type.service_type.record_policy_revision",
					args: {
						service_type: frm.doc.name,
						effective_from: values.effective_from,
						allow_discounts: values.allow_discounts ? 1 : 0,
						incomplete_period_policy: values.incomplete_period_policy,
						incomplete_period_threshold_days: values.incomplete_period_threshold_days || 0,
						is_suspendable: values.is_suspendable ? 1 : 0,
						allowed_reasons: values.allowed_reasons || [],
						allow_suspension_for_arrears: values.allow_suspension_for_arrears ? 1 : 0,
						allow_suspension_for_refinancing_arrears: values.allow_suspension_for_refinancing_arrears ? 1 : 0,
						requires_technical_cut: values.requires_technical_cut ? 1 : 0,
						requires_technical_reconnection: values.requires_technical_reconnection ? 1 : 0,
						min_overdue_monthly_count: values.min_overdue_monthly_count || 0,
						min_overdue_monthly_amount: values.min_overdue_monthly_amount || 0,
						min_overdue_refinancing_count: values.min_overdue_refinancing_count || 0,
						min_overdue_refinancing_amount: values.min_overdue_refinancing_amount || 0,
						grace_period_days: values.grace_period_days || 0,
						min_suspension_notice_days: values.min_suspension_notice_days || 0,
						allowed_suspension_weekdays: values.allowed_suspension_weekdays || [],
						allowed_reconnection_weekdays: values.allowed_reconnection_weekdays || [],
						change_reason: values.change_reason,
					},
					freeze: true,
					callback(r) {
						if (!r.exc) {
							d.hide();
							frm.reload_doc();
							frappe.show_alert({
								message: __("Policy revision recorded successfully."),
								indicator: "green",
							});
						}
					},
				});
			},
		});
		d.show();
	},

	render_policy_revisions(frm) {
		const wrapper = frm.fields_dict.policy_revisions_html?.wrapper;
		if (!wrapper) return;

		frappe.call({
			type: "GET",
			method: "qota.service_management.doctype.service_type.service_type.get_policy_revisions",
			args: { service_type: frm.doc.name },
			callback(r) {
				const rows = r.message || [];
				frm.last_policy = rows.find((row) => row.status === "Active" && !row.effective_to);
				wrapper.replaceChildren();
				if (!rows.length) {
					const empty = document.createElement("p");
					empty.className = "text-muted";
					empty.textContent = __("No policy revisions recorded.");
					wrapper.appendChild(empty);
					return;
				}

				const table = document.createElement("table");
				table.className = "table table-bordered table-condensed";
				const thead = document.createElement("thead");
				const headRow = document.createElement("tr");
				[
					__("Rev."),
					__("Status"),
					__("Effective From"),
					__("Effective To"),
					__("Discounts"),
					__("Incomplete Period Policy"),
					__("Allowed Administrative Reasons"),
					__("Threshold"),
					__("Recorded By"),
					__("Change Reason"),
				].forEach((label) => {
					const th = document.createElement("th");
					th.textContent = label;
					headRow.appendChild(th);
				});
				thead.appendChild(headRow);
				table.appendChild(thead);

				const tbody = document.createElement("tbody");
				rows.forEach((row) => {
					const tr = document.createElement("tr");
					const cells = [
						`#${row.revision_number} (${row.name})`,
						__(row.status),
						row.effective_from ? frappe.datetime.str_to_user(row.effective_from) : "—",
						row.effective_to ? frappe.datetime.str_to_user(row.effective_to) : __("Open"),
						row.allow_discounts ? __("Yes") : __("No"),
						__(row.incomplete_period_policy),
						(row.allowed_reasons || []).map(r => r.administrative_reason).join(", "),
						String(row.incomplete_period_threshold_days || 0),
						row.recorded_by || "—",
						row.change_reason || "—",
					];
					cells.forEach((val, idx) => {
						const td = document.createElement("td");
						if (idx === 0) {
							const a = document.createElement("a");
							a.href = frappe.utils.get_form_link("Service Type Policy Revision", row.name);
							a.textContent = val;
							td.appendChild(a);
						} else {
							td.textContent = val;
						}
						tr.appendChild(td);
					});
					tbody.appendChild(tr);
				});
				table.appendChild(tbody);
				wrapper.appendChild(table);
			},
		});
	},
});

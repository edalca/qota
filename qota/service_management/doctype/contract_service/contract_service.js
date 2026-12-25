// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Contract Service", {
	async refresh(frm) {
		if (!frm.is_new()) {
			[
				"service_contract",
				"service_type",
				"service_category",
				"billing_basis",
				"start_date",
				"meter_id",
				"initial_reading",
				"meter_max_reading",
			].forEach((f) => frm.set_df_property(f, "read_only", 1));
		}

		if (frm.is_new()) {
			frm.disable_save();
			frappe.show_alert(__("Assign services through the Service Contract."));
			return;
		}
		if (!frm.perm || !frm.perm[0] || !frm.perm[0].write) {
			return;
		}

		const current = frm.doc;
		const { message: actions } = await frappe.call({
			method: "qota.service_management.doctype.contract_service.contract_service.get_contract_service_actions",
			args: { contract_service: frm.doc.name },
			type: "GET",
		});
		if (frm.doc !== current || !actions) return;
		frm.contract_service_actions = actions;
		if (actions.edit_pending) {
			frm.add_custom_button(
				__("Edit Pending Plan"),
				() => frm.events.open_pending_edit_dialog(frm),
				__("Actions"),
			);
			if (actions.create_connection_bill) {
				frm.add_custom_button(
					__("Create Connection Bill"),
					() => {
						frappe.new_doc("Connection Bill", {
							service_contract: frm.doc.service_contract,
							contract_service: frm.doc.name,
						});
					},
					__("Actions"),
				);
			}
			if (actions.activate) {
				frm.add_custom_button(
					__("Activate Service"),
					() => frm.events.open_activate_dialog(frm),
					__("Actions"),
				);
			}
		}

		if (actions.change_plan) {
			frm.add_custom_button(
				__("Change Category / Modality"),
				() => frm.events.open_plan_change_dialog(frm),
				__("Actions"),
			);
		}

		if (actions.terminate) {
			frm.add_custom_button(
				__("Terminate Service"),
				() => frm.events.open_terminate_dialog(frm),
				__("Actions"),
			);
		}
	},

	open_pending_edit_dialog(frm) {
		const d = new frappe.ui.Dialog({
			title: __("Edit Pending Plan"),
			fields: [
				{
					fieldname: "billing_basis",
					fieldtype: "Select",
					label: __("Billing Basis"),
					options: "Flat Rate\nMetered",
					default: frm.doc.billing_basis,
					reqd: 1,
				},
				{
					fieldname: "meter_id",
					fieldtype: "Data",
					label: __("Meter ID"),
					default: frm.doc.meter_id,
					depends_on: "eval:doc.billing_basis=='Metered'",
				},
				{
					fieldname: "initial_reading",
					fieldtype: "Float",
					label: __("Initial Reading"),
					default: frm.doc.initial_reading || 0,
					depends_on: "eval:doc.billing_basis=='Metered'",
				},
			],
			primary_action_label: __("Update"),
			primary_action(values) {
				frappe.call({
					method: "qota.service_management.doctype.contract_service.contract_service.update_pending_service",
					args: {
						contract_service: frm.doc.name,

						billing_basis: values.billing_basis,
						meter_id: values.meter_id || "",
						initial_reading: values.initial_reading || 0,
					},
					freeze: true,
					callback(r) {
						if (!r.exc) {
							d.hide();
							frm.reload_doc();
						}
					},
				});
			},
		});
		d.show();
	},

	open_activate_dialog(frm) {
		const fields = [
			{
				fieldname: "activation_date",
				fieldtype: "Date",
				label: __("Activation Date"),
				default: frm.doc.start_date || frappe.datetime.nowdate(),
				reqd: 1,
			},
		];
		if (frm.doc.billing_basis === "Metered") {
			fields.push(
				{
					fieldname: "meter_id",
					fieldtype: "Data",
					label: __("Meter ID"),
					default: frm.doc.meter_id || "",
					reqd: 1,
				},
				{
					fieldname: "initial_reading",
					fieldtype: "Float",
					label: __("Initial Reading"),
					default: frm.doc.initial_reading || 0,
					reqd: 1,
				},
			);
		}
		fields.push({
			fieldname: "notes",
			fieldtype: "Small Text",
			label: __("Notes"),
		});
		const d = new frappe.ui.Dialog({
			title: __("Activate Service"),
			fields,
			primary_action_label: __("Activate"),
			primary_action(values) {
				frappe.call({
					method: "qota.service_management.doctype.contract_service.contract_service.activate_service",
					args: {
						contract_service: frm.doc.name,
						activation_date: values.activation_date,
						meter_id: values.meter_id,
						initial_reading: values.initial_reading,
						notes: values.notes,
					},
					freeze: true,
					callback(r) {
						if (!r.exc) {
							d.hide();
							frm.reload_doc();
						}
					},
				});
			},
		});
		d.show();
	},

	open_plan_change_dialog(frm) {
		const d = new frappe.ui.Dialog({
			title: __("Change Category / Modality"),
			fields: [
				{
					fieldname: "effective_date",
					fieldtype: "Date",
					label: __("Effective Date"),
					default: frappe.datetime.nowdate(),
					reqd: 1,
				},
				{
					fieldname: "billing_basis",
					fieldtype: "Select",
					label: __("Billing Basis"),
					options: "Flat Rate\nMetered",
					default: frm.doc.billing_basis,
					reqd: 1,
				},
				{
					fieldname: "meter_id",
					fieldtype: "Data",
					label: __("Meter ID"),
					default: frm.doc.meter_id || "",
					depends_on: "eval:doc.billing_basis=='Metered'",
					mandatory_depends_on: "eval:doc.billing_basis=='Metered'",
				},
				{
					fieldname: "initial_reading",
					fieldtype: "Float",
					label: __("Initial Reading"),
					default: frm.doc.initial_reading || 0,
					depends_on: "eval:doc.billing_basis=='Metered'",
				},
				{
					fieldname: "notes",
					fieldtype: "Small Text",
					label: __("Reason / Notes"),
					reqd: 1,
				},
			],
			primary_action_label: __("Apply Change"),
			primary_action(values) {
				frappe.call({
					method: "qota.service_management.doctype.contract_service.contract_service.change_service_plan",
					args: {
						contract_service: frm.doc.name,
						effective_date: values.effective_date,

						billing_basis: values.billing_basis,
						meter_id: values.meter_id,
						initial_reading: values.initial_reading,
						notes: values.notes,
					},
					freeze: true,
					callback(r) {
						if (!r.exc) {
							d.hide();
							frm.reload_doc();
						}
					},
				});
			},
		});
		d.show();
	},

	open_terminate_dialog(frm) {
		const needs_final_reading = frm.contract_service_actions?.requires_final_reading;
		const fields = [
			{
				fieldname: "end_date",
				fieldtype: "Date",
				label: __("Termination Date"),
				default: frappe.datetime.nowdate(),
				reqd: 1,
			},
		];
		if (needs_final_reading) {
			fields.push({
				fieldname: "final_reading",
				fieldtype: "Float",
				label: __("Closing Meter Reading"),
				reqd: 1,
			});
		}
		fields.push({
			fieldname: "reason",
			fieldtype: "Small Text",
			label: __("Termination Reason"),
			reqd: 1,
		});
		const d = new frappe.ui.Dialog({
			title: __("Terminate Service"),
			fields,
			primary_action_label: __("Terminate"),
			primary_action(values) {
				const args = {
					service_contract: frm.doc.service_contract,
					contract_service: frm.doc.name,
					end_date: values.end_date,
					reason: values.reason,
				};
				if (needs_final_reading) {
					args.final_reading = values.final_reading;
				}
				frappe.call({
					method: "qota.service_management.doctype.contract_service.contract_service.terminate_service",
					args,
					freeze: true,
					callback(r) {
						if (!r.exc) {
							d.hide();
							frm.reload_doc();
						}
					},
				});
			},
		});
		d.show();
	},
});

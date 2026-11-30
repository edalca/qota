// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Contract Service", {
	setup(frm) {
		frm.set_query("service_contract", () => ({
			query: "qota.service_management.doctype.service_contract.service_contract.service_contract_query",
			filters: { docstatus: 1, status: "Active" },
		}));
		frm.set_query("service_type", () => ({
			filters: { is_active: 1 },
		}));
		frm.set_query("service_category", () => ({
			filters: {
				service_type: frm.doc.service_type || "",
				is_active: 1,
			},
		}));
	},

	service_type(frm) {
		if (frm.is_new() && frm.doc.service_category) {
			frm.set_value("service_category", "");
		}
	},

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

		if (frm.is_new() || !frm.perm || !frm.perm[0] || !frm.perm[0].write) {
			return;
		}

		if (frm.doc.status === "Pending Activation") {
			frm.add_custom_button(
				__("Edit Pending Plan"),
				() => frm.events.open_pending_edit_dialog(frm),
				__("Actions"),
			);
			const { message: type } = await frappe.db.get_value(
				"Service Type", frm.doc.service_type, "requires_connection_charge"
			);
			const existingBills = await frappe.db.get_list("Connection Bill", {
				filters: { contract_service: frm.doc.name, docstatus: ["!=", 2] },
				fields: ["name", "docstatus", "status"],
				limit: 1,
			});
			const bill = existingBills && existingBills[0];
			const canActivate =
				!type ||
				!type.requires_connection_charge ||
				(bill && bill.docstatus === 1 && bill.status === "Paid");

			if (type && type.requires_connection_charge && !bill && frappe.model.can_create("Connection Bill")) {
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
			if (canActivate) {
				frm.add_custom_button(
					__("Activate Service"),
					() => frm.events.open_activate_dialog(frm),
					__("Actions"),
				);
			}
		}

		if (["Active", "Suspended"].includes(frm.doc.status)) {
			frm.add_custom_button(
				__("Change Category / Modality"),
				() => frm.events.open_plan_change_dialog(frm),
				__("Actions"),
			);
		}

		if (
			frm.doc.status !== "Terminated" &&
			(frappe.user.has_role("System Manager") || frappe.user.has_role("Governance Manager"))
		) {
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
					fieldname: "service_category",
					fieldtype: "Link",
					label: __("Service Category"),
					options: "Service Category",
					default: frm.doc.service_category,
					reqd: 1,
					get_query: () => ({
						filters: { service_type: frm.doc.service_type, is_active: 1 },
					}),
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
						service_category: values.service_category,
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
					fieldname: "service_category",
					fieldtype: "Link",
					label: __("Service Category"),
					options: "Service Category",
					default: frm.doc.service_category,
					reqd: 1,
					get_query: () => ({
						filters: { service_type: frm.doc.service_type, is_active: 1 },
					}),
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
						service_category: values.service_category,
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
		const d = new frappe.ui.Dialog({
			title: __("Terminate Service"),
			fields: [
				{
					fieldname: "end_date",
					fieldtype: "Date",
					label: __("Termination Date"),
					default: frappe.datetime.nowdate(),
					reqd: 1,
				},
				{
					fieldname: "reason",
					fieldtype: "Small Text",
					label: __("Termination Reason"),
					reqd: 1,
				},
			],
			primary_action_label: __("Terminate"),
			primary_action(values) {
				frappe.call({
					method: "qota.service_management.doctype.service_contract.service_contract.terminate_service",
					args: {
						service_contract: frm.doc.service_contract,
						contract_service: frm.doc.name,
						end_date: values.end_date,
						reason: values.reason,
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
});

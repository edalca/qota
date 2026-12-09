// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Service Rate", {
	async validate(frm) {
		if (frm.doc.docstatus !== 0 || frm.doc.retroactive_confirmed) return;
		const response = await frappe.call({
			method: "qota.billing.doctype.service_rate.service_rate.preview_rate_retroactivity",
			args: { rate: frm.doc },
			freeze: true,
		});
		if (!response.message?.requires_confirmation) {
			await frm.set_value("retroactive_confirmed", 0);
			return;
		}
		const confirmed = await new Promise((resolve) => {
			frappe.confirm(
				__("This rate affects periods already billed. Apply it retroactively and open a Billing Regularization?"),
				() => resolve(true),
				() => resolve(false),
			);
		});
		await frm.set_value("retroactive_confirmed", confirmed ? 1 : 0);
		if (!confirmed) frappe.validated = false;
	},

	async before_submit(frm) {
		if (!frm.doc.retroactive_confirmed) await frm.events.validate(frm);
	},

	async on_submit(frm) {
		if (!frm.doc.retroactive_confirmed) return;
		const operation = await frm.events.get_rate_regularization(frm);
		if (operation) frappe.set_route("Form", "Billing Regularization", operation.name);
	},

	async get_rate_regularization(frm) {
		const operations = await frappe.db.get_list("Billing Regularization", {
			filters: { service_rate: frm.doc.name, docstatus: ["!=", 2] },
			fields: ["name"],
			order_by: "creation asc",
			limit: 1,
		});
		return operations[0];
	},

	onload: function (frm) {
		frm.set_query("service_category", () => ({ filters: { is_active: 1 } }));
		frm.set_query("service_type", () => frm.doc.service_category ? ({
			query: "qota.service_management.doctype.service_category.service_category.category_service_type_query",
			filters: { service_category: frm.doc.service_category },
		}) : ({ filters: { is_active: 1 } }));

		frm.set_query("contract_service", function () {
			const filters = {};
			if (frm.doc.service_contract) filters.service_contract = frm.doc.service_contract;
			if (frm.doc.service_type) {
				filters.service_type = frm.doc.service_type;
			}
			return { filters };
		});
	},

	refresh: function (frm) {
		if (frm.doc.docstatus === 1 && frm.doc.retroactive_confirmed) {
			frm.add_custom_button(__("Open Billing Regularization"), async () => {
				const operation = await frm.events.get_rate_regularization(frm);
				if (operation) frappe.set_route("Form", "Billing Regularization", operation.name);
			}, __("Actions"));
		}
		if (
			frm.doc.docstatus === 1 &&
			frm.doc.rate_scope === "Individual" &&
			!frm.doc.effective_to &&
			(frappe.user_roles.includes("System Manager") ||
				frappe.user_roles.includes("Billing Manager"))
		) {
			frm.add_custom_button(
				__("End Rate Agreement"),
				() => {
					const dialog = new frappe.ui.Dialog({
						title: __("End Rate Agreement"),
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
						primary_action_label: __("End Agreement"),
						primary_action(values) {
							frappe.call({
								method: "qota.billing.doctype.service_rate.service_rate.end_individual_rate",
								args: {
									rate_name: frm.doc.name,
									effective_to: values.effective_to,
									reason: values.reason,
								},
								freeze: true,
								callback: (r) => {
									if (r.message) {
										dialog.hide();
										frappe.show_alert({
											message: __("Rate agreement ended cleanly."),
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

	reset_retroactive_confirmation(frm) {
		if (frm.doc.docstatus === 0 && frm.doc.retroactive_confirmed) {
			frm.set_value("retroactive_confirmed", 0);
		}
	},

	effective_from(frm) {
		frm.events.reset_retroactive_confirmation(frm);
	},

	effective_to(frm) {
		frm.events.reset_retroactive_confirmation(frm);
	},

	billing_basis(frm) {
		frm.events.reset_retroactive_confirmation(frm);
	},

	rate_scope: function (frm) {
		frm.events.reset_retroactive_confirmation(frm);
		if (frm.doc.rate_scope === "Standard") {
			frm.set_value("contract_service", "");
			frm.set_value("service_contract", "");
		} else {
			frm.set_value("service_category", "");
		}
	},

	service_category(frm) {
		frm.events.reset_retroactive_confirmation(frm);
		if (frm.doc.docstatus === 0 && frm.doc.service_category) frm.set_value("service_type", "");
	},

	service_contract(frm) {
		frm.events.reset_retroactive_confirmation(frm);
	},

	contract_service: function (frm) {
		frm.events.reset_retroactive_confirmation(frm);
		if (frm.doc.contract_service) {
			frappe.db.get_value("Contract Service", frm.doc.contract_service, ["service_type", "service_contract"]).then((r) => {
				if (r.message && r.message.service_type) {
					frm.set_value({ service_type: r.message.service_type, service_contract: r.message.service_contract });
				}
			});
		}
	},

	min_consumption: function (frm) {
		if (frm.doc.ranges && frm.doc.ranges.length > 0) {
			const first_row = frm.doc.ranges[0];
			if (first_row.from_unit == 0 || !first_row.from_unit) {
				frappe.model.set_value(first_row.doctype, first_row.name, "from_unit", frm.doc.min_consumption);
			}
		}
	},
});

frappe.ui.form.on("Service Rate Consumption Range", {
	ranges_add: function (frm, cdt, cdn) {
		const grid_rows = frm.doc.ranges;
		if (grid_rows.length === 1) {
			frappe.model.set_value(cdt, cdn, "from_unit", frm.doc.min_consumption || 0);
		} else {
			const prev_row = grid_rows[grid_rows.length - 2];
			if (prev_row && prev_row.to_unit) {
				frappe.model.set_value(cdt, cdn, "from_unit", prev_row.to_unit);
			} else {
				frappe.msgprint({
					title: __("Validation Warning"),
					message: __("Please define the 'To (m3)' limit in the previous row first."),
					indicator: "orange",
				});
			}
		}
	},

	to_unit: function (frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (row.to_unit && row.from_unit && row.to_unit <= row.from_unit) {
			frappe.msgprint({
				title: __("Logic Error"),
				message: __("The 'To' limit ({0}) must be greater than the 'From' limit ({1}).", [
					row.to_unit,
					row.from_unit,
				]),
				indicator: "red",
			});
			frappe.model.set_value(cdt, cdn, "to_unit", "");
		}
	},
});

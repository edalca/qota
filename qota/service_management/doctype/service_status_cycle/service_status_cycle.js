// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Service Status Cycle", {
	setup(frm) {
		frm.set_query("service_contract", () => ({
			query: "qota.service_management.doctype.service_contract.service_contract.service_contract_query",
			filters: { status: "Active", docstatus: 1 },
		}));
		frm.set_query("contract_service", () => ({
			filters: {
				service_contract: frm.doc.service_contract || "__none__",
				status: "Active",
			},
		}));
		frm.set_query("administrative_reason", () => ({
			query: "qota.service_management.doctype.service_status_cycle.service_status_cycle.administrative_reason_query",
			filters: { contract_service: frm.doc.contract_service, order_date: frm.doc.suspension_order_date },
		}));
		frm.set_query("source_service_charge", () => ({
			filters: {
				contract_service: frm.doc.contract_service || "__none__",
				charge_category: "Fine",
				docstatus: 1,
			},
		}));
	},

	refresh(frm) {
		if (["Suspension Executed", "Reconnection Requested", "Pending Reconnection Payment", "Reconnection Scheduled"].includes(frm.doc.status)
			&& frappe.model.can_read("Advance Ledger Entry") && frappe.model.can_read("Debt Ledger Entry")) {
			frm.add_custom_button(__("Settlement Balances"), async () => {
				const { message: amounts } = await frappe.call({
					method: "qota.service_management.doctype.service_status_cycle.service_status_cycle.get_reconnection_balances",
					args: { cycle_name: frm.doc.name },
				});
				frappe.msgprint({
					title: __("Settlement Balances"),
					message: [
						[__("Outstanding Amount"), format_currency(amounts.outstanding)],
						[__("Monthly Advance"), format_currency(amounts.monthly_advance)],
						[__("Available Credit"), format_currency(amounts.available_credit)],
						[__("Cash Required After Available Credit"), format_currency(amounts.cash_after_credit)],
						[__("Credit Origins"), amounts.credit_origins.map(frappe.utils.escape_html).join(", ")],
					].map(([label, value]) => label + ": " + value).join("<br>"),
				});
			});
		}
		const canWrite = frm.perm && frm.perm[0] && frm.perm[0].write;
		if (!canWrite || frm.doc.docstatus !== 1) {
			return;
		}

		if (frm.doc.status === "Suspension Scheduled") {
			frm.add_custom_button(
				__("Execute Suspension"),
				() => frm.events.open_execute_suspension_dialog(frm),
				__("Actions"),
			);
			frm.add_custom_button(
				__("Cancel Scheduled Suspension"),
				() => frm.events.open_cancel_suspension_dialog(frm),
				__("Actions"),
			);
		} else if (frm.doc.status === "Suspension Executed") {
			frm.add_custom_button(
				__("Issue Reconnection Order"),
				() => frm.events.open_issue_reconnection_dialog(frm),
				__("Actions"),
			);
		} else if (["Reconnection Requested", "Pending Reconnection Payment"].includes(frm.doc.status)) {
			frm.add_custom_button(
				__("Schedule Reconnection"),
				() => frm.events.open_schedule_reconnection_dialog(frm),
				__("Actions"),
			);
		} else if (frm.doc.status === "Reconnection Scheduled") {
			frm.add_custom_button(
				__("Execute Reconnection"),
				() => frm.events.open_execute_reconnection_dialog(frm),
				__("Actions"),
			);
		}
	},

	service_contract(frm) {
		frm.set_value("contract_service", "");
		frm.set_value("source_service_charge", "");
		frm.set_value("service_type", "");
		frm.set_value("service_category", "");
		frm.set_value("billing_basis", "");
	},

	contract_service(frm) {
		frm.set_value("administrative_reason", "");
		frm.set_value("source_service_charge", "");
		if (!frm.doc.contract_service) return;
		const selected = frm.doc.contract_service;
		frappe.db.get_value(
			"Contract Service",
			frm.doc.contract_service,
			["service_type", "service_category", "billing_basis"],
			(r) => {
				if (!r || selected !== frm.doc.contract_service) return;
				frm.set_value("service_type", r.service_type || "");
				frm.set_value("service_category", r.service_category || "");
				frm.set_value("billing_basis", r.billing_basis || "");
				frm.trigger("refresh_eligibility_preview");
			},
		);
	},

	suspension_reason(frm) {
		frm.set_value("administrative_reason", "");
		frm.set_value("source_service_charge", "");
		frm.trigger("refresh_eligibility_preview");
	},

	async administrative_reason(frm) {
		frm.set_value("source_service_charge", "");
		const name = frm.doc.administrative_reason;
		const result = name && await frappe.db.get_value("Suspension Reason", name, "requires_unpaid_fine");
		if (frm.doc.administrative_reason !== name) return;
		frm.doc.requires_unpaid_fine = result?.message?.requires_unpaid_fine || 0;
		frm.refresh_fields();
		frm.trigger("refresh_eligibility_preview");
	},

	source_service_charge(frm) {
		frm.trigger("refresh_eligibility_preview");
	},

	suspension_order_date(frm) {
		frm.set_value("administrative_reason", "");
		frm.trigger("refresh_eligibility_preview");
	},

	scheduled_suspension_date(frm) {
		frm.trigger("refresh_eligibility_preview");
	},

	refresh_eligibility_preview(frm) {
		const request = frm.preview_request = (frm.preview_request || 0) + 1;
		if (frm.doc.docstatus !== 0 || !frm.doc.contract_service || !frm.doc.suspension_reason) {
			return;
		}
		if (frm.doc.suspension_reason === "Administrative" && (!frm.doc.administrative_reason ||
			(frm.doc.requires_unpaid_fine && !frm.doc.source_service_charge))) {
			frm.clear_table("captured_obligations");
			frm.refresh_field("captured_obligations");
			frm.set_value("captured_obligations_total", 0);
			frm.dashboard.clear_headline();
			return;
		}
		frappe.call({
			method: "qota.service_management.doctype.service_status_cycle.service_status_cycle.preview_suspension_eligibility",
			args: {
				contract_service: frm.doc.contract_service,
				suspension_reason: frm.doc.suspension_reason,
				administrative_reason: frm.doc.administrative_reason || "",
				suspension_order_date: frm.doc.suspension_order_date,
				scheduled_suspension_date: frm.doc.scheduled_suspension_date,
				source_service_charge: frm.doc.source_service_charge || "",
			},
			callback(r) {
				if (request !== frm.preview_request) return;
				const data = r.message || {};
				frm.clear_table("captured_obligations");
				let total = 0;
				(data.captured_obligations || []).forEach((row) => {
					const child = frm.add_child("captured_obligations", row);
					total += flt(child.captured_outstanding_amount);
				});
				frm.set_value("captured_obligations_total", total);
				frm.refresh_field("captured_obligations");
				if (data.policy) {
					frm.set_value("policy_revision", data.policy.name || "");
					frm.set_value("requires_technical_cut", data.policy.requires_technical_cut ? 1 : 0);
					frm.set_value(
						"requires_technical_reconnection",
						data.policy.requires_technical_reconnection ? 1 : 0,
					);
				}
				if (!data.eligible && data.reason) {
					frm.dashboard.set_headline_alert(frappe.utils.escape_html(data.reason), "orange");
				} else {
					frm.dashboard.clear_headline();
				}
			},
		});
	},

	open_execute_suspension_dialog(frm) {
		const isMetered = frm.doc.billing_basis === "Metered";
		const d = new frappe.ui.Dialog({
			title: __("Execute Suspension"),
			fields: [
				{
					fieldname: "executed_date",
					fieldtype: "Date",
					label: __("Executed Suspension Date"),
					default: frm.doc.scheduled_suspension_date || frappe.datetime.nowdate(),
					reqd: 1,
				},
				{
					fieldname: "closing_reading",
					fieldtype: "Float",
					label: __("Closing Meter Reading"),
					reqd: isMetered ? 1 : 0,
					hidden: isMetered ? 0 : 1,
				},
				{
					fieldname: "evidence",
					fieldtype: "Small Text",
					label: __("Execution Evidence"),
					reqd: frm.doc.requires_technical_cut ? 1 : 0,
				},
			],
			primary_action_label: __("Confirm Execution"),
			primary_action(values) {
				frappe.call({
					method: "qota.service_management.doctype.service_status_cycle.service_status_cycle.execute_suspension",
					args: {
						cycle_name: frm.doc.name,
						executed_date: values.executed_date,
						evidence: values.evidence || "",
						closing_reading: isMetered ? values.closing_reading : null,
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

	open_cancel_suspension_dialog(frm) {
		const d = new frappe.ui.Dialog({
			title: __("Cancel Scheduled Suspension"),
			fields: [
				{
					fieldname: "reason",
					fieldtype: "Small Text",
					label: __("Cancellation Reason"),
					reqd: 1,
				},
			],
			primary_action_label: __("Cancel Suspension"),
			primary_action(values) {
				frappe.call({
					method: "qota.service_management.doctype.service_status_cycle.service_status_cycle.cancel_scheduled_suspension",
					args: { cycle_name: frm.doc.name, reason: values.reason },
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

	open_issue_reconnection_dialog(frm) {
		let quote;
		const showQuote = async () => {
			const date = d.get_value("order_date");
			quote = null;
			d.get_primary_btn().prop("disabled", true);
			const area = d.fields_dict.valuation.wrapper;
			area.replaceChildren();
			if (!date) return;
			const response = await frappe.call({
				method: "qota.service_management.doctype.service_status_cycle.service_status_cycle.preview_reconnection",
				args: { cycle_name: frm.doc.name, order_date: date },
			}).catch(() => null);
			const message = response?.message;
			if (!message || date !== d.get_value("order_date")) return;
			quote = message;
			const amount = quote.amount ? format_currency(quote.amount) : __("Free Reconnection");
			area.textContent = [frm.doc.contract_service, __(frm.doc.suspension_reason),
				frm.doc.administrative_reason, quote.rate_name, amount].filter(Boolean).join(" · ");
			d.fields_dict.modify_amount.df.hidden = !allowModification || !quote.amount;
			if (!quote.amount) d.set_value("modify_amount", 0);
			d.fields_dict.modify_amount.refresh();
			d.get_primary_btn().prop("disabled", false);
		};
		const allowModification = Boolean(frm.doc.__onload?.allow_charge_modification);
		const d = new frappe.ui.Dialog({
			title: __("Issue Reconnection Order"),
			fields: [
				{
					fieldname: "order_date",
					fieldtype: "Date",
					label: __("Reconnection Request Date"),
					onchange: showQuote,
					default: frappe.datetime.nowdate(),
					reqd: 1,
				},
				{
					fieldname: "valuation", fieldtype: "HTML",
				},
				{
					fieldname: "modify_amount",
					fieldtype: "Check",
					label: __("Modify Reconnection Charge"),
					hidden: !allowModification,
				},
				{
					fieldname: "custom_amount",
					fieldtype: "Currency",
					label: __("Final Amount"),
					depends_on: "eval:doc.modify_amount",
					mandatory_depends_on: "eval:doc.modify_amount",
				},
				{
					fieldname: "modification_reason",
					fieldtype: "Small Text",
					label: __("Modification Reason"),
					depends_on: "eval:doc.modify_amount",
					mandatory_depends_on: "eval:doc.modify_amount",
				},
			],
			primary_action_label: __("Issue Reconnection Order"),
			primary_action(values) {
				if (!quote) return;
				frappe.call({
					method: "qota.service_management.doctype.service_status_cycle.service_status_cycle.issue_reconnection_order",
					args: {
						cycle_name: frm.doc.name,
						order_date: values.order_date,
						expected_rate: quote.rate_name,
						custom_amount: values.modify_amount ? values.custom_amount : null,
						modification_reason: values.modify_amount ? values.modification_reason : "",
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
		showQuote();
	},

	open_schedule_reconnection_dialog(frm) {
		const d = new frappe.ui.Dialog({
			title: __("Schedule Reconnection"),
			fields: [
				{
					fieldname: "scheduled_date",
					fieldtype: "Date",
					label: __("Scheduled Reconnection Date"),
					default: frappe.datetime.nowdate(),
					reqd: 1,
				},
			],
			primary_action_label: __("Schedule"),
			primary_action(values) {
				frappe.call({
					method: "qota.service_management.doctype.service_status_cycle.service_status_cycle.schedule_reconnection",
					args: { cycle_name: frm.doc.name, scheduled_date: values.scheduled_date },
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

	open_execute_reconnection_dialog(frm) {
		const isMetered = frm.doc.billing_basis === "Metered";
		const d = new frappe.ui.Dialog({
			title: __("Execute Reconnection"),
			fields: [
				{
					fieldname: "executed_date",
					fieldtype: "Date",
					label: __("Executed Reconnection Date"),
					reqd: 1,
				},
				{
					fieldname: "initial_reading",
					fieldtype: "Float",
					label: __("Reconnection Start Reading"),
					reqd: isMetered ? 1 : 0,
					hidden: isMetered ? 0 : 1,
				},
				{
					fieldname: "evidence",
					fieldtype: "Small Text",
					label: __("Execution Evidence"),
					reqd: frm.doc.requires_technical_reconnection ? 1 : 0,
				},
			],
			primary_action_label: __("Confirm Reconnection"),
			primary_action(values) {
				frappe.call({
					method: "qota.service_management.doctype.service_status_cycle.service_status_cycle.execute_reconnection",
					args: {
						cycle_name: frm.doc.name,
						executed_date: values.executed_date,
						evidence: values.evidence || "",
						initial_reading: isMetered ? values.initial_reading : null,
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

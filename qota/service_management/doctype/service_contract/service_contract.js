// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Service Contract", {
	setup(frm) {
		frm.set_query("subscriber", () => ({
			filters: { status: "Active" },
		}));

		frm.set_query("premises", () => ({
			query: "qota.service_management.doctype.premises.premises.premises_search",
			filters: { status: "Active", docstatus: 0, available_for_contract: 1 },
		}));
	},

	refresh(frm) {
		if (window.qota && qota.utils && qota.utils.set_premises_description) {
			qota.utils.set_premises_description(frm);
		}

		if (frm.is_new()) {
			frm.add_custom_button(
				__("Quick Add Subscriber"),
				() => frappe.new_doc("Subscriber"),
				__("Actions"),
			);
			frm.add_custom_button(
				__("Quick Add Premises"),
				() => frappe.new_doc("Premises"),
				__("Actions"),
			);
			const wrapper = frm.fields_dict.contract_services_html?.wrapper;
			if (wrapper) wrapper.replaceChildren();
			return;
		}

		frm.events.render_contract_services(frm);

		if (frm.doc.docstatus === 1) {
			frm.add_custom_button(
				__("View History Log"),
				() => frm.events.show_history_log(frm),
				__("Actions"),
			);
		}

		const terminal_statuses = ["Closed", "Cancelled"];
		if (frm.doc.docstatus === 1 && !terminal_statuses.includes(frm.doc.status)) {
			if (frappe.model.can_create("Billing Regularization")) {
				if (
					frappe.user.has_role("System Manager") ||
					frappe.user.has_role("Billing Manager")
				) {
					frm.add_custom_button(
						__("Exclude Billing Periods"),
						() => frappe.new_doc("Billing Regularization", {
							mode: "Period Exclusion",
							service_contract: frm.doc.name,
						}),
						__("Actions"),
					);
				}
				if (
					frappe.user.has_role("System Manager") ||
					frappe.user.has_role("Collections Manager")
				) {
					frm.add_custom_button(
						__("Waive Debt"),
						() => frappe.new_doc("Billing Regularization", {
							mode: "Debt Waiver",
							service_contract: frm.doc.name,
						}),
						__("Actions"),
					);
				}
			}
			if (frappe.model.can_create("Contract Service")) {
				frm.add_custom_button(
					__("Add Service"),
					() =>
						frappe.new_doc("Contract Service", {
							service_contract: frm.doc.name,
							start_date: frm.doc.start_date || frappe.datetime.nowdate(),
						}),
					__("Actions"),
				);
			}

			if (
				frappe.user.has_role("System Manager") ||
				frappe.user.has_role("Governance Manager")
			) {
				frm.add_custom_button(
					__("Close Contract"),
					() => frm.events.open_close_contract_dialog(frm),
					__("Actions"),
				);
			}
		}

		if (terminal_statuses.includes(frm.doc.status)) {
			frm.set_intro(
				__("This contract is {0}. No further actions can be performed.", [__(frm.doc.status)]),
				"red",
			);
		}
	},

	premises(frm) {
		if (frm.doc.premises) {
			frappe.call({
				method: "frappe.client.get_value",
				args: {
					doctype: "Service Contract",
					filters: {
						premises: frm.doc.premises,
						status: ["not in", ["Closed", "Cancelled"]],
						docstatus: 1,
						name: ["!=", frm.doc.name || ""],
					},
					fieldname: "name",
				},
				callback(r) {
					if (r.message && r.message.name) {
						frappe.msgprint({
							title: __("Duplicate Detected"),
							indicator: "red",
							message: __(
								"Premises {0} is already occupied by active contract {1}.",
								[frm.doc.premises, r.message.name],
							),
						});
						frm.set_value("premises", "");
					}
				},
			});
		}
		if (window.qota && qota.utils && qota.utils.set_premises_description) {
			qota.utils.set_premises_description(frm);
		}
	},

	render_contract_services(frm) {
		const wrapper = frm.fields_dict.contract_services_html?.wrapper;
		if (!wrapper) return;

		frappe.call({
			type: "GET",
			method: "qota.service_management.doctype.service_contract.service_contract.get_contract_services_overview",
			args: { service_contract: frm.doc.name },
			callback(r) {
				const services = r.message || [];
				wrapper.replaceChildren();

				if (!services.length) {
					const note = document.createElement("p");
					note.className = "text-muted";
					note.textContent = __(
						"No Contract Service records linked yet. You can register services now or after formalizing the contract.",
					);
					wrapper.appendChild(note);
					return;
				}

				const table = document.createElement("table");
				table.className = "table table-bordered table-condensed";
				const thead = document.createElement("thead");
				const hrow = document.createElement("tr");
				[
					__("Service ID"),
					__("Service Type"),
					__("Service Category"),
					__("Billing Basis"),
					__("Status"),
					__("Start Date"),
					__("Activation Date"),
					__("End Date"),
				].forEach((text) => {
					const th = document.createElement("th");
					th.textContent = text;
					hrow.appendChild(th);
				});
				thead.appendChild(hrow);
				table.appendChild(thead);

				const tbody = document.createElement("tbody");
				services.forEach((svc) => {
					const tr = document.createElement("tr");
					const cells = [
						svc.name,
						svc.service_type_name || svc.service_type || "—",
						svc.service_category || "—",
						__(svc.billing_basis || ""),
						__(svc.status || ""),
						svc.start_date ? frappe.datetime.str_to_user(svc.start_date) : "—",
						svc.activation_date ? frappe.datetime.str_to_user(svc.activation_date) : "—",
						svc.end_date ? frappe.datetime.str_to_user(svc.end_date) : "—",
					];
					cells.forEach((val, idx) => {
						const td = document.createElement("td");
						if (idx === 0) {
							const a = document.createElement("a");
							a.href = `/app/contract-service/${encodeURIComponent(svc.name)}`;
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

	open_close_contract_dialog(frm) {
		const d = new frappe.ui.Dialog({
			title: __("Close Contract"),
			fields: [
				{
					fieldname: "eligibility_preview",
					fieldtype: "HTML",
				},
				{
					fieldname: "reason",
					fieldtype: "Small Text",
					label: __("Reason for Closing"),
					reqd: 1,
				},
			],
			primary_action_label: __("Close Contract"),
			primary_action(values) {
				frappe.call({
					method: "qota.service_management.doctype.service_contract.service_contract.close_contract",
					args: {
						service_contract: frm.doc.name,
						reason: values.reason,
					},
					freeze: true,
					callback(r) {
						if (!r.exc) {
							d.hide();
							frm.reload_doc();
							frappe.show_alert({
								message: __("Contract closed successfully."),
								indicator: "green",
							});
						}
					},
				});
			},
		});
		d.show();
		frm.events.refresh_closure_preview(frm, d);
	},

	refresh_closure_preview(frm, dialog) {
		const wrapper = dialog.fields_dict.eligibility_preview?.$wrapper?.get(0);
		if (!wrapper) return;

		frappe.call({
			method: "qota.service_management.doctype.service_contract.service_contract.check_contract_closure_eligibility",
			args: { service_contract: frm.doc.name },
			callback(r) {
				const data = r.message;
				if (!data || !data.conditions) return;

				wrapper.replaceChildren();
				const conditionLabels = {
					services: __("services"),
					obligations: __("obligations"),
					accrued_periods: __("accrued_periods"),
					refinancings: __("refinancings"),
					operational_orders: __("operational_orders"),
					advances: __("advances"),
				};
				const statusLabels = {
					passed: __("passed"),
					indeterminate: __("indeterminate"),
					impediment: __("impediment"),
				};
				const list = document.createElement("ul");
				list.className = "list-unstyled";
				Object.entries(data.conditions).forEach(([key, cond]) => {
					const li = document.createElement("li");
					li.style.marginBottom = "4px";
					const badge = document.createElement("span");
					badge.className =
						cond.status === "passed"
							? "indicator-pill green"
							: cond.status === "indeterminate"
								? "indicator-pill orange"
								: "indicator-pill red";
					badge.textContent = `${conditionLabels[key] || __(key)}: ${statusLabels[cond.status] || __(cond.status)}`;
					li.appendChild(badge);

					if (cond.reasons && cond.reasons.length) {
						const detail = document.createElement("div");
						detail.className = "text-muted small";
						detail.textContent = cond.reasons.join(" | ");
						li.appendChild(detail);
					}
					list.appendChild(li);
				});
				wrapper.appendChild(list);
			},
		});
	},

	show_history_log(frm) {
		frappe.db
			.get_list("Service Contract Log", {
				filters: { service_contract: frm.doc.name },
				fields: ["operation_date", "change_type", "field_changed", "description", "user", "owner"],
				order_by: "operation_date desc, creation desc",
				limit: 50,
			})
			.then((logs) => {
				if (!logs || logs.length === 0) {
					frappe.msgprint({
						title: __("Contract History"),
						indicator: "blue",
						message: __("No audit records found for this contract."),
					});
					return;
				}

				const container = document.createElement("div");
				const table = document.createElement("table");
				table.className = "table table-bordered table-condensed";
				table.style.fontSize = "13px";

				const thead = document.createElement("thead");
				const hrow = document.createElement("tr");
				[__("Op. Date"), __("Change Type"), __("Field"), __("Description"), __("User")].forEach(
					(label) => {
						const th = document.createElement("th");
						th.textContent = label;
						hrow.appendChild(th);
					},
				);
				thead.appendChild(hrow);
				table.appendChild(thead);

				const tbody = document.createElement("tbody");
				logs.forEach((log) => {
					const tr = document.createElement("tr");
					const cells = [
						log.operation_date ? frappe.datetime.str_to_user(log.operation_date) : "—",
						__(log.change_type || ""),
						log.field_changed || "-",
						log.description || "",
						log.user || log.owner || "",
					];
					cells.forEach((val) => {
						const td = document.createElement("td");
						td.textContent = val;
						tr.appendChild(td);
					});
					tbody.appendChild(tr);
				});
				table.appendChild(tbody);
				container.appendChild(table);

				const d = new frappe.ui.Dialog({
					title: __("Operation Log - {0}", [frm.doc.name]),
					size: "large",
					fields: [{ fieldname: "history_html", fieldtype: "HTML" }],
					primary_action_label: __("Close"),
					primary_action() {
						d.hide();
					},
				});
				d.show();
				const slot = d.fields_dict.history_html?.$wrapper?.get(0);
				if (slot) {
					slot.replaceChildren(container);
				}
			});
	},
});
